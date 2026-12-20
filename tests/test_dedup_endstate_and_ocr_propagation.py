"""Tests for Issue #21 (OCR propagation to duplicate media_paths) and Issue #22 (Deduplicated End State)."""

from __future__ import annotations

import io
import os
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from gphotos_synology.config import Settings
from gphotos_synology.database import StateDB
from gphotos_synology.main import create_app
from gphotos_synology.synology.dedup_endstate import build_dedup_plan, execute_dedup_plan
from gphotos_synology.synology.scanner import ExistingLibraryScanner
from gphotos_synology.takeout.ocr import OcrLine, read_existing_description
from gphotos_synology.worker.ocr_worker import OcrWorker


def _make_jpeg(seed: int, size: tuple[int, int] = (180, 120)) -> bytes:
    img = Image.new("RGB", size, color=(30 + seed * 25, 60, 110))
    draw = ImageDraw.Draw(img)
    draw.rectangle([10, 10, 70 + seed * 5, 90], fill=(240, 190, 40))
    draw.ellipse([80, 20, 160, 100], fill=(40, 200, 130))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


class _CountingOcrBackend:
    engine_name = "mock"

    def __init__(self, text: str = "COSTCO WHOLESALE RECEIPT TOTAL $42.50") -> None:
        self.text = text
        self.calls: int = 0

    def extract_lines(self, image_path: Path) -> list[OcrLine]:
        self.calls += 1
        return [OcrLine(text=self.text, confidence=0.96)]


class _FakeSynologyPhotosClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.descriptions: dict[int, str] = {}
        self.tags_by_item: dict[int, list[str]] = {}
        self._id_by_path: dict[str, int] = {}
        self._next_id = 100
        self._tag_ids: dict[str, int] = {}

    def login(self) -> None:
        return None

    def close(self) -> None:
        return None

    def resolve_item_id(self, rel_path: str) -> int | None:
        if rel_path not in self._id_by_path:
            self._next_id += 1
            self._id_by_path[rel_path] = self._next_id
        return self._id_by_path[rel_path]

    def get_item_description(self, item_id: int) -> str:
        return self.descriptions.get(item_id, "")

    def update_item_description(self, item_id: int, description: str) -> None:
        self.descriptions[item_id] = description

    def get_or_create_general_tag(self, tag_name: str) -> int:
        if tag_name not in self._tag_ids:
            self._tag_ids[tag_name] = len(self._tag_ids) + 1
        return self._tag_ids[tag_name]

    def add_tags_to_item(self, item_id: int, tag_ids: list[int]) -> None:
        rev = {v: k for k, v in self._tag_ids.items()}
        existing = self.tags_by_item.setdefault(item_id, [])
        for tid in tag_ids:
            name = rev[tid]
            if name not in existing:
                existing.append(name)


