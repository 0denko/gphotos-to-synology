"""Resumable, CPU-throttled background OCR & Synology Photos auto-tagging worker."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from gphotos_synology.config import Settings
from gphotos_synology.database import StateDB
from gphotos_synology.synology.photos_api import SynologyPhotosClient
from gphotos_synology.synology.scanner import _read_proc_stat_cpu
from gphotos_synology.takeout.extractor import compute_file_sha256
from gphotos_synology.takeout.matcher import is_video_file
from gphotos_synology.takeout.ocr import (
    OcrBackend,
    RapidOcrEngine,
    merge_ocr_description,
    ocr_engine_info,
    run_ocr_on_image,
    write_ocr_metadata_to_file,
)

logger = logging.getLogger(__name__)


@dataclass
class OcrRunSummary:
    """Aggregate counters returned by a single OcrWorker.run() pass."""

    processed: int = 0
    with_text: int = 0
    api_only: int = 0
    empty: int = 0
    skipped: int = 0
    errors: int = 0
    api_errors: int = 0
    propagated_paths: int = 0
    propagation_errors: int = 0
    stopped_early: bool = False


class OcrWorker:
    """Polite, resumable OCR pass over `media_items` with dual EXIF/XMP + Synology Photos API write-back."""

    def __init__(
        self,
        settings: Settings,
        db: StateDB,
        *,
        backend: OcrBackend | None = None,
        synology_client_factory: type[SynologyPhotosClient] = SynologyPhotosClient,
    ) -> None:
        self.settings = settings
        self.db = db
        self._backend = backend
        self._synology_client_factory = synology_client_factory
        self._prev_cpu: tuple[int, int] | None = _read_proc_stat_cpu()

    def _get_backend(self) -> OcrBackend:
        if self._backend is not None:
            return self._backend
        return RapidOcrEngine(
            languages=self.settings.ocr_language_set(),
            models_dir=self.settings.ocr_models_dir,
        )

    def _sample_cpu_pct(self) -> float | None:
        current = _read_proc_stat_cpu()
        if current is None:
            return None
        prev = self._prev_cpu
        self._prev_cpu = current
        if prev is None:
            return None
        d_total = current[1] - prev[1]
        d_busy = current[0] - prev[0]
        if d_total <= 0:
            return None
        return max(0.0, min(100.0, (d_busy / d_total) * 100.0))

    def _maybe_throttle(
        self,
        stop_event: threading.Event | None,
    ) -> tuple[float | None, bool]:
        """Yield CPU politely when system utilization exceeds configured OCR thresholds."""
        cpu = self._sample_cpu_pct()
        if cpu is None:
            return None, False
        if cpu >= self.settings.ocr_yield_cpu_pct:
            delay = 2.0
            throttled = True
        elif cpu >= self.settings.ocr_throttle_cpu_pct:
            delay = 0.5
            throttled = True
        else:
            return cpu, False

        if stop_event is not None:
            stop_event.wait(timeout=delay)
        else:
            time.sleep(delay)
        return cpu, throttled

    def _open_synology_client(self) -> SynologyPhotosClient | None:
        if not (
            self.settings.ocr_write_synology_api
            and self.settings.synology_api_enabled
            and self.settings.synology_username
            and self.settings.synology_password
        ):
            return None
        try:
            client = self._synology_client_factory(self.settings)
            client.login()
            return client
        except Exception as exc:
            logger.warning("OCR Synology Photos API login unavailable (continuing with EXIF-only): %s", exc)
            return None

    def _propagate_to_duplicate_paths(
        self,
        media_id: int,
        canonical_rel: str,
        *,
        ocr_text: str,
        ocr_tags: list[str],
        synology_client: SynologyPhotosClient | None,
        summary: OcrRunSummary,
        canonical_stat: os.stat_result | None = None,
    ) -> None:
        """Propagate OCR metadata & Synology Photos tags to all duplicate paths in media_paths.

        Skips re-writing EXIF when a duplicate path shares the same inode (hardlinked) as the
        canonical file, while still refreshing media_paths size/mtime and syncing per-path
        Synology Photos API items. Propagation errors are counted separately and never fail
        the canonical OCR item.
        """
        all_paths = self.db.list_media_paths(media_id)
        dup_rows = [p for p in all_paths if str(p["dest_rel_path"]) != canonical_rel]
        if not dup_rows:
            return

        if canonical_stat is None:
            canon_file = self.settings.photos_dir / canonical_rel
            try:
                if canon_file.is_file():
                    canonical_stat = canon_file.stat()
            except OSError:
                canonical_stat = None

        for p in dup_rows:
            dup_rel = str(p["dest_rel_path"])
            dup_file = self.settings.photos_dir / dup_rel
            if not dup_file.is_file():
                continue

            dup_wrote_file = False
            dup_wrote_api = False
            dup_size: int | None = None
            dup_mtime_ns: int | None = None

            try:
                dup_st = dup_file.stat()
            except OSError as exc:
                summary.propagation_errors += 1
                logger.warning("OCR propagation stat failed for %s: %s", dup_rel, exc)
                continue

            is_hardlinked = (
                canonical_stat is not None
                and dup_st.st_dev == canonical_stat.st_dev
                and dup_st.st_ino == canonical_stat.st_ino
            )

            if is_hardlinked:
                # Hardlinked copy shares the canonical inode: EXIF/XMP already written once
                dup_wrote_file = True
                dup_size = dup_st.st_size
                dup_mtime_ns = dup_st.st_mtime_ns
            elif self.settings.ocr_write_exif:
                try:
                    write_ocr_metadata_to_file(
                        dup_file,
                        ocr_text=ocr_text,
                        tags=ocr_tags if self.settings.ocr_auto_tag else [],
                        exiftool_path=self.settings.exiftool_path,
                    )
                    dup_wrote_file = True
                    post_st = dup_file.stat()
                    dup_size = post_st.st_size
                    dup_mtime_ns = post_st.st_mtime_ns
                except PermissionError:
                    logger.info(
                        "OCR propagation EXIF write denied for %s (falling back to Synology Photos API)",
                        dup_rel,
                    )
                except Exception as exc:
                    logger.warning("OCR propagation EXIF write failed for %s: %s", dup_rel, exc)

            if synology_client is not None:
                try:
                    dup_item_id = synology_client.resolve_item_id(dup_rel)
                    if dup_item_id is not None:
                        existing_api_desc = synology_client.get_item_description(dup_item_id)
                        api_desc = merge_ocr_description(existing_api_desc, ocr_text)
                        synology_client.update_item_description(dup_item_id, api_desc)
                        if self.settings.ocr_auto_tag and ocr_tags:
                            tag_ids = [
                                synology_client.get_or_create_general_tag(t) for t in ocr_tags
                            ]
                            synology_client.add_tags_to_item(dup_item_id, tag_ids)
                        dup_wrote_api = True
                except Exception as exc:
                    logger.warning("OCR propagation Synology API failed for %s: %s", dup_rel, exc)

            record_only = not self.settings.ocr_write_exif and not self.settings.ocr_write_synology_api
            if dup_wrote_file or dup_wrote_api or record_only:
                self.db.update_media_path_after_ocr(
                    dup_rel,
                    file_size=dup_size,
                    file_mtime_ns=dup_mtime_ns,
                    mark_propagated=True,
                )
                summary.propagated_paths += 1
            else:
                summary.propagation_errors += 1

    def run(
        self,
        *,
        batch_size: int = 200,
        max_items: int | None = None,
        stop_event: threading.Event | None = None,
        pause_check: Callable[[], bool] | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> OcrRunSummary:
        """Process pending `media_items` until queue is drained, max_items reached, or stopped/paused."""
        summary = OcrRunSummary()

        stats_initial = self.db.get_ocr_stats()
        total_pending_start = stats_initial["pending"]
        has_backfill = bool(self.db.list_items_needing_ocr_propagation(limit=1))
        if total_pending_start == 0 and not has_backfill:
            return summary

        if total_pending_start > 0 and self._backend is None:
            info = ocr_engine_info()
            if not info["available"]:
                logger.info("OCR skipped: %s", info["reason"])
                return summary

        backend = self._get_backend() if total_pending_start > 0 else None
        recent_times: deque[float] = deque(maxlen=40)
        synology_client = self._open_synology_client()

        def _emit(cpu_pct: float | None, throttled: bool, current_file: str = "") -> None:
            if on_progress is None:
                return
            rate_per_sec = 0.0
            eta_seconds: int | None = None
            if len(recent_times) >= 2:
                elapsed = recent_times[-1] - recent_times[0]
                if elapsed > 0:
                    rate_per_sec = (len(recent_times) - 1) / elapsed
                    remaining = max(0, total_pending_start - summary.processed)
                    if rate_per_sec > 0:
                        eta_seconds = int(remaining / rate_per_sec)
            on_progress(
                {
                    "state": "running",
                    "processed": summary.processed,
                    "total": total_pending_start,
                    "with_text": summary.with_text,
                    "api_only": summary.api_only,
                    "empty": summary.empty,
                    "skipped": summary.skipped,
                    "errors": summary.errors,
                    "propagated_paths": summary.propagated_paths,
                    "propagation_errors": summary.propagation_errors,
                    "rate_per_min": round(rate_per_sec * 60.0, 1),
                    "eta_seconds": eta_seconds,
                    "cpu_pct": round(cpu_pct, 1) if cpu_pct is not None else None,
                    "throttled": throttled,
                    "current_file": current_file,
                }
            )

        try:
            while True:
                if (stop_event is not None and stop_event.is_set()) or (
                    pause_check is not None and pause_check()
                ):
                    summary.stopped_early = True
                    break
                if max_items is not None and summary.processed >= max_items:
                    break

                limit = batch_size
                if max_items is not None:
                    limit = min(limit, max_items - summary.processed)
                pending = self.db.list_pending_ocr_items(limit=limit)
                if not pending:
                    break

                for row in pending:
                    if (stop_event is not None and stop_event.is_set()) or (
                        pause_check is not None and pause_check()
                    ):
                        summary.stopped_early = True
                        break

                    cpu_pct, throttled = self._maybe_throttle(stop_event)
                    media_id = int(row["id"])
                    dest_rel = str(row["dest_rel_path"])
                    media_path = self.settings.photos_dir / dest_rel

                    if is_video_file(media_path) or not media_path.is_file():
                        self.db.update_media_ocr(media_id, ocr_status="skipped")
                        summary.skipped += 1
                        summary.processed += 1
                        recent_times.append(time.monotonic())
                        continue

                    try:
                        result = run_ocr_on_image(
                            media_path,
                            backend=backend,
                            min_confidence=self.settings.ocr_min_confidence,
                            max_chars=self.settings.ocr_max_chars,
                            auto_tag=self.settings.ocr_auto_tag,
                            width=int(row.get("width") or 0),
                            height=int(row.get("height") or 0),
                        )
                    except Exception as exc:
                        logger.warning("OCR extraction failed for %s: %s", dest_rel, exc)
                        self.db.update_media_ocr(media_id, ocr_status="error", ocr_error=str(exc))
                        summary.errors += 1
                        summary.processed += 1
                        recent_times.append(time.monotonic())
                        continue

                    if not result.text:
                        self.db.update_media_ocr(media_id, ocr_status="empty")
                        summary.empty += 1
                        summary.processed += 1
                        recent_times.append(time.monotonic())
                        if summary.processed % 5 == 0:
                            _emit(cpu_pct, throttled, media_path.name)
                        continue

                    # Text found: attempt EXIF/XMP file write + Synology Photos API update
                    wrote_file = False
                    wrote_api = False
                    write_err = ""
                    merged_desc = merge_ocr_description("", result.text)
                    new_final_sha256: str | None = None
                    new_size: int | None = None
                    new_mtime_ns: int | None = None
                    synology_item_id: int | None = (
                        int(row["synology_item_id"]) if row.get("synology_item_id") is not None else None
                    )

                    if self.settings.ocr_write_exif:
                        try:
                            merged_desc, _method = write_ocr_metadata_to_file(
                                media_path,
                                ocr_text=result.text,
                                tags=result.tags if self.settings.ocr_auto_tag else [],
                                exiftool_path=self.settings.exiftool_path,
                            )
                            wrote_file = True
                            st = media_path.stat()
                            new_size = st.st_size
                            new_mtime_ns = st.st_mtime_ns
                            new_final_sha256 = compute_file_sha256(media_path)
                        except PermissionError as exc:
                            write_err = f"Read-only file/folder: {exc}"
                            logger.info(
                                "OCR EXIF write denied for %s (falling back to Synology Photos API)",
                                dest_rel,
                            )
                        except Exception as exc:
                            write_err = str(exc)
                            logger.warning("OCR EXIF write failed for %s: %s", dest_rel, exc)

                    if synology_client is not None:
                        try:
                            if synology_item_id is None:
                                synology_item_id = synology_client.resolve_item_id(dest_rel)
                            if synology_item_id is not None:
                                api_desc = merged_desc
                                if not wrote_file:
                                    existing_api_desc = synology_client.get_item_description(
                                        synology_item_id
                                    )
                                    api_desc = merge_ocr_description(existing_api_desc, result.text)
                                synology_client.update_item_description(synology_item_id, api_desc)
                                if self.settings.ocr_auto_tag and result.tags:
                                    tag_ids = [
                                        synology_client.get_or_create_general_tag(t)
                                        for t in result.tags
                                    ]
                                    synology_client.add_tags_to_item(synology_item_id, tag_ids)
                                wrote_api = True
                        except Exception as exc:
                            api_err = f"Synology API update failed: {exc}"
                            write_err = f"{write_err}; {api_err}" if write_err else api_err
                            summary.api_errors += 1
                            logger.warning("OCR Synology API update failed for %s: %s", dest_rel, exc)

                    if wrote_file:
                        status = "done"
                        summary.with_text += 1
                    elif wrote_api:
                        status = "api_only"
                        summary.with_text += 1
                        summary.api_only += 1
                    elif not self.settings.ocr_write_exif and not self.settings.ocr_write_synology_api:
                        # Record-only mode (both writers disabled): still persist OCR text in DB
                        status = "done"
                        summary.with_text += 1
                    else:
                        status = "error"
                        summary.errors += 1

                    self.db.update_media_ocr(
                        media_id,
                        ocr_status=status,
                        ocr_text=result.text,
                        ocr_tags=result.tags,
                        ocr_error=write_err,
                        final_sha256=new_final_sha256,
                        file_size=new_size,
                        file_mtime_ns=new_mtime_ns,
                        synology_item_id=synology_item_id,
                    )
                    if status in ("done", "api_only"):
                        canon_st = None
                        with contextlib.suppress(OSError):
                            canon_st = media_path.stat()
                        self._propagate_to_duplicate_paths(
                            media_id,
                            dest_rel,
                            ocr_text=result.text,
                            ocr_tags=result.tags,
                            synology_client=synology_client,
                            summary=summary,
                            canonical_stat=canon_st,
                        )
                    summary.processed += 1
                    recent_times.append(time.monotonic())
                    _emit(cpu_pct, throttled, media_path.name)

            # Backfill pass: propagate already-OCR'd items (e.g. from before Issue #21)
            # to any unpropagated duplicate paths in media_paths without re-running OCR.
            while not summary.stopped_early:
                if (stop_event is not None and stop_event.is_set()) or (
                    pause_check is not None and pause_check()
                ):
                    summary.stopped_early = True
                    break
                backfill_rows = self.db.list_items_needing_ocr_propagation(limit=batch_size)
                if not backfill_rows:
                    break
                progressed_any = False
                for bf in backfill_rows:
                    if (stop_event is not None and stop_event.is_set()) or (
                        pause_check is not None and pause_check()
                    ):
                        summary.stopped_early = True
                        break
                    bf_id = int(bf["id"])
                    bf_rel = str(bf["dest_rel_path"])
                    bf_text = str(bf["ocr_text"] or "")
                    try:
                        bf_tags = json.loads(str(bf["ocr_tags"] or "[]"))
                        if not isinstance(bf_tags, list):
                            bf_tags = []
                    except Exception:
                        bf_tags = []
                    before_prop = summary.propagated_paths
                    before_err = summary.propagation_errors
                    self._propagate_to_duplicate_paths(
                        bf_id,
                        bf_rel,
                        ocr_text=bf_text,
                        ocr_tags=[str(t) for t in bf_tags],
                        synology_client=synology_client,
                        summary=summary,
                    )
                    if summary.propagated_paths > before_prop or summary.propagation_errors > before_err:
                        progressed_any = True
                if not progressed_any:
                    break
        finally:
            if synology_client is not None:
                synology_client.close()

        return summary
