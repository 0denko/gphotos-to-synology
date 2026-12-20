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


def test_issue_31_album_sync_prioritizes_ready_synology_item_ids_over_unresolved(tmp_path: Path) -> None:
    """Items that already have synology_item_id sync before unresolved items (no head-of-line blocking)."""
    cm = _make_settings(tmp_path)
    db = StateDB(cm.settings.db_path)

    class _SlowUnresolvedClient(_FakeSynoPhotosClient):
        def resolve_item_id(self, _rel_path: str) -> int | None:
            return None  # unresolved items stay pending

    pipe = MigrationPipeline(cm, db, synology_client_factory=_SlowUnresolvedClient)

    # Insert 5 UNRESOLVED items first (lower IDs)
    for i in range(5):
        mid = db.upsert_existing_nas_media(
            sha256=f"{i:064x}",
            pixel_sha256="",
            dhash="",
            filename=f"unres_{i}.jpg",
            dest_rel_path=f"2026/01/unres_{i}.jpg",
            file_size=1024,
            file_mtime_ns=1_700_000_000_000_000_000 + i,
            taken_at="2026-01-01T00:00:00+00:00",
        )
        db.add_media_to_album("AlbumA", mid)

    # Insert 5 READY items second (higher IDs, already have synology_item_id)
    for i in range(5, 10):
        mid = db.upsert_existing_nas_media(
            sha256=f"{i:064x}",
            pixel_sha256="",
            dhash="",
            filename=f"ready_{i}.jpg",
            dest_rel_path=f"2026/01/ready_{i}.jpg",
            file_size=1024,
            file_mtime_ns=1_700_000_000_000_000_000 + i,
            taken_at="2026-01-01T00:00:00+00:00",
        )
        db.set_media_synology_id(mid, 1000 + i)
        db.add_media_to_album("AlbumA", mid)

    st_before = db.get_stats()
    assert st_before["pending_album_ready"] == 5
    assert st_before["pending_album_unresolved"] == 5

    # Bounded slice of 5 MUST pick the 5 ready items first and sync all 5!
    synced = pipe.sync_pending_albums(max_items=5)
    assert synced == 5

    st_after = db.get_stats()
    assert st_after["synced_album_items"] == 5
    assert st_after["pending_album_ready"] == 0
    assert st_after["pending_album_unresolved"] == 5


def test_issue_31_scheduler_reslices_backlog_promptly_without_sleeping_poll_interval(tmp_path: Path) -> None:
    """When pending backlog remains after a bounded slice, scheduler reslices in seconds and skips full NAS index."""
    import time

    cm = _make_settings(tmp_path)
    cm.update({"poll_interval_minutes": 60, "ocr_enabled": False, "synology_api_enabled": True})
    db = StateDB(cm.settings.db_path)

    pipe = MigrationPipeline(cm, db, synology_client_factory=_FakeSynoPhotosClient)
    index_calls = 0
    orig_index = pipe.index_existing_library

    def _counting_index() -> dict[str, int]:
        nonlocal index_calls
        index_calls += 1
        return orig_index()

    pipe.index_existing_library = _counting_index  # type: ignore[method-assign]

    # Seed 6 pending ready album items (real files on disk so initial NAS index keeps them)
    img_dir = cm.settings.photos_dir / "2026" / "01"
    img_dir.mkdir(parents=True, exist_ok=True)
    for i in range(6):
        fp = img_dir / f"s_{i}.jpg"
        fp.write_bytes(f"photo-{i}".encode())
        st = fp.stat()
        mid = db.upsert_existing_nas_media(
            sha256=compute_file_sha256(fp),
            pixel_sha256="",
            dhash="",
            filename=fp.name,
            dest_rel_path=f"2026/01/{fp.name}",
            file_size=st.st_size,
            file_mtime_ns=st.st_mtime_ns,
            taken_at="2026-01-01T00:00:00+00:00",
        )
        db.set_media_synology_id(mid, 2000 + i)
        db.add_media_to_album("SliceAlbum", mid)

    orig_sync = pipe.sync_pending_albums
    pipe.sync_pending_albums = lambda **kw: orig_sync(**{**kw, "max_items": 2})  # type: ignore[method-assign]

    sched = BackgroundScheduler(
        cm,
        db,
        pipe,
        backlog_slice_delay_seconds=0.05,
        initial_delay_seconds=0.0,
    )
    sched.start()
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if db.get_stats()["synced_album_items"] >= 6:
                break
            time.sleep(0.05)
        assert db.get_stats()["synced_album_items"] == 6
        assert index_calls == 1, f"Expected full NAS index once (initial poll), got {index_calls}"
    finally:
        sched.stop()