def test_issue21_ocr_propagates_to_all_three_media_paths_and_refreshes_size_mtime(
    tmp_path: Path,
) -> None:
    """Issue #21: OCR runs once per unique media_id, propagates EXIF + Synology API to all 3 paths,
    refreshes media_paths size/mtime so scanner skips all 3, and is idempotent on re-run."""
    photos_dir = tmp_path / "photos"
    for sub in ("ALL_PHOTOS", "Album1", "Album2"):
        (photos_dir / sub).mkdir(parents=True)

    raw = _make_jpeg(1)
    p1 = photos_dir / "ALL_PHOTOS" / "receipt.jpg"
    p2 = photos_dir / "Album1" / "receipt.jpg"
    p3 = photos_dir / "Album2" / "receipt.jpg"
    for p in (p1, p2, p3):
        p.write_bytes(raw)

    settings = Settings(
        data_dir=tmp_path / "config",
        work_dir=tmp_path / "work",
        inbox_dir=tmp_path / "inbox",
        photos_dir=photos_dir,
        ocr_enabled=True,
        ocr_write_exif=True,
        ocr_write_synology_api=True,
        ocr_auto_tag=True,
        synology_api_enabled=True,
        synology_username="admin",
        synology_password="pw",
    )
    settings.ensure_directories()
    db = StateDB(settings.db_path)

    scan1 = ExistingLibraryScanner(settings, db).scan()
    assert scan1.scanned == 3
    assert db.get_stats()["existing_nas_indexed"] == 1

    fake_syno = _FakeSynologyPhotosClient(settings)
    backend = _CountingOcrBackend("COSTCO WHOLESALE RECEIPT TOTAL $42.50")
    worker = OcrWorker(
        settings,
        db,
        backend=backend,
        synology_client_factory=lambda _s: fake_syno,  # type: ignore[arg-type]
    )
    summary = worker.run()
    assert backend.calls == 1  # OCR ran ONLY once!
    assert summary.processed == 1
    assert summary.with_text == 1
    assert summary.propagated_paths == 2
    assert summary.propagation_errors == 0

    # All 3 files have [OCR] EXIF description
    for p in (p1, p2, p3):
        desc = read_existing_description(p)
        assert "COSTCO WHOLESALE RECEIPT" in desc
        assert desc.count("[OCR]") == 1

    # All 3 Synology Photos items got description + receipt tag
    assert len(fake_syno.descriptions) == 3
    for item_id, desc in fake_syno.descriptions.items():
        assert "COSTCO WHOLESALE RECEIPT" in desc
        assert desc.count("[OCR]") == 1
        assert "receipt" in fake_syno.tags_by_item[item_id]

    # media_paths size/mtime refreshed -> scanner skips all 3 files with 0 hashes!
    scan2 = ExistingLibraryScanner(settings, db).scan()
    assert scan2.scanned == 3
    assert scan2.newly_indexed == 0
    assert scan2.unchanged_skipped == 3

    # Second run is a no-op and never duplicates [OCR] blocks
    summary2 = worker.run()
    assert backend.calls == 1
    assert summary2.processed == 0
    assert summary2.propagated_paths == 0


def test_issue21_readonly_duplicate_path_falls_back_to_api_and_backfill_works(
    tmp_path: Path,
) -> None:
    """Issue #21: read-only duplicate path falls back to Synology API without failing canonical OCR,
    and already-OCR'd items with unpropagated duplicate paths are backfilled without re-running OCR."""
    photos_dir = tmp_path / "photos"
    (photos_dir / "A").mkdir(parents=True)
    (photos_dir / "B").mkdir(parents=True)
    raw = _make_jpeg(2)
    pa = photos_dir / "A" / "doc.jpg"
    pb = photos_dir / "B" / "doc.jpg"
    pa.write_bytes(raw)
    pb.write_bytes(raw)

    settings = Settings(
        data_dir=tmp_path / "config",
        work_dir=tmp_path / "work",
        inbox_dir=tmp_path / "inbox",
        photos_dir=photos_dir,
        ocr_enabled=True,
        ocr_write_exif=True,
        ocr_write_synology_api=True,
        ocr_auto_tag=True,
        synology_api_enabled=True,
        synology_username="admin",
        synology_password="pw",
    )
    settings.ensure_directories()
    db = StateDB(settings.db_path)
    ExistingLibraryScanner(settings, db).scan()

    # Simulate an item that was already OCR'd BEFORE Issue #21 shipped (ocr_propagated_at IS NULL on B)
    media_rows = db.list_all_media_with_paths()
    mid = int(media_rows[0]["id"])
    db.update_media_ocr(mid, ocr_status="done", ocr_text="INVOICE #9001", ocr_tags=["receipt"])

    fake_syno = _FakeSynologyPhotosClient(settings)
    backend = _CountingOcrBackend("SHOULD NOT BE CALLED")
    worker = OcrWorker(
        settings,
        db,
        backend=backend,
        synology_client_factory=lambda _s: fake_syno,  # type: ignore[arg-type]
    )

    if os.geteuid() != 0:
        # Make the non-canonical duplicate read-only to test graceful API-only fallback
        canon_rel = str(media_rows[0]["dest_rel_path"])
        dup_file = pb if canon_rel == "A/doc.jpg" else pa
        os.chmod(dup_file, 0o444)
        try:
            bf_summary = worker.run()
            assert backend.calls == 0  # Backfill MUST NOT re-run OCR
            assert bf_summary.propagated_paths == 1
            assert bf_summary.propagation_errors == 0
            assert len(fake_syno.descriptions) == 1
            assert "INVOICE #9001" in next(iter(fake_syno.descriptions.values()))
        finally:
            os.chmod(dup_file, 0o644)
    else:
        bf_summary = worker.run()
        assert backend.calls == 0
        assert bf_summary.propagated_paths == 1


