"""Unit and integration tests for offline multilingual OCR, category auto-tagging, and Synology Photos API."""
# ruff: noqa: RUF001

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import piexif
from fastapi.testclient import TestClient
from PIL import Image

from gphotos_synology.config import Settings
from gphotos_synology.database import StateDB
from gphotos_synology.main import create_app
from gphotos_synology.synology.photos_api import SynologyPhotosClient
from gphotos_synology.takeout.ocr import (
    OcrLine,
    classify_ocr_tags,
    clean_ocr_lines,
    merge_ocr_description,
    read_existing_description,
    write_ocr_metadata_to_file,
)
from gphotos_synology.worker.ocr_worker import OcrWorker


class FakeOcrBackend:
    """Deterministic OCR test double mapping filename -> list[OcrLine]."""

    engine_name = "fake-ocr"

    def __init__(self, responses: dict[str, list[OcrLine]]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def extract_lines(self, image_path: Path) -> list[OcrLine]:
        self.calls.append(image_path.name)
        return list(self.responses.get(image_path.name, []))


class FakeSynologyPhotosApi:
    """In-memory Synology Photos API double for OcrWorker tests."""

    descriptions: dict[int, str]
    tags_by_name: dict[str, int]
    item_tags: dict[int, list[int]]
    item_ids: dict[str, int]

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.logged_in = False

    def login(self) -> None:
        self.logged_in = True

    def close(self) -> None:
        self.logged_in = False

    def resolve_item_id(self, dest_rel_path: str) -> int | None:
        return self.item_ids.get(dest_rel_path)

    def get_item_description(self, item_id: int) -> str:
        return self.descriptions.get(item_id, "")

    def update_item_description(self, item_id: int, description: str) -> None:
        self.descriptions[item_id] = description

    def get_or_create_general_tag(self, tag_name: str) -> int:
        key = tag_name.strip().lower()
        if key not in self.tags_by_name:
            self.tags_by_name[key] = 500 + len(self.tags_by_name)
        return self.tags_by_name[key]

    def add_tags_to_item(self, item_id: int, tag_ids: list[int]) -> None:
        self.item_tags.setdefault(item_id, []).extend(tag_ids)


def test_clean_ocr_lines_and_merge_description_idempotent() -> None:
    lines = [
        OcrLine("  Coffee   Shop  ", 0.92),
        OcrLine("?", 0.99),  # 1-char punctuation noise dropped
        OcrLine("noisy gibberish", 0.40),  # below min_confidence
        OcrLine("coffee shop", 0.88),  # case-insensitive duplicate dropped
        OcrLine("Привіт світ / 你好世界", 0.95),
    ]
    text, mean_conf = clean_ocr_lines(lines, min_confidence=0.65, max_chars=200)
    assert text == "Coffee Shop\nПривіт світ / 你好世界"
    assert 0.93 <= mean_conf <= 0.94

    # Appends to human caption without losing it, and re-runs idempotently
    merged1 = merge_ocr_description("Family trip to Kyiv", text)
    assert merged1 == "Family trip to Kyiv\n\n[OCR]\nCoffee Shop\nПривіт світ / 你好世界"
    merged2 = merge_ocr_description(merged1, "Updated OCR text")
    assert merged2 == "Family trip to Kyiv\n\n[OCR]\nUpdated OCR text"
    assert merge_ocr_description("", text) == "[OCR]\nCoffee Shop\nПривіт світ / 你好世界"


def test_classify_ocr_tags_multilingual_receipt_screenshot_and_document() -> None:
    # English receipt
    en_receipt = "Trader Joe's\nMilk $4.99\nBread $3.50\nSubtotal $8.49\nTotal $9.12"
    assert classify_ocr_tags(
        text=en_receipt,
        lines=[OcrLine(ln, 0.92) for ln in en_receipt.splitlines()],
        mean_confidence=0.92,
        filename="IMG_1001.JPG",
    ) == ["has-text", "receipt"]

    # Ukrainian receipt
    uk_receipt = "Сільпо Чек #42\nХліб 35.00 грн\nМолоко 48.50 грн\nРазом 83.50 грн"
    assert classify_ocr_tags(
        text=uk_receipt,
        lines=[OcrLine(ln, 0.90) for ln in uk_receipt.splitlines()],
        mean_confidence=0.90,
        filename="IMG_1002.JPG",
    ) == ["has-text", "receipt"]

    # Chinese receipt
    zh_receipt = "超市发票\n苹果 ¥12.00\n牛奶 ¥18.50\n合计 ¥30.50\n实付 ¥30.50"
    assert classify_ocr_tags(
        text=zh_receipt,
        lines=[OcrLine(ln, 0.91) for ln in zh_receipt.splitlines()],
        mean_confidence=0.91,
        filename="IMG_1003.JPG",
    ) == ["has-text", "receipt"]

    # Screenshot by filename
    assert classify_ocr_tags(
        text="Wi-Fi Password: correct-horse-battery-staple",
        lines=[OcrLine("Wi-Fi Password: correct-horse-battery-staple", 0.95)],
        mean_confidence=0.95,
        filename="Screenshot_20261127_101500.png",
        width=1170,
        height=2532,
    ) == ["has-text", "screenshot"]

    # Dense document
    doc_text = "\n".join(f"Paragraph line {i} with detailed contract terms and clauses." for i in range(9))
    assert classify_ocr_tags(
        text=doc_text,
        lines=[OcrLine(ln, 0.88) for ln in doc_text.splitlines()],
        mean_confidence=0.88,
        filename="IMG_2000.JPG",
    ) == ["has-text", "document"]


def test_write_ocr_metadata_preserves_mtime_and_raises_on_readonly(tmp_path: Path) -> None:
    jpg = tmp_path / "note.jpg"
    Image.new("RGB", (64, 48), (240, 240, 240)).save(jpg, format="JPEG")
    # Seed an existing human caption and fixed mtime
    exif_dict = piexif.load(str(jpg))
    exif_dict["0th"][piexif.ImageIFD.ImageDescription] = b"Old caption"
    piexif.insert(piexif.dump(exif_dict), str(jpg))
    fixed_ns = 1_700_000_000_000_000_000
    os.utime(jpg, ns=(fixed_ns, fixed_ns))

    merged, method = write_ocr_metadata_to_file(
        jpg,
        ocr_text="Hello world",
        tags=["has-text"],
        exiftool_path="nonexistent_exiftool_binary_for_test",
    )
    assert method == "piexif"
    assert merged == "Old caption\n\n[OCR]\nHello world"
    assert jpg.stat().st_mtime_ns == fixed_ns
    assert read_existing_description(jpg, exiftool_path="nonexistent_exiftool_binary_for_test") == merged

    # Unicode (Ukrainian + Chinese) round-trips via UserComment
    uni_jpg = tmp_path / "unicode.jpg"
    Image.new("RGB", (64, 48), (200, 200, 200)).save(uni_jpg, format="JPEG")
    os.utime(uni_jpg, ns=(fixed_ns, fixed_ns))
    merged_u, _ = write_ocr_metadata_to_file(
        uni_jpg,
        ocr_text="Київ 2026 / 北京",
        tags=["has-text"],
        exiftool_path="nonexistent_exiftool_binary_for_test",
    )
    assert "Київ 2026 / 北京" in merged_u
    assert uni_jpg.stat().st_mtime_ns == fixed_ns
    assert "Київ 2026 / 北京" in read_existing_description(
        uni_jpg, exiftool_path="nonexistent_exiftool_binary_for_test"
    )

    # Read-only file raises PermissionError cleanly
    ro_jpg = tmp_path / "readonly.jpg"
    Image.new("RGB", (32, 32), (10, 20, 30)).save(ro_jpg, format="JPEG")
    ro_jpg.chmod(0o444)
    try:
        try:
            write_ocr_metadata_to_file(
                ro_jpg,
                ocr_text="Should fail",
                tags=[],
                exiftool_path="nonexistent_exiftool_binary_for_test",
            )
            raise AssertionError("Expected PermissionError for read-only file")
        except PermissionError:
            pass
    finally:
        ro_jpg.chmod(0o644)


def test_synology_photos_client_description_and_general_tags() -> None:
    calls: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        form = dict(httpx.QueryParams(request.content.decode("utf-8")))
        calls.append(form)
        api = form.get("api")
        method = form.get("method")
        if api == "SYNO.API.Auth" and method == "login":
            return httpx.Response(200, json={"success": True, "data": {"sid": "sid1", "synotoken": "tok1"}})
        if api == "SYNO.API.Auth" and method == "logout":
            return httpx.Response(200, json={"success": True, "data": {}})
        if api == "SYNO.Foto.Browse.Item" and method == "get":
            return httpx.Response(
                200,
                json={"success": True, "data": {"list": [{"id": 77, "additional": {"description": "Existing"}}]}},
            )
        if api == "SYNO.Foto.Browse.Item" and method == "edit":
            return httpx.Response(200, json={"success": True, "data": {}})
        if api == "SYNO.Foto.Browse.GeneralTag" and method == "list":
            return httpx.Response(
                200,
                json={"success": True, "data": {"list": [{"id": 10, "name": "has-text"}]}},
            )
        if api == "SYNO.Foto.Browse.GeneralTag" and method == "create":
            return httpx.Response(200, json={"success": True, "data": {"tag": {"id": 11, "name": form["name"]}}})
        if api == "SYNO.Foto.Browse.Item" and method == "add_tag":
            return httpx.Response(200, json={"success": True, "data": {}})
        return httpx.Response(400, json={"success": False, "error": {"code": 999}})

    settings = Settings(
        synology_api_enabled=True,
        synology_url="https://127.0.0.1:5001",
        synology_username="admin",
        synology_password="secret",
        synology_space="personal",
    )
    client = httpx.Client(base_url=settings.synology_url, transport=httpx.MockTransport(handler))
    with SynologyPhotosClient(settings, client=client) as syno:
        assert syno.get_item_description(77) == "Existing"
        syno.update_item_description(77, "Existing\n\n[OCR]\nReceipt text")
        t1 = syno.get_or_create_general_tag("has-text")
        t2 = syno.get_or_create_general_tag("receipt")
        assert t1 == 10
        assert t2 == 11
        syno.add_tags_to_item(77, [t1, t2])

    edit_call = next(c for c in calls if c.get("api") == "SYNO.Foto.Browse.Item" and c.get("method") == "edit")
    assert edit_call["id"] == "77"
    assert "[OCR]" in edit_call["description"]
    add_tag_call = next(c for c in calls if c.get("method") == "add_tag")
    assert json.loads(add_tag_call["id"]) == [77]
    assert json.loads(add_tag_call["tag"]) == [10, 11]


def test_ocr_worker_dual_write_readonly_fallback_and_resumable(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "config",
        work_dir=tmp_path / "work",
        inbox_dir=tmp_path / "inbox",
        photos_dir=tmp_path / "photos",
        exiftool_path="nonexistent_exiftool_binary_for_test",
        synology_api_enabled=True,
        synology_username="admin",
        synology_password="secret",
        ocr_enabled=True,
        ocr_auto_tag=True,
        ocr_write_exif=True,
        ocr_write_synology_api=True,
    )
    settings.ensure_directories()
    (settings.photos_dir / "2024" / "05").mkdir(parents=True, exist_ok=True)

    # 1. Writable receipt photo
    p_receipt = settings.photos_dir / "2024" / "05" / "receipt.jpg"
    Image.new("RGB", (80, 60), (255, 255, 255)).save(p_receipt, format="JPEG")
    # 2. Read-only photo (must fall back to Synology API-only without failing!)
    p_ro = settings.photos_dir / "2024" / "05" / "readonly_note.jpg"
    Image.new("RGB", (80, 60), (240, 240, 240)).save(p_ro, format="JPEG")
    p_ro.chmod(0o444)
    # 3. Landscape with no text
    p_empty = settings.photos_dir / "2024" / "05" / "sunset.jpg"
    Image.new("RGB", (80, 60), (10, 40, 90)).save(p_empty, format="JPEG")
    # 4. Video (skipped)
    p_vid = settings.photos_dir / "2024" / "05" / "clip.mp4"
    p_vid.write_bytes(b"fake-mp4")

    db = StateDB(settings.db_path)
    sample_dates = [
        "2024-05-04T00:00:00+00:00",
        "2024-05-03T00:00:00+00:00",
        "2024-05-02T00:00:00+00:00",
        "2024-05-01T00:00:00+00:00",
    ]
    for idx, (p, taken_iso) in enumerate(
        zip((p_receipt, p_ro, p_empty, p_vid), sample_dates, strict=True), start=1
    ):
        rel = p.relative_to(settings.photos_dir).as_posix()
        db.record_media_item(
            original_sha256=f"sha-{idx}",
            final_sha256=f"sha-{idx}",
            original_filename=p.name,
            dest_rel_path=rel,
            file_size=p.stat().st_size,
            file_mtime_ns=p.stat().st_mtime_ns,
            taken_at=taken_iso,
            latitude=None,
            longitude=None,
            exif_status="existing",
            source_archive_id=None,
        )

    FakeSynologyPhotosApi.descriptions = {202: "Old NAS caption"}
    FakeSynologyPhotosApi.tags_by_name = {}
    FakeSynologyPhotosApi.item_tags = {}
    FakeSynologyPhotosApi.item_ids = {
        "2024/05/receipt.jpg": 201,
        "2024/05/readonly_note.jpg": 202,
    }

    backend = FakeOcrBackend(
        {
            "receipt.jpg": [
                OcrLine("Store Receipt", 0.95),
                OcrLine("Coffee $5.00", 0.92),
                OcrLine("Total $12.50", 0.96),
            ],
            "readonly_note.jpg": [
                OcrLine("Запис Київ 2024 / 重要笔记", 0.94),
            ],
            "sunset.jpg": [],
        }
    )

    try:
        worker = OcrWorker(
            settings,
            db,
            backend=backend,
            synology_client_factory=FakeSynologyPhotosApi,  # type: ignore[arg-type]
        )
        # Resumable pass: process 2 newest items first, then remaining 2
        s1 = worker.run(max_items=2)
        assert s1.processed == 2
        assert s1.with_text == 2
        assert s1.api_only == 1
        assert s1.errors == 0

        s2 = worker.run()
        assert s2.processed == 2
        assert s2.empty == 1
        assert s2.skipped == 1
        assert s2.errors == 0

        # Verify writable photo updated both EXIF and Synology API
        assert "[OCR]\nStore Receipt" in read_existing_description(
            p_receipt, exiftool_path="nonexistent_exiftool_binary_for_test"
        )
        assert "[OCR]\nStore Receipt" in FakeSynologyPhotosApi.descriptions[201]
        assert len(FakeSynologyPhotosApi.item_tags[201]) == 2  # has-text + receipt

        # Verify read-only photo preserved existing NAS caption & appended OCR via API-only
        assert FakeSynologyPhotosApi.descriptions[202] == (
            "Old NAS caption\n\n[OCR]\nЗапис Київ 2024 / 重要笔记"
        )

        stats = db.get_ocr_stats()
        assert stats == {
            "total": 4,
            "pending": 0,
            "done": 1,
            "api_only": 1,
            "empty": 1,
            "skipped": 1,
            "error": 0,
            "with_text": 2,
        }
    finally:
        p_ro.chmod(0o644)


def test_ocr_worker_processes_newest_first_with_mtime_fallback_and_resumes(tmp_path: Path) -> None:
    from gphotos_synology.takeout.metadata import UNKNOWN_DATE

    settings = Settings(
        data_dir=tmp_path / "config",
        work_dir=tmp_path / "work",
        inbox_dir=tmp_path / "inbox",
        photos_dir=tmp_path / "photos",
        ocr_enabled=True,
        ocr_write_exif=False,
        ocr_write_synology_api=False,
    )
    settings.ensure_directories()
    (settings.photos_dir / "lib").mkdir(parents=True, exist_ok=True)

    # Insert in scrambled order to ensure ordering is strictly by date, not id:
    #   1. old_exif_recent_copy.jpg: EXIF 2020-05-01, copy mtime 2026-12-18 -> 3rd
    #   2. dateless_sentinel.jpg:    taken_at UNKNOWN_DATE (1970-01-02)     -> 4th
    #   3. mtime_only_2025.jpg:      taken_at None, mtime 2025-11-01        -> 2nd
    #   4. newest_2026.jpg:          EXIF 2026-12-10, old mtime 2023-01-01  -> 1st
    specs = [
        ("old_exif_recent_copy.jpg", "2020-05-01T10:00:00+00:00", 1_797_600_000_000_000_000),
        ("dateless_sentinel.jpg", UNKNOWN_DATE.isoformat(), 1_797_600_000_000_000_000),
        ("mtime_only_2025.jpg", None, 1_761_955_200_000_000_000),
        ("newest_2026.jpg", "2026-12-10T15:00:00+00:00", 1_672_531_200_000_000_000),
    ]
    db = StateDB(settings.db_path)
    for idx, (fname, taken_at, mtime_ns) in enumerate(specs, start=1):
        p = settings.photos_dir / "lib" / fname
        Image.new("RGB", (32, 32), (100, 100, 100)).save(p, format="JPEG")
        db.record_media_item(
            original_sha256=f"ord-sha-{idx}",
            final_sha256=f"ord-sha-{idx}",
            original_filename=fname,
            dest_rel_path=f"lib/{fname}",
            file_size=p.stat().st_size,
            file_mtime_ns=mtime_ns,
            taken_at=taken_at,
            latitude=None,
            longitude=None,
            exif_status="existing",
            source_archive_id=None,
        )

    backend = FakeOcrBackend({fname: [OcrLine(f"Text in {fname}", 0.95)] for fname, _, _ in specs})
    worker = OcrWorker(settings, db, backend=backend)

    # First batch processes the 2 newest photos
    s1 = worker.run(max_items=2)
    assert s1.processed == 2
    assert backend.calls == ["newest_2026.jpg", "mtime_only_2025.jpg"]

    # Resumed batch continues backwards in time to the 2 oldest photos
    s2 = worker.run()
    assert s2.processed == 2
    assert backend.calls == [
        "newest_2026.jpg",
        "mtime_only_2025.jpg",
        "old_exif_recent_copy.jpg",
        "dateless_sentinel.jpg",
    ]


def test_ocr_api_routes_status_settings_and_reset(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "config",
        work_dir=tmp_path / "work",
        inbox_dir=tmp_path / "inbox",
        photos_dir=tmp_path / "photos",
        allow_insecure_no_auth=True,
    )
    app = create_app(base_settings=settings, start_worker=False)
    with TestClient(app) as client:
        st = client.get("/api/status")
        assert st.status_code == 200
        body = st.json()
        assert "ocr_engine" in body
        assert "ocr_progress" in body
        assert "ocr" in body["stats"]

        csrf = {"X-Requested-With": "XMLHttpRequest"}
        upd = client.put(
            "/api/settings",
            headers=csrf,
            json={
                "updates": {
                    "ocr_enabled": True,
                    "ocr_languages": "en,cyrillic,zh",
                    "ocr_auto_tag": True,
                    "ocr_throttle_cpu_pct": 70,
                }
            },
        )
        assert upd.status_code == 200
        saved = upd.json()["settings"]
        assert saved["ocr_enabled"] is True
        assert saved["ocr_languages"] == "en,cyrillic,zh"
        assert saved["ocr_throttle_cpu_pct"] == 70

        reset = client.post("/api/actions/reset-ocr", headers=csrf, json={"scope": "errors"})
        assert reset.status_code == 200
        assert reset.json()["ok"] is True
        assert reset.json()["reset_count"] == 0
