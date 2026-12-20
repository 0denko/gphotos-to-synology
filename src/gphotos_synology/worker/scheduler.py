"""Background daemon scheduler with multi-user profile cycling, pause/resume, and manual triggers."""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from gphotos_synology.config import ConfigManager
from gphotos_synology.database import StateDB
from gphotos_synology.takeout.extractor import cleanup_stale_temp_files
from gphotos_synology.worker.pipeline import MigrationPipeline

if TYPE_CHECKING:
    from gphotos_synology.profiles import ProfileRegistry

logger = logging.getLogger(__name__)


class BackgroundScheduler:
    """Runs MigrationPipeline continuously across all enabled Synology user profiles."""

    def __init__(
        self,
        config_manager: ConfigManager,
        db: StateDB,
        pipeline: MigrationPipeline,
        *,
        registry: ProfileRegistry | None = None,
        backlog_slice_delay_seconds: float = 3.0,
        initial_delay_seconds: float = 3.0,
    ) -> None:
        self.config_manager = config_manager
        self.db = db
        self.pipeline = pipeline
        self.registry = registry
        self._backlog_slice_delay_seconds = max(0.05, float(backlog_slice_delay_seconds))
        self._initial_delay_seconds = max(0.0, float(initial_delay_seconds))

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._run_lock = threading.Lock()
        self._queue_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._trigger_queue: list[tuple[str, str | None]] = []
        self._last_full_poll_mono: float | None = None

        paused_raw = self.db.get_state("worker_paused", "false")
        self._paused = paused_raw == "true"

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def pending_triggers(self) -> list[tuple[str, str | None]]:
        with self._queue_lock:
            return list(self._trigger_queue)

    def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        # Recover any interrupted upgrade swaps and clean stale .tmp.<pid> files on startup
        for pipe in self._all_pipelines():
            try:
                pipe.recover_in_progress_upgrades()
                cleanup_stale_temp_files(pipe.config_manager.settings.photos_dir, max_age_seconds=300.0)
            except Exception as exc:
                logger.warning("Startup recovery check failed: %s", exc)
        self._thread = threading.Thread(
            target=self._loop,
            name="gphotos-migrator-worker",
            daemon=True,
        )
        self._thread.start()
        self.db.log_event("INFO", "scheduler", "Background migration worker started")

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=10.0)
        for pipe in self._all_pipelines():
            with contextlib.suppress(Exception):
                cleanup_stale_temp_files(pipe.config_manager.settings.photos_dir, max_age_seconds=0.0)
        self.db.log_event("INFO", "scheduler", "Background migration worker stopped")

    def _all_pipelines(self) -> list[MigrationPipeline]:
        if self.registry is not None:
            return [ctx.pipeline for ctx in self.registry.enabled_contexts()]
        return [self.pipeline]

    def pause(self) -> None:
        self._paused = True
        self.db.set_state("worker_paused", "true")
        for pipe in self._all_pipelines():
            pipe._set_progress(
                state="paused",
                current_step="Worker paused by user",
                next_run_at=None,
            )
        self.db.log_event("INFO", "scheduler", "Background worker paused")

    def resume(self) -> None:
        self._paused = False
        self.db.set_state("worker_paused", "false")
        for pipe in self._all_pipelines():
            pipe._set_progress(state="idle", current_step="Worker resumed")
        self.db.log_event("INFO", "scheduler", "Background worker resumed")
        self._wake_event.set()

    def trigger_now(
        self,
        *,
        profile_id: str | None = None,
        albums_only: bool = False,
        index_existing_only: bool = False,
        ocr_only: bool = False,
    ) -> None:
        if ocr_only:
            mode = "ocr_only"
        elif index_existing_only:
            mode = "index_existing"
        elif albums_only:
            mode = "albums_only"
        else:
            mode = "full"
        entry = (mode, profile_id)
        with self._queue_lock:
            if entry not in self._trigger_queue:
                self._trigger_queue.append(entry)
        self._wake_event.set()

    def _pop_trigger(self) -> tuple[str | None, str | None]:
        with self._queue_lock:
            if self._trigger_queue:
                return self._trigger_queue.pop(0)
        return (None, None)

    def _has_queued_triggers(self) -> bool:
        with self._queue_lock:
            return bool(self._trigger_queue)

    def _any_pending_backlog(self) -> bool:
        return any(pipe.has_pending_backlog() for pipe in self._all_pipelines())

    def _resolve_targets(self, profile_id: str | None) -> list[MigrationPipeline]:
        if self.registry is None:
            return [self.pipeline]
        if profile_id:
            try:
                return [self.registry.get_context(profile_id).pipeline]
            except KeyError:
                return []
        return [ctx.pipeline for ctx in self.registry.enabled_contexts()]

    def _loop(self) -> None:
        # Run a quick initial check after container boot unless paused
        if self._initial_delay_seconds > 0:
            self._wake_event.wait(timeout=self._initial_delay_seconds)

        while not self._stop_event.is_set():
            self._wake_event.clear()
            explicit_mode, target_profile = self._pop_trigger()
            interval_s = max(60, self.config_manager.settings.poll_interval_minutes * 60)
            now_mono = time.monotonic()
            poll_due = (
                self._last_full_poll_mono is None
                or (now_mono - self._last_full_poll_mono) >= interval_s
            )
            mode = explicit_mode if explicit_mode is not None else ("full" if poll_due else "backlog_slice")
            pause_fn = lambda: self._paused  # noqa: E731

            if not self._paused:
                with self._run_lock:
                    targets = self._resolve_targets(target_profile)
                    for pipe in targets:
                        if self._stop_event.is_set() or self._paused:
                            break
                        if mode == "albums_only":
                            pipe.sync_pending_albums(
                                stop_event=self._stop_event,
                                pause_check=pause_fn,
                            )
                            pipe._set_post_slice_progress(pause_check=pause_fn)
                        elif mode == "index_existing":
                            pipe.index_existing_library()
                            pipe._set_post_slice_progress(pause_check=pause_fn)
                        elif mode == "ocr_only":
                            pipe.run_ocr_pass(
                                stop_event=self._stop_event,
                                pause_check=pause_fn,
                                max_items=50,
                            )
                            pipe._set_post_slice_progress(pause_check=pause_fn)
                        elif mode == "backlog_slice":
                            if pipe.has_pending_backlog():
                                pipe.run_backlog_slice(
                                    stop_event=self._stop_event,
                                    pause_check=pause_fn,
                                )
                        else:
                            pipe.run_cycle(
                                stop_event=self._stop_event,
                                pause_check=pause_fn,
                            )
                    if mode == "full":
                        self._last_full_poll_mono = time.monotonic()
            else:
                for pipe in self._all_pipelines():
                    pipe._set_progress(
                        state="paused",
                        current_step="Worker paused by user",
                        next_run_at=None,
                    )

            # Drain any queued manual triggers immediately without waiting
            if not self._paused and self._has_queued_triggers():
                continue

            interval_s = max(60, self.config_manager.settings.poll_interval_minutes * 60)
            if self._paused:
                for pipe in self._all_pipelines():
                    pipe._set_progress(next_run_at=None)
                self._wake_event.wait(timeout=interval_s)
            elif self._any_pending_backlog():
                # Promptly reschedule next bounded slice in seconds instead of sleeping full poll interval (Issue #31)
                wait_s = self._backlog_slice_delay_seconds
                next_dt = datetime.now(UTC) + timedelta(seconds=wait_s)
                for pipe in self._all_pipelines():
                    pipe._set_progress(next_run_at=next_dt.isoformat())
                self._wake_event.wait(timeout=wait_s)
            else:
                next_dt = datetime.now(UTC) + timedelta(seconds=interval_s)
                for pipe in self._all_pipelines():
                    pipe._set_progress(next_run_at=next_dt.isoformat())
                self._wake_event.wait(timeout=interval_s)