def test_issue22_variant_union_merge_cross_album_hardlink_and_plan_matches_execution(
    tmp_path: Path,
) -> None:
    """Issue #22: overlapping variant folders merge to exact union, variant folders removed only
    after union verified, cross-album copies atomically hardlinked, and plan numbers match execution."""
    photos_dir = tmp_path / "photos"
    base_album = photos_dir / "Google Photos" / "Family & friends"
    var1 = photos_dir / "Google Photos" / "Family & friends(1)"
    var2_du = photos_dir / "Google Photos" / "Family & friends(2)" / "date-unknown"
    all_photos = photos_dir / "Google Photos" / "ALL_PHOTOS"
    for d in (base_album, var1, var2_du, all_photos):
        d.mkdir(parents=True)

    img_a = _make_jpeg(1)  # in base + var1 + ALL_PHOTOS
    img_b = _make_jpeg(2)  # ONLY in var1 (must be moved into base_album union!)
    img_c = _make_jpeg(3)  # ONLY in var2/date-unknown (must be moved into base_album union!)

    (base_album / "a.jpg").write_bytes(img_a)
    (var1 / "a.jpg").write_bytes(img_a)
    (var1 / "b.jpg").write_bytes(img_b)
    (var2_du / "a.jpg").write_bytes(img_a)
    (var2_du / "c.jpg").write_bytes(img_c)
    (all_photos / "a.jpg").write_bytes(img_a)

    settings = Settings(
        data_dir=tmp_path / "config",
        work_dir=tmp_path / "work",
        inbox_dir=tmp_path / "inbox",
        photos_dir=photos_dir,
    )
    settings.ensure_directories()
    db = StateDB(settings.db_path)
    ExistingLibraryScanner(settings, db).scan()

    plan = build_dedup_plan(photos_dir, db)
    assert plan.total_unique_media == 3
    assert plan.total_paths == 6
    assert plan.total_moves_into_union == 2  # b.jpg and c.jpg
    assert plan.total_variant_dups_to_remove == 2  # var1/a.jpg and var2/date-unknown/a.jpg
    assert plan.total_hardlinks_planned == 1  # base_album/a.jpg <-> ALL_PHOTOS/a.jpg
    expected_reclaim = len(img_a) * 3
    assert plan.total_bytes_reclaimable == expected_reclaim

    # Execute the exact approved plan
    res = execute_dedup_plan(photos_dir, db, expected_plan_hash=plan.plan_hash)
    assert res.moves_completed == plan.total_moves_into_union
    assert res.variant_dups_removed == plan.total_variant_dups_to_remove
    assert res.hardlinks_created == plan.total_hardlinks_planned
    assert res.bytes_reclaimed == plan.total_bytes_reclaimable
    assert res.aborted_items == 0
    assert res.errors == 0

    # Verify exact union in survivor folder
    assert (base_album / "a.jpg").is_file()
    assert (base_album / "b.jpg").is_file()
    assert (base_album / "c.jpg").is_file()
    # Variant folders removed cleanly
    assert not var1.exists()
    assert not var2_du.exists()
    # Cross-album copy in ALL_PHOTOS is now a hardlink to base_album/a.jpg
    st_base = (base_album / "a.jpg").stat()
    st_all = (all_photos / "a.jpg").stat()
    assert st_base.st_ino == st_all.st_ino
    assert st_base.st_nlink == 2

    # Audit log recorded every action
    audit = db.list_dedup_audit_log(run_id=res.run_id)
    actions = {e["action"] for e in audit}
    assert {"merge_move", "delete_dup", "remove_empty_dir", "hardlink"}.issubset(actions)

    # Re-running plan & execution is completely idempotent (0 bytes left to reclaim)
    plan2 = build_dedup_plan(photos_dir, db)
    assert plan2.total_moves_into_union == 0
    assert plan2.total_variant_dups_to_remove == 0
    assert plan2.total_hardlinks_planned == 0
    assert plan2.already_hardlinked_count == 1
    assert plan2.total_bytes_reclaimable == 0


