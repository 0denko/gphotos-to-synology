"""Regression tests for P0 Issues #29, #31, and #32 (job queue, bounded slices, progress contract, dedup safety)."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from gphotos_synology.config import ConfigManager, Settings
from gphotos_synology.database import StateDB
from gphotos_synology.main import create_app
from gphotos_synology.synology.dedup_endstate import build_dedup_plan
from gphotos_synology.takeout.extractor import compute_file_sha256
from gphotos_synology.worker.pipeline import MigrationPipeline
from gphotos_synology.worker.scheduler import BackgroundScheduler


class _FakeSynoPhotosClient:
    def __init__(self, _settings: Any) -> None:
        self.added: list[tuple[int, list[int]]] = []

    def __enter__(self) -> _FakeSynoPhotosClient:
        return self

    def __exit__(self, *_args: Any) -> None:
        return None

    def get_or_create_album(self, _name: str) -> int:
        return 42

    def resolve_item_id(self, rel_path: str) -> int | None:
        return abs(hash(rel_path)) % 100000 + 1

    def add_items_to_album(self, album_id: int, item_ids: list[int]) -> None:
        self.added.append((album_id, list(item_ids)))


def _make_settings(tmp_path: Path) -> ConfigManager:
    photos_dir = tmp_path / "photos"
    photos_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        data_dir=tmp_path / "data",
        photos_dir=photos_dir,
        inbox_dir=tmp_path / "inbox",
        work_dir=tmp_path / "work",
        synology_api_enabled=True,
        ocr_enabled=True,
    )
    settings.ensure_directories()
    return ConfigManager(settings)


def test_issues_29_31_album_sync_progress_contract_bounded_slice_and_pause(tmp_path: Path) -> None:
    """Album sync reports overall synced/total, batch x/N, respects max_items & album_sync_paused, and logs progress."""
    cm = _make_settings(tmp_path)
    db = StateDB(cm.settings.db_path)
    pipe = MigrationPipeline(cm, db, synology_client_factory=_FakeSynoPhotosClient)

    # Seed 10 pending album items
    for i in range(10):
        mid = db.upsert_existing_nas_media(
            sha256=f"{i:064x}",
            pixel_sha256="",
            dhash="",
            filename=f"img_{i}.jpg",
            dest_rel_path=f"2026/01/img_{i}.jpg",
            file_size=1024,
            file_mtime_ns=1_700_000_000_000_000_000 + i,
            taken_at="2026-01-01T00:00:00+00:00",
            width=100,
            height=100,
            sharpness=1.0,
            quality_score=1.0,
            visual_status="ok",
        )
        db.add_media_to_album("Vacation", mid)

    # Bounded slice of 4 items
    synced = pipe.sync_pending_albums(max_items=4)
    assert synced == 4
    prog = pipe.get_progress()
    assert prog["processed_files"] == 4
    assert prog["total_files"] == 10
    assert prog["batch_processed"] == 4
    assert prog["batch_total"] == 4
    assert prog["determinate"] is True
    assert "4 synced" in prog["last_batch_summary"]

    # Pause album sync -> next slice does 0 items and queue snapshot explains why
    pipe.set_album_sync_paused(True)
    assert pipe.sync_pending_albums(max_items=4) == 0

    pipe.set_stage_priority("ocr_first")
    snap = pipe.get_queue_snapshot(is_paused=False)
    assert snap["priority"] == "ocr_first"
    assert snap["album_sync_paused"] is True
    stage_ids = [s["id"] for s in snap["stages"]]
    assert stage_ids == ["index_nas", "ocr", "sync_albums", "dedup"]
    alb_stage = next(s for s in snap["stages"] if s["id"] == "sync_albums")
    assert alb_stage["state"] == "paused"
    assert "paused" in alb_stage["waiting_reason"].lower()


def test_issue_31_scheduler_deduplicated_trigger_queue(tmp_path: Path) -> None:
    """Multiple manual triggers are queued in FIFO order without dropping earlier requests (no last-wins)."""
    cm = _make_settings(tmp_path)
    db = StateDB(cm.settings.db_path)
    pipe = MigrationPipeline(cm, db)
    sched = BackgroundScheduler(cm, db, pipe)

    sched.trigger_now(ocr_only=True)
    sched.trigger_now(albums_only=True)
    sched.trigger_now(ocr_only=True)  # duplicate deduplicated
    assert sched.pending_triggers() == [("ocr_only", None), ("albums_only", None)]


def test_issue_32_plan_hash_changes_when_paths_change_with_same_counts_and_bytes(tmp_path: Path) -> None:
    """plan_hash hashes exact action paths, not just summary counts/bytes."""
    cm = _make_settings(tmp_path)
    db = StateDB(cm.settings.db_path)
    photos_dir = cm.settings.photos_dir

    content = b"identical-photo-bytes-12345"
    (photos_dir / "Trip").mkdir(parents=True)
    (photos_dir / "Trip(1)").mkdir(parents=True)
    f1 = photos_dir / "Trip" / "a.jpg"
    f2 = photos_dir / "Trip(1)" / "b.jpg"
    f1.write_bytes(content)
    f2.write_bytes(content)
    sha = compute_file_sha256(f1)

    for rel, fp in (("Trip/a.jpg", f1), ("Trip(1)/b.jpg", f2)):
        st = fp.stat()
        db.upsert_existing_nas_media(
            sha256=sha,
            pixel_sha256="",
            dhash="",
            filename=fp.name,
            dest_rel_path=rel,
            file_size=st.st_size,
            file_mtime_ns=st.st_mtime_ns,
            taken_at="2026-01-01T00:00:00+00:00",
            width=100,
            height=100,
            sharpness=1.0,
            quality_score=1.0,
            visual_status="ok",
        )

    plan1 = build_dedup_plan(photos_dir, db)

    # Rename Trip(1)/b.jpg -> Trip(1)/c.jpg (same counts, same bytes, same variant dir, different path!)
    f3 = photos_dir / "Trip(1)" / "c.jpg"
    f2.rename(f3)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE media_paths SET dest_rel_path = ? WHERE dest_rel_path = ?",
            ("Trip(1)/c.jpg", "Trip(1)/b.jpg"),
        )

    plan2 = build_dedup_plan(photos_dir, db)
    assert plan1.total_bytes_reclaimable == plan2.total_bytes_reclaimable
    assert plan1.total_variant_dups_to_remove == plan2.total_variant_dups_to_remove
    assert plan1.plan_hash != plan2.plan_hash


def test_issue_32_dedup_op_lock_conflict_queue_control_and_confirm_modal(tmp_path: Path) -> None:
    """Dedup execute rejects with 409 when pipeline._op_lock is held; queue-control, dedup/stop, and confirm modal work."""
    settings = Settings(
        data_dir=tmp_path / "data",
        photos_dir=tmp_path / "photos",
        inbox_dir=tmp_path / "inbox",
        work_dir=tmp_path / "work",
        api_token="test-api-token",
    )
    app = create_app(base_settings=settings, start_worker=False)

    with TestClient(
        app,
        headers={
            "Authorization": "Bearer test-api-token",
            "X-Requested-With": "XMLHttpRequest",
        },
    ) as client:
        # 1. Queue control endpoint persists priority & album_sync_paused and surfaces in /api/status
        r_qc = client.post(
            "/api/actions/queue-control",
            json={"priority": "ocr_first", "album_sync_paused": True},
        )
        assert r_qc.status_code == 200
        assert r_qc.json()["queue"]["priority"] == "ocr_first"
        assert r_qc.json()["queue"]["album_sync_paused"] is True

        st = client.get("/api/status").json()
        assert st["queue"]["priority"] == "ocr_first"
        assert st["queue"]["album_sync_paused"] is True

        # 2. Dedup execute returns 409 when pipeline._op_lock is held on another thread
        plan = client.get("/api/dedup/plan").json()["plan"]
        pctx = app.state.ctx.registry.get_context("default")
        acquired = threading.Event()
        release = threading.Event()

        def _hold_lock() -> None:
            with pctx.pipeline._op_lock:
                acquired.set()
                release.wait(timeout=5.0)

        t = threading.Thread(target=_hold_lock, daemon=True)
        t.start()
        assert acquired.wait(timeout=2.0)
        try:
            r_conflict = client.post(
                "/api/dedup/execute",
                json={
                    "plan_hash": plan["plan_hash"],
                    "confirm_backup_acknowledged": True,
                    "sync": True,
                },
            )
            assert r_conflict.status_code == 409
            assert "busy" in r_conflict.json()["detail"].lower()
        finally:
            release.set()
            t.join(timeout=2.0)

        # 3. Dedup stop endpoint is available
        r_stop = client.post("/api/dedup/stop")
        assert r_stop.status_code == 200
        assert r_stop.json()["ok"] is True

        # 4. UI exposes Pipeline Queue panel, Stop Dedup button, and DSM Confirmation Modal
        html = client.get("/").text
        for token in (
            'id="pipeline-queue-panel"',
            'id="queue-priority-select"',
            'id="btn-toggle-album-sync"',
            'id="btn-dedup-stop"',
            'id="confirm-modal"',
            'id="btn-confirm-ok"',
        ):
            assert token in html, f"Missing {token}"
        js = client.get("/static/app.js").text
        assert "confirmAction" in js
        assert "renderPipelineQueue" in js
