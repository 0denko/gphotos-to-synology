"""Incremental scanner for indexing existing photos already stored on Synology DSM."""

from __future__ import annotations

import concurrent.futures
import ctypes
import logging
import os
import platform
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from gphotos_synology.config import Settings
from gphotos_synology.database import StateDB
from gphotos_synology.takeout.dedup import MediaFingerprint, compute_media_fingerprint
from gphotos_synology.takeout.matcher import is_media_file

logger = logging.getLogger(__name__)

# Hard politeness ceiling for background NAS indexing workers
MAX_INDEX_WORKERS = 4
_WORKER_NICE_INCREMENT = 10
_LOAD_CHECK_INTERVAL_SECONDS = 2.0

# Synology DSM and OS metadata directories that MUST NEVER be indexed as real photos
IGNORED_DIR_NAMES: set[str] = {
    "@eaDir",
    "@tmp",
    "@SynoResource",
    "#recycle",
    "#snapshot",
    ".Thumbnails",
    ".Trashes",
    ".Spotlight-V100",
    ".fseventsd",
    "__MACOSX",
    "_replaced_duplicates",
}


# Linux ioprio_set syscall numbers by architecture
_IOPRIO_SET_SYSCALL_NR = {
    "x86_64": 251,
    "amd64": 251,
    "aarch64": 30,
    "arm64": 30,
    "armv7l": 314,
}
_IOPRIO_WHO_PROCESS = 1
_IOPRIO_CLASS_BE = 2
_IOPRIO_CLASS_IDLE = 3
_IOPRIO_CLASS_SHIFT = 13

# Disk iowait thresholds (%) to keep USB drives responsive for DSM & dashboard
_IOWAIT_THROTTLE_PCT = 60.0
_IOWAIT_HEAVY_PCT = 80.0


def _lower_worker_io_priority() -> bool:
    """Best-effort Linux ioprio_set on the current worker thread (IDLE, fallback BE/7).

    Returns True if the kernel accepted the lowered I/O priority, False otherwise.
    Never raises on unsupported architectures, non-Linux OSes, or restricted containers.
    """
    if not sys.platform.startswith("linux"):
        return False
    nr = _IOPRIO_SET_SYSCALL_NR.get(platform.machine().lower())
    if nr is None:
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        syscall_fn = libc.syscall
        syscall_fn.restype = ctypes.c_long
        # Try IDLE class first (yields disk queue to all interactive DSM/dashboard I/O)
        idle_prio = (_IOPRIO_CLASS_IDLE << _IOPRIO_CLASS_SHIFT) | 0
        if syscall_fn(nr, _IOPRIO_WHO_PROCESS, 0, idle_prio) == 0:
            return True
        # Fall back to Best-Effort lowest priority (7) if CAP_SYS_ADMIN is required for IDLE
        be_low_prio = (_IOPRIO_CLASS_BE << _IOPRIO_CLASS_SHIFT) | 7
        return syscall_fn(nr, _IOPRIO_WHO_PROCESS, 0, be_low_prio) == 0
    except Exception:
        return False


def _lower_worker_priority() -> None:
    """Run indexer worker threads at reduced CPU (nice +10) and I/O (ionice idle/BE7) priority."""
    if hasattr(os, "nice"):
        try:
            current = os.nice(0)
            delta = _WORKER_NICE_INCREMENT - current
            if delta > 0:
                os.nice(delta)
        except OSError:
            pass
    _lower_worker_io_priority()


def _compute_fingerprint_worker(path: Path, compute_visual: bool) -> MediaFingerprint:
    return compute_media_fingerprint(path, compute_visual=compute_visual)


def _read_proc_stat_cpu_and_iowait() -> tuple[int, int, int] | None:
    """Return `(busy_ticks, iowait_ticks, total_ticks)` from Linux `/proc/stat`.

    `/proc/stat` `cpu` fields: user, nice, system, idle, iowait, irq, softirq, steal, ...
    Separating `busy` (non-idle, non-iowait) from `iowait` allows independent CPU and
    disk-saturation politeness throttling.
    """
    try:
        with open("/proc/stat", encoding="utf-8") as fh:
            first = fh.readline()
    except OSError:
        return None
    if not first.startswith("cpu "):
        return None
    parts = first.split()[1:]
    if len(parts) < 5:
        return None
    try:
        vals = [int(x) for x in parts[:8]]
    except ValueError:
        return None
    iowait = vals[4]
    idle_and_iowait = vals[3] + iowait
    total = sum(vals)
    busy = max(0, total - idle_and_iowait)
    return busy, iowait, total