def test_issue22_hash_mismatch_aborts_item_without_deleting_and_last_copy_invariant(
    tmp_path: Path,
) -> None:
    """Issue #22: hash mismatch aborts without deleting anything; last-copy invariant refuses
    to delete the sole surviving copy of a hash."""
    photos_dir = tmp_path / "photos"
    base_album = photos_dir / "Albums" / "Trip"
    var1 = photos_dir / "Albums" / "Trip(1)"
    other_album = photos_dir / "Albums" / "Favorites"
    for d in (base_album, var1, other_album):
        d.mkdir(parents=True)

    img_x = _make_jpeg(4)
    img_y = _make_jpeg(5)
    (base_album / "x.jpg").write_bytes(img_x)
    (var1 / "x.jpg").write_bytes(img_x)
    (base_album / "y.jpg").write_bytes(img_y)
    (other_album / "y.jpg").write_bytes(img_y)

    settings = Settings(
        data_dir=tmp_path / "config",
        work_dir=tmp_path / "work",
        inbox_dir=tmp_path / "inbox",
        photos_dir=photos_dir,
    )
    settings.ensure_directories()
    db = StateDB(settings.db_path)
    ExistingLibraryScanner(settings, db).scan()

    # Corrupt other_album/y.jpg on disk AFTER indexing -> hash mismatch must abort hardlink
    (other_album / "y.jpg").write_bytes(_make_jpeg(6))

    res = execute_dedup_plan(photos_dir, db)
    assert res.aborted_items >= 1
    # Neither y.jpg was deleted or overwritten!
    assert (base_album / "y.jpg").is_file()
    assert (other_album / "y.jpg").is_file()
    assert (base_album / "y.jpg").stat().st_ino != (other_album / "y.jpg").stat().st_ino
    audit = db.list_dedup_audit_log(run_id=res.run_id)
    assert any(e["action"] == "abort_mismatch" for e in audit)

    # Last-copy invariant: if base_album/x.jpg is deleted before execution, var1/z.jpg is now
    # the sole remaining copy of img_x -> it is safely merged into base_album/z.jpg (never deleted!)
    var1.mkdir(parents=True, exist_ok=True)
    (var1 / "z.jpg").write_bytes(img_x)
    ExistingLibraryScanner(settings, db).scan()
    (base_album / "x.jpg").unlink()  # remove survivor so var1/z.jpg is now the LAST copy
    res2 = execute_dedup_plan(photos_dir, db)
    assert (base_album / "z.jpg").is_file()  # last copy preserved in survivor folder!
    assert (base_album / "z.jpg").read_bytes() == img_x
    assert res2.errors == 0