def test_issue_31_synology_item_set_handles_120_and_103_fallbacks() -> None:
    """SynologyPhotosClient.update_item_description uses method='set' and caches working param/version."""
    from gphotos_synology.synology.photos_api import SynologyAPIError, SynologyPhotosClient

    # Case 1: DSM expects JSON array id on method="set" (scalar id returns code=120)
    client = SynologyPhotosClient(Settings(synology_url="https://127.0.0.1:5001"))
    calls: list[tuple[str, int, Any]] = []

    def _fake_entry_array(api: str, method: str, version: int = 1, params: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
        item_id = (params or {}).get("id")
        calls.append((method, version, item_id))
        if method == "set" and version == 1 and isinstance(item_id, int):
            raise SynologyAPIError(f"{api}.{method} failed with Synology error code 120", code=120)
        return {}

    client._entry_request = _fake_entry_array  # type: ignore[method-assign]
    client.update_item_description(99, "[OCR] receipt")
    assert calls == [("set", 1, 99), ("set", 1, "[99]")]
    # Second call uses cached array-id spec directly
    client.update_item_description(100, "[OCR] receipt 2")
    assert calls == [("set", 1, 99), ("set", 1, "[99]"), ("set", 1, "[100]")]

    # Case 2: DSM rejects set v1 with code=103 and succeeds on set v2
    client2 = SynologyPhotosClient(Settings(synology_url="https://127.0.0.1:5001"))
    calls2: list[tuple[str, int]] = []

    def _fake_entry_v2(api: str, method: str, version: int = 1, **_kw: Any) -> dict[str, Any]:
        calls2.append((method, version))
        if version == 1:
            raise SynologyAPIError(f"{api}.{method} failed with Synology error code 103", code=103)
        return {}

    client2._entry_request = _fake_entry_v2  # type: ignore[method-assign]
    client2.update_item_description(99, "[OCR] receipt")
    assert calls2 == [("set", 1), ("set", 1), ("set", 2)]
    client2.update_item_description(100, "[OCR] receipt 2")
    assert calls2 == [("set", 1), ("set", 1), ("set", 2), ("set", 2)]


def test_issue_30_p1_readiness_checklist_and_stale_ui_wiring() -> None:
    """Overview includes Readiness Checklist, stale-connection banner, freshness indicator, and plain Settings labels."""
    root = Path(__file__).resolve().parents[1]
    html = (root / "src/gphotos_synology/web/static/index.html").read_text(encoding="utf-8")
    js = (root / "src/gphotos_synology/web/static/app.js").read_text(encoding="utf-8")

    # Readiness checklist & stale/loading state hooks
    for token in (
        'id="readiness-card"',
        'id="readiness-list"',
        'id="readiness-summary-badge"',
        'id="stale-banner"',
        'id="btn-retry-connection"',
        'id="status-updated-at"',
        "Check for New Takeout Exports Every (minutes)",
        "Pause Imports When Free NAS Space Drops Below (GB)",
        "How Duplicates Are Matched",
    ):
        assert token in html, f"Missing {token!r} in index.html"

    for token in ("renderReadinessChecklist", "updateStatusFreshness", "consecutiveStatusFailures"):
        assert token in js, f"Missing {token!r} in app.js"