def _read_proc_stat_cpu() -> tuple[int, int] | None:
    """Return `(busy_ticks, total_ticks)` from Linux `/proc/stat`, excluding disk iowait."""
    sample = _read_proc_stat_cpu_and_iowait()
    if sample is None:
        return None
    return sample[0], sample[2]


@dataclass
class _PendingWorkItem:
    full_path: Path
    rel_posix: str
    file_size: int
    file_mtime_ns: int


@dataclass
class LibraryScanResult:
    scanned: int = 0
    newly_indexed: int = 0
    unchanged_skipped: int = 0
    pruned_missing: int = 0
    errors: int = 0


class ExistingLibraryScanner:
    """Indexes existing Synology Photos media so migrations never create duplicates."""

    def __init__(self, settings: Settings, db: StateDB) -> None:
        self.settings = settings
        self.db = db
        self._prev_cpu_sample: tuple[int, int, int] | None = None

    def _effective_max_workers(self) -> int:
        configured = getattr(self.settings, "index_workers", 2)
        return max(1, min(int(configured), MAX_INDEX_WORKERS))

    def _sample_system_load(self) -> tuple[float | None, float | None]:
        """Return `(cpu_busy_pct, iowait_pct)` (0..100) since last sample."""
        cur = _read_proc_stat_cpu_and_iowait()
        if cur is None:
            return None, None
        prev = self._prev_cpu_sample
        self._prev_cpu_sample = cur
        if prev is None:
            return None, None
        d_total = cur[2] - prev[2]
        if d_total <= 0:
            return None, None
        d_busy = max(0, cur[0] - prev[0])
        d_iowait = max(0, cur[1] - prev[1])
        cpu_pct = min(100.0, max(0.0, (d_busy / d_total) * 100.0))
        iowait_pct = min(100.0, max(0.0, (d_iowait / d_total) * 100.0))
        return cpu_pct, iowait_pct

    def _sample_system_cpu_pct(self) -> float | None:
        """Return system-wide CPU busy percentage (0..100, excluding disk iowait) since last sample."""
        cpu_pct, _ = self._sample_system_load()
        return cpu_pct

    def _compute_active_limit(
        self,
        max_workers: int,
        current_limit: int,
        *,
        cpu_pct: float | None = None,
        iowait_pct: float | None = None,
    ) -> tuple[int, float, str]:
        """CPU and disk-I/O politeness throttle: shed concurrency under heavy CPU or USB disk saturation.

        Returns `(active_worker_limit, optional_yield_sleep_seconds, throttle_reason)`.
        """
        if cpu_pct is None and iowait_pct is None:
            cpu_pct, iowait_pct = self._sample_system_load()

        # 1. Disk iowait politeness (even with 1 worker, yield briefly on saturated USB disks)
        io_limit = max_workers
        io_sleep = 0.0
        io_reason = ""
        if iowait_pct is not None:
            if iowait_pct >= _IOWAIT_HEAVY_PCT:
                io_limit = 1
                io_sleep = 0.15
                io_reason = f"Disk IO {round(iowait_pct)}%"
            elif iowait_pct >= _IOWAIT_THROTTLE_PCT:
                io_limit = 1
                io_sleep = 0.05
                io_reason = f"Disk IO {round(iowait_pct)}%"

        # 2. CPU politeness throttle (with hysteresis)
        cpu_limit = max_workers
        cpu_sleep = 0.0
        cpu_reason = ""
        if max_workers > 1 and cpu_pct is not None:
            throttle_pct = float(getattr(self.settings, "index_throttle_cpu_pct", 90))
            yield_pct = float(getattr(self.settings, "index_yield_cpu_pct", 100))
            if yield_pct < throttle_pct:
                yield_pct = throttle_pct
            recover_pct = throttle_pct * 0.85

            if cpu_pct >= yield_pct:
                cpu_limit, cpu_sleep, cpu_reason = 1, 0.05, f"CPU {round(cpu_pct)}%"
            elif cpu_pct >= throttle_pct:
                cpu_limit, cpu_sleep, cpu_reason = 1, 0.0, f"CPU {round(cpu_pct)}%"
            elif current_limit < max_workers and cpu_pct >= recover_pct:
                cpu_limit, cpu_sleep, cpu_reason = current_limit, 0.0, f"CPU {round(cpu_pct)}%"

        final_limit = max(1, min(io_limit, cpu_limit))
        final_sleep = max(io_sleep, cpu_sleep)
        if io_reason and cpu_reason:
            final_reason = f"{cpu_reason}, {io_reason}"
        else:
            final_reason = io_reason or cpu_reason
        return final_limit, final_sleep, final_reason

    _missing_dir_logged: ClassVar[set[str]] = set()

    def scan(
        self,
        *,
        on_progress: Callable[[int, int], None] | None = None,
        on_detail: Callable[[int, int, int, int], None] | None = None,
        on_telemetry: Callable[[int, int, bool, str], None] | None = None,
    ) -> LibraryScanResult:
        """Incrementally index all existing media files under PHOTOS_DIR.

        Uses a bounded, low-priority (`nice +10`) ThreadPoolExecutor for CPU-bound
        hashing/decoding (Pillow C codecs & hashlib release the GIL) while keeping
        pre-dispatch skip checks, single-writer SQLite upserts, and monotonic progress
        strictly on the main thread.
        """
        photos_dir = self.settings.photos_dir
        result = LibraryScanResult()
        if not photos_dir.is_dir():
            key = str(photos_dir)
            if key not in self._missing_dir_logged:
                self._missing_dir_logged.add(key)
                logger.info(
                    "Photos directory %s does not exist (unused space); skipping scan.",
                    photos_dir,
                )
            return result

        indexed_by_path = self.db.get_indexed_files_by_rel_path()
        compute_visual = self.settings.dedup_mode != "strict_hash"

        # 1. Discover media files while pruning Synology system directories in-place
        discovered: list[tuple[Path, str]] = []
        last_discovery_log = time.monotonic()
        for root, dirs, files in os.walk(photos_dir):
            dirs[:] = [
                d for d in dirs if d not in IGNORED_DIR_NAMES and not d.startswith(".")
            ]
            root_path = Path(root)
            for filename in sorted(files):
                full_path = root_path / filename
                if not is_media_file(full_path):
                    continue
                rel_posix = full_path.relative_to(photos_dir).as_posix()
                discovered.append((full_path, rel_posix))
                now_d = time.monotonic()
                if len(discovered) % 5000 == 0 or (now_d - last_discovery_log) >= 30.0:
                    logger.info(
                        "NAS library discovery in progress: %d media files found under %s",
                        len(discovered),
                        photos_dir,
                    )
                    last_discovery_log = now_d

        total = len(discovered)
        present_paths: set[str] = set()
        if total == 0:
            result.pruned_missing = self.db.prune_missing_existing_nas_media(present_paths)
            return result

        logger.info(
            "NAS library discovery complete: %d media files found; starting incremental index",
            total,
        )

        max_workers = self._effective_max_workers()
        active_limit = max_workers
        yield_sleep = 0.0
        throttle_reason = ""
        # Prime baseline /proc/stat CPU + iowait counters before indexing begins
        self._prev_cpu_sample = _read_proc_stat_cpu_and_iowait()
        last_load_check = time.monotonic()
        last_index_log = time.monotonic()
        completed = 0

        def _emit_telemetry(active: int, throttled: bool, reason: str) -> None:
            if on_telemetry is not None:
                on_telemetry(active, max_workers, throttled, reason)

        def _emit_progress() -> None:
            nonlocal last_index_log
            if completed % 25 == 0 or completed == total:
                if on_progress:
                    on_progress(completed, total)
                if on_detail:
                    on_detail(completed, total, result.newly_indexed, result.unchanged_skipped)
            now_p = time.monotonic()
            if completed == total or completed % 500 == 0 or (now_p - last_index_log) >= 60.0:
                logger.info(
                    "NAS library index progress: %d/%d (%d newly indexed, %d unchanged, %d errors)",
                    completed,
                    total,
                    result.newly_indexed,
                    result.unchanged_skipped,
                    result.errors,
                )
                last_index_log = now_p

        def _commit_future(
            fut: concurrent.futures.Future[MediaFingerprint],
            item: _PendingWorkItem,
        ) -> None:
            nonlocal completed
            try:
                fp = fut.result()
                self.db.upsert_existing_nas_media(
                    sha256=fp.sha256,
                    pixel_sha256=fp.pixel_sha256,
                    dhash=fp.dhash,
                    width=fp.width,
                    height=fp.height,
                    sharpness=fp.sharpness,
                    quality_score=fp.quality_score,
                    filename=item.full_path.name,
                    dest_rel_path=item.rel_posix,
                    file_size=item.file_size,
                    file_mtime_ns=item.file_mtime_ns,
                    taken_at=fp.exif_taken_at,
                    visual_status=fp.visual_status,
                )
                result.newly_indexed += 1
            except Exception as exc:
                result.errors += 1
                logger.warning("Failed indexing existing NAS file %s: %s", item.rel_posix, exc)
            finally:
                completed += 1
                _emit_progress()

        pending: dict[concurrent.futures.Future[MediaFingerprint], _PendingWorkItem] = {}

        def _drain_some(target_max_pending: int) -> None:
            while len(pending) > target_max_pending:
                done, _ = concurrent.futures.wait(
                    pending.keys(), return_when=concurrent.futures.FIRST_COMPLETED
                )
                for fut in done:
                    item = pending.pop(fut)
                    _commit_future(fut, item)

        _emit_telemetry(active_limit, False, "")
        try:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=max_workers,
                thread_name_prefix="nas-indexer",
                initializer=_lower_worker_priority,
            ) as pool:
                for full_path, rel_posix in discovered:
                    present_paths.add(rel_posix)
                    result.scanned += 1
                    try:
                        stat = full_path.stat()
                    except Exception as exc:
                        result.errors += 1
                        logger.warning("Failed indexing existing NAS file %s: %s", rel_posix, exc)
                        completed += 1
                        _emit_progress()
                        continue

                    # Pre-dispatch skip check on the main thread (never submits unchanged files)
                    existing_meta = indexed_by_path.get(rel_posix)
                    visual_stable = (
                        existing_meta is not None
                        and (
                            existing_meta["has_visual"]
                            or existing_meta.get("visual_status") == "undecodable"
                        )
                    )
                    if (
                        existing_meta is not None
                        and existing_meta["file_size"] == stat.st_size
                        and existing_meta["file_mtime_ns"] == stat.st_mtime_ns
                        and (not compute_visual or visual_stable or not self._is_image(full_path))
                    ):
                        result.unchanged_skipped += 1
                        completed += 1
                        _emit_progress()
                        continue

                    # Periodically refresh CPU + disk I/O politeness throttle
                    now = time.monotonic()
                    if (now - last_load_check) >= _LOAD_CHECK_INTERVAL_SECONDS:
                        new_limit, new_sleep, new_reason = self._compute_active_limit(
                            max_workers, active_limit
                        )
                        is_throttled = new_limit < max_workers or new_sleep > 0
                        if (
                            new_limit != active_limit
                            or (new_sleep > 0) != (yield_sleep > 0)
                            or new_reason != throttle_reason
                        ):
                            _emit_telemetry(new_limit, is_throttled, new_reason)
                        active_limit, yield_sleep, throttle_reason = new_limit, new_sleep, new_reason
                        last_load_check = now

                    # Bound in-flight futures to active_limit so decoded images never pile up in RAM
                    _drain_some(max(0, active_limit - 1))
                    if yield_sleep > 0:
                        time.sleep(yield_sleep)

                    fut = pool.submit(_compute_fingerprint_worker, full_path, compute_visual)
                    pending[fut] = _PendingWorkItem(
                        full_path=full_path,
                        rel_posix=rel_posix,
                        file_size=stat.st_size,
                        file_mtime_ns=stat.st_mtime_ns,
                    )

                # Drain all remaining in-flight work before pruning
                _drain_some(0)
        finally:
            _emit_telemetry(0, False, "")

        # Remove stale records for existing-NAS files that were deleted from disk
        result.pruned_missing = self.db.prune_missing_existing_nas_media(present_paths)
        return result

    @staticmethod
    def _is_image(path: Path) -> bool:
        from gphotos_synology.takeout.matcher import is_video_file

        return not is_video_file(path)