def test_issue22_api_plan_and_execute_require_approval_and_caveat_acknowledgment(
    tmp_path: Path,
) -> None:
    """Issue #22: /api/dedup/execute enforces dry-run plan_hash + backup caveat acknowledgment."""
    photos_dir = tmp_path / "photos"
    (photos_dir / "ALL_PHOTOS").mkdir(parents=True)
    (photos_dir / "Family").mkdir(parents=True)
    raw = _make_jpeg(7)
    (photos_dir / "ALL_PHOTOS" / "p.jpg").write_bytes(raw)
    (photos_dir / "Family" / "p.jpg").write_bytes(raw)

    settings = Settings(
        data_dir=tmp_path / "config",
        work_dir=tmp_path / "work",
        inbox_dir=tmp_path / "inbox",
        photos_dir=photos_dir,
        proxy_secret="",
        api_token="test-dedup-token",
    )
    settings.ensure_directories()
    app = create_app(base_settings=settings, start_worker=False)
    ExistingLibraryScanner(settings, app.state.ctx.db).scan()
    hdrs = {
        "X-API-Token": app.state.ctx.effective_api_token,
        "X-Requested-With": "XMLHttpRequest",
    }

    with TestClient(app, headers=hdrs) as client:
        r_plan = client.get("/api/dedup/plan")
        assert r_plan.status_code == 200
        plan: dict[str, Any] = r_plan.json()["plan"]
        assert plan["total_hardlinks_planned"] == 1
        assert plan["caveats"]

        # Reject without backup caveat acknowledgment
        r_no_ack = client.post(
            "/api/dedup/execute",
            json={"plan_hash": plan["plan_hash"], "confirm_backup_acknowledged": False, "sync": True},
        )
        assert r_no_ack.status_code == 400

        # Reject stale/wrong plan_hash
        r_bad_hash = client.post(
            "/api/dedup/execute",
            json={"plan_hash": "deadbeef00000000", "confirm_backup_acknowledged": True, "sync": True},
        )
        assert r_bad_hash.status_code == 409

        # Approved execution succeeds
        r_ok = client.post(
            "/api/dedup/execute",
            json={"plan_hash": plan["plan_hash"], "confirm_backup_acknowledged": True, "sync": True},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["result"]["hardlinks_created"] == 1

        r_audit = client.get("/api/dedup/audit")
        assert r_audit.status_code == 200
        assert any(e["action"] == "hardlink" for e in r_audit.json()["entries"])


def test_issue24_cyrillic_ppocrv5_pin_smoke_test_and_per_engine_isolation(
    tmp_path: Path, monkeypatch
) -> None:
    """Issue #24: Cyrillic engine pins OCRVersion.PPOCRV5, smoke test isolates broken engines,
    and one failing engine during extract_lines never discards another engine's recognized text."""
    import sys
    import types

    from gphotos_synology.takeout import ocr as ocr_mod

    seen_params: list[dict[str, Any]] = []

    class _FakeOutput:
        def __init__(self, txts: list[str], scores: list[float]) -> None:
            self.txts = txts
            self.scores = scores

    class _FakeLangRec:
        CH = "ch"
        EN = "en"
        ESLAV = "eslav"

    class _FakeOCRVersion:
        PPOCRV5 = "PP-OCRv5"
        PPOCRV6 = "PP-OCRv6"

    class _FakeRapidOCR:
        def __init__(self, params: dict[str, Any] | None = None) -> None:
            self.params = dict(params or {})
            seen_params.append(self.params)

        def __call__(self, img_arr: Any) -> Any:
            lang = self.params.get("Rec.lang_type")
            ver = self.params.get("Rec.ocr_version")
            if lang == "eslav" and ver != "PP-OCRv5":
                raise ValueError("Unsupported rec.lang_type='eslav' for PP-OCRv6 small model")
            return _FakeOutput(["HELLO WORLD 123"], [0.95])

    fake_mod = types.ModuleType("rapidocr")
    fake_mod.LangRec = _FakeLangRec  # type: ignore[attr-defined]
    fake_mod.OCRVersion = _FakeOCRVersion  # type: ignore[attr-defined]
    fake_mod.RapidOCR = _FakeRapidOCR  # type: ignore[attr-defined]
    fake_np = types.ModuleType("numpy")
    fake_np.asarray = lambda x: x  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "numpy", fake_np)
    monkeypatch.setitem(sys.modules, "rapidocr", fake_mod)
    monkeypatch.setattr(ocr_mod, "ocr_engine_info", lambda: {"available": True, "engine": "rapidocr", "reason": ""})

    sample_img = tmp_path / "known_text.jpg"
    sample_img.write_bytes(_make_jpeg(8))

    # 1. With en, cyrillic, zh: Cyrillic MUST pin Rec.ocr_version=PP-OCRv5 and return non-empty text
    engine = ocr_mod.RapidOcrEngine(languages={"en", "cyrillic", "zh"}, smoke_test_on_load=True)
    lines = engine.extract_lines(sample_img)
    assert lines
    assert lines[0].text == "HELLO WORLD 123"
    cyr_calls = [p for p in seen_params if p.get("Rec.lang_type") == "eslav"]
    assert len(cyr_calls) == 1
    assert cyr_calls[0].get("Rec.ocr_version") == "PP-OCRv5"
    assert engine.engine_health()["errors"] == {}

    # 2. If one engine raises at runtime, the other engine's text is still returned without raising
    def _broken_engine(_arr: Any) -> Any:
        raise RuntimeError("Simulated runtime failure in one engine")

    def _healthy_engine(_arr: Any) -> Any:
        return _FakeOutput(["SURVIVED TEXT"], [0.92])

    engine._engines = [("cyrillic", _broken_engine), ("zh", _healthy_engine)]
    lines2 = engine.extract_lines(sample_img)
    assert len(lines2) == 1
    assert lines2[0].text == "SURVIVED TEXT"
    assert "cyrillic" in engine.engine_health()["errors"]
