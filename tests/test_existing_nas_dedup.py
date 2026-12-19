"""Tests for existing Synology NAS library indexing and 3-tier deduplication."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from gphotos_synology.config import ConfigManager, Settings
from gphotos_synology.database import StateDB
from gphotos_synology.synology.scanner import ExistingLibraryScanner
from gphotos_synology.worker.pipeline import MigrationPipeline


def _make_sample_image(seed: int = 1, size: tuple[int, int] = (160, 120)) -> Image.Image:
    """Create a rich, non-uniform RGB test image so dHash has distinctive gradients."""
    img = Image.new("RGB", size, color=(20 + seed * 30, 40, 80))
    draw = ImageDraw.Draw(img)
    if seed == 1:
        draw.rectangle([10, 10, 80, 100], fill=(240, 180, 50))
        draw.ellipse([70, 30, 150, 110], fill=(30, 200, 140))
        draw.line([0, 0, 160, 120], fill=(255, 255, 255), width=6)
    else:
        draw.polygon([(80, 5), (155, 115), (5, 115)], fill=(230, 50, 90))
        draw.rectangle([90, 10, 150, 60], fill=(40, 120, 255))
    return img


def _image_bytes(img: Image.Image, fmt: str = "PNG", **save_kwargs) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format=fmt, **save_kwargs)
    return buf.getvalue()


def test_existing_nas_scanner_skips_synology_system_dirs_and_is_incremental(tmp_path: Path) -> None:
    settings = Settings(
        data_dir=tmp_path / "config",
        work_dir=tmp_path / "work",
        inbox_dir=tmp_path / "inbox",
        photos_dir=tmp_path / "photos",
        dedup_mode="exact_and_pixels",
    )
    settings.ensure_directories()
    db = StateDB(settings.db_path)

    # Real existing NAS photo
    real_photo = settings.photos_dir / "2023" / "05" / "existing.png"
    real_photo.parent.mkdir(parents=True)
    real_photo.write_bytes(_image_bytes(_make_sample_image(1), "PNG"))

    # Synology DSM thumbnail & recycle bin files that MUST be ignored
    thumb = settings.photos_dir / "2023" / "05" / "@eaDir" / "existing.png" / "SYNOPHOTO_THUMB_M.jpg"
    thumb.parent.mkdir(parents=True)
    thumb.write_bytes(_image_bytes(_make_sample_image(2), "JPEG"))

    recycled = settings.photos_dir / "#recycle" / "deleted_photo.jpg"
    recycled.parent.mkdir(parents=True)
    recycled.write_bytes(_image_bytes(_make_sample_image(2), "JPEG"))

    scanner = ExistingLibraryScanner(settings, db)
    first = scanner.scan()
    assert first.scanned == 1
    assert first.newly_indexed == 1
    assert first.unchanged_skipped == 0
    assert db.get_stats()["existing_nas_indexed"] == 1

    # Second scan skips unchanged file immediately
    second = scanner.scan()
    assert second.scanned == 1
    assert second.newly_indexed == 0
    assert second.unchanged_skipped == 1

    # Deleting the file from NAS prunes its stale index row
    real_photo.unlink()
    third = scanner.scan()
    assert third.pruned_missing == 1
    assert db.get_stats()["existing_nas_indexed"] == 0


def test_dedup_against_existing_nas_exact_and_exif_header_changed(tmp_path: Path) -> None:
    """Verify exact SHA-256 AND pixel-content SHA-256 skip duplicates already on the NAS."""
    settings = Settings(
        data_dir=tmp_path / "config",
        work_dir=tmp_path / "work",
        inbox_dir=tmp_path / "inbox",
        photos_dir=tmp_path / "photos",
        inbox_stability_seconds=0,
        min_free_disk_gb=0.1,
        write_exif_metadata=False,
        auto_index_existing_photos=True,
        dedup_mode="exact_and_pixels",
    )
    cfg = ConfigManager(settings)
    db = StateDB(cfg.settings.db_path)

    img1 = _make_sample_image(1)
    img2 = _make_sample_image(2)

    # Place an existing PNG on NAS with EXIF/comment metadata (different file bytes from bare PNG!)
    nas_photo = cfg.settings.photos_dir / "2024" / "01" / "NAS_ORIGINAL.png"
    nas_photo.parent.mkdir(parents=True)
    from PIL.PngImagePlugin import PngInfo

    pnginfo = PngInfo()
    pnginfo.add_text("Comment", "Already backed up to Synology NAS with extra header")
    nas_bytes = _image_bytes(img1, "PNG", pnginfo=pnginfo)
    nas_photo.write_bytes(nas_bytes)

    # Takeout archive contains:
    #  1) Same image WITHOUT the PNG text chunk (different SHA-256, identical RGB pixels!) inside an album
    #  2) A genuinely new second photo
    takeout_bare_bytes = _image_bytes(img1, "PNG")
    assert takeout_bare_bytes != nas_bytes  # Confirm raw SHA-256 differs!

    zip_path = cfg.settings.inbox_dir / "takeout-20261121T010000Z-001.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("Takeout/Google Photos/Favorites/metadata.json", json.dumps({"title": "Favorites"}))
        zf.writestr("Takeout/Google Photos/Favorites/IMG_DUP.png", takeout_bare_bytes)
        zf.writestr(
            "Takeout/Google Photos/Favorites/IMG_DUP.png.json",
            json.dumps({"title": "IMG_DUP.png", "photoTakenTime": {"timestamp": "1705000000"}}),
        )
        zf.writestr("Takeout/Google Photos/Photos from 2024/IMG_NEW.png", _image_bytes(img2, "PNG"))
        zf.writestr(
            "Takeout/Google Photos/Photos from 2024/IMG_NEW.png.json",
            json.dumps({"title": "IMG_NEW.png", "photoTakenTime": {"timestamp": "1706000000"}}),
        )

    pipeline = MigrationPipeline(config_manager=cfg, db=db)
    summary = pipeline.run_cycle()

    assert summary["existing_newly_indexed"] == 1
    assert summary["inbox_processed"] == 1
    assert summary["errors"] == 0

    stats = db.get_stats()
    assert stats["existing_nas_indexed"] == 1
    assert stats["total_media"] == 1  # Only IMG_NEW.png was imported!
    assert stats["total_duplicates_skipped"] == 1  # IMG_DUP.png was caught via pixel_sha256!

    # Existing NAS photo still received the 'Favorites' album membership!
    albums = db.list_albums_summary()
    assert len(albums) == 1
    assert albums[0]["name"] == "Favorites"
    assert albums[0]["total_items"] == 1


def test_perceptual_dedup_catches_storage_saver_recompression_without_false_positives(
    tmp_path: Path,
) -> None:
    """In perceptual mode, JPEG re-compression of the same photo is caught; distinct photos are kept."""
    settings = Settings(
        data_dir=tmp_path / "config",
        work_dir=tmp_path / "work",
        inbox_dir=tmp_path / "inbox",
        photos_dir=tmp_path / "photos",
        inbox_stability_seconds=0,
        min_free_disk_gb=0.1,
        write_exif_metadata=False,
        auto_index_existing_photos=True,
        dedup_mode="perceptual",
        perceptual_max_distance=4,
    )
    cfg = ConfigManager(settings)
    db = StateDB(cfg.settings.db_path)

    img1 = _make_sample_image(1)
    img2 = _make_sample_image(2)

    # High-quality original already on NAS with EXIF DateTimeOriginal
    exif = Image.Exif()
    exif[36867] = "2024:07:03 10:13:20"  # Matches unix timestamp 1720001600 UTC
    nas_photo = cfg.settings.photos_dir / "2024" / "07" / "VACATION_01.jpg"
    nas_photo.parent.mkdir(parents=True)
    nas_photo.write_bytes(_image_bytes(img1, "JPEG", quality=95, exif=exif.tobytes()))

    # Takeout contains a Storage-Saver re-compressed JPEG (quality=55, different SHA-256 & pixels!)
    # plus a completely distinct second JPEG
    recompressed = _image_bytes(img1, "JPEG", quality=55)
    distinct = _image_bytes(img2, "JPEG", quality=90)

    zip_path = cfg.settings.inbox_dir / "takeout-20261121T020000Z-001.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("Takeout/Google Photos/Photos from 2024/VACATION_01.jpg", recompressed)
        zf.writestr(
            "Takeout/Google Photos/Photos from 2024/VACATION_01.jpg.json",
            json.dumps({"title": "VACATION_01.jpg", "photoTakenTime": {"timestamp": "1720001600"}}),
        )
        zf.writestr("Takeout/Google Photos/Photos from 2024/VACATION_02.jpg", distinct)
        zf.writestr(
            "Takeout/Google Photos/Photos from 2024/VACATION_02.jpg.json",
            json.dumps({"title": "VACATION_02.jpg", "photoTakenTime": {"timestamp": "1720001605"}}),
        )

    pipeline = MigrationPipeline(config_manager=cfg, db=db)
    pipeline.run_cycle()

    stats = db.get_stats()
    assert stats["existing_nas_indexed"] == 1
    assert stats["total_duplicates_skipped"] == 1  # Re-compressed VACATION_01 skipped!
    assert stats["total_media"] == 1  # Distinct VACATION_02 imported!
    assert (cfg.settings.photos_dir / "2024/07/VACATION_02.jpg").exists()


def test_parallel_scanner_main_thread_writer_monotonic_progress_and_pre_dispatch_skip(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify parallel ExistingLibraryScanner:
    - Computes fingerprints in worker threads while committing to SQLite strictly on the main thread
    - Emits strictly monotonic progress callbacks ending at (total, total)
    - Applies skip checks BEFORE dispatch so unchanged files never touch the executor
    - Resumes cleanly without losing already-indexed rows."""
    import threading

    from gphotos_synology.synology import scanner as scanner_mod

    settings = Settings(
        data_dir=tmp_path / "config",
        work_dir=tmp_path / "work",
        inbox_dir=tmp_path / "inbox",
        photos_dir=tmp_path / "photos",
        dedup_mode="perceptual",
        index_workers=2,
    )
    settings.ensure_directories()
    db = StateDB(settings.db_path)

    # Create 35 distinct images (unique SHA-256 per file)
    photos_dir = settings.photos_dir / "2025" / "03"
    photos_dir.mkdir(parents=True)
    for i in range(35):
        img = _make_sample_image(1 if i % 2 == 0 else 2)
        draw = ImageDraw.Draw(img)
        draw.rectangle([2 + i, 2, 10 + i, 12], fill=(i * 7 % 255, 100, 200))
        (photos_dir / f"IMG_{i:03d}.jpg").write_bytes(_image_bytes(img, "JPEG", quality=85))

    main_tid = threading.get_ident()
    writer_tids: set[int] = set()
    orig_upsert = db.upsert_existing_nas_media

    def _tracking_upsert(**kwargs):
        writer_tids.add(threading.get_ident())
        return orig_upsert(**kwargs)

    monkeypatch.setattr(db, "upsert_existing_nas_media", _tracking_upsert)

    progress_events: list[tuple[int, int]] = []
    scanner = ExistingLibraryScanner(settings, db)
    res = scanner.scan(on_progress=lambda d, t: progress_events.append((d, t)))

    assert res.scanned == 35
    assert res.newly_indexed == 35
    assert res.unchanged_skipped == 0
    assert res.errors == 0
    assert writer_tids == {main_tid}  # Single-writer SQLite strictly on main thread
    assert progress_events[-1] == (35, 35)
    assert [d for d, _ in progress_events] == sorted(d for d, _ in progress_events)

    # Second scan must skip ALL 35 files BEFORE dispatch (never call compute_media_fingerprint)
    def _must_not_run(*args, **kwargs):
        raise AssertionError("Unchanged file was dispatched to worker!")

    monkeypatch.setattr(scanner_mod, "compute_media_fingerprint", _must_not_run)
    res2 = scanner.scan()
    assert res2.scanned == 35
    assert res2.newly_indexed == 0
    assert res2.unchanged_skipped == 35
    assert res2.errors == 0


def test_scanner_politeness_cap_and_cpu_throttle(tmp_path: Path) -> None:
    """Verify index_workers defaults to 2 (cap 4), CPU throttle defaults to 90%/100%,
    ignores disk iowait, reports triggering CPU% reason, and respects hysteresis."""
    import pytest
    from pydantic import ValidationError

    default_settings = Settings(
        data_dir=tmp_path / "config",
        work_dir=tmp_path / "work",
        inbox_dir=tmp_path / "inbox",
        photos_dir=tmp_path / "photos",
    )
    assert default_settings.index_workers == 2
    assert default_settings.index_throttle_cpu_pct == 90
    assert default_settings.index_yield_cpu_pct == 100

    with pytest.raises(ValidationError):
        Settings(
            data_dir=tmp_path / "config",
            work_dir=tmp_path / "work",
            inbox_dir=tmp_path / "inbox",
            photos_dir=tmp_path / "photos",
            index_workers=8,
        )

    default_settings.ensure_directories()
    db = StateDB(default_settings.db_path)
    scanner = ExistingLibraryScanner(default_settings, db)

    # Normal CPU (31%, even if disk IO wait is high!) -> full 2 workers, no throttle
    assert scanner._compute_active_limit(2, 2, cpu_pct=31.0) == (2, 0.0, "")

    # Still below 90% threshold (85%) -> full 2 workers
    assert scanner._compute_active_limit(2, 2, cpu_pct=85.0) == (2, 0.0, "")

    # High CPU (>= 90%) -> shed down to 1 worker with reason
    assert scanner._compute_active_limit(2, 2, cpu_pct=92.0) == (1, 0.0, "CPU 92%")

    # Saturated CPU (>= 100%) -> shed to 1 worker + brief yield sleep
    assert scanner._compute_active_limit(2, 1, cpu_pct=100.0) == (1, 0.05, "CPU 100%")

    # Hysteresis: still above recover threshold (90 * 0.85 = 76.5%) -> stay at 1
    assert scanner._compute_active_limit(2, 1, cpu_pct=80.0) == (1, 0.0, "CPU 80%")

    # Below recover threshold -> restore to 2 workers
    assert scanner._compute_active_limit(2, 1, cpu_pct=65.0) == (2, 0.0, "")


def test_pipeline_progress_rolling_rate_eta_cpu_and_worker_telemetry(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify rolling 120s scan rate, ETA, CPU%, and worker/throttle telemetry in MigrationPipeline."""
    from gphotos_synology.worker import pipeline as pipeline_mod

    settings = Settings(
        data_dir=tmp_path / "config",
        work_dir=tmp_path / "work",
        inbox_dir=tmp_path / "inbox",
        photos_dir=tmp_path / "photos",
    )
    cfg = ConfigManager(settings)
    db = StateDB(cfg.settings.db_path)

    clock = [1000.0]
    proc_cpu = [10.0]
    monkeypatch.setattr(pipeline_mod.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(pipeline_mod, "_process_cpu_seconds", lambda: proc_cpu[0])

    pipe = MigrationPipeline(config_manager=cfg, db=db)
    pipe._cpu_count = 4  # Simulate 4-core NAS

    # Start indexing phase: 0/1000
    pipe._set_progress(
        state="indexing_nas",
        processed_files=0,
        total_files=1000,
        active_index_workers=2,
        configured_index_workers=2,
        index_throttled=False,
    )
    # Fast initial skip burst: 500 items in 10s
    clock[0] = 1010.0
    proc_cpu[0] = 12.0
    pipe._set_progress(processed_files=500, total_files=1000)

    # Now slow fresh fingerprinting over the next 150s: 2 items/sec (120 items/min)
    # Older fast-skip sample at t=1000 must drop out of the 120s rolling window!
    for step in range(1, 6):
        clock[0] = 1010.0 + step * 30.0
        proc_cpu[0] += 18.0  # 0.6 cores over 30s -> 15.0% of 4 cores
        pipe._set_progress(
            processed_files=500 + step * 60,
            total_files=1000,
            active_index_workers=1,
            configured_index_workers=2,
            index_throttled=True,
        )

    prog = pipe.get_progress()
    assert prog["items_per_min"] == 120.0
    # Remaining = 1000 - 800 = 200 items at 2 items/sec -> ETA = 100s
    assert prog["eta_seconds"] == 100
    assert prog["worker_cpu_cores"] == 0.6
    assert prog["worker_cpu_pct"] == 15.0
    assert prog["active_index_workers"] == 1
    assert prog["configured_index_workers"] == 2
    assert prog["index_throttled"] is True


def test_missing_photos_dir_is_normal_state_not_permission_error(tmp_path: Path) -> None:
    """Missing Shared Space (/volume1/photo) must skip silently with no permission banner,
    while an existing unwritable directory still returns is_photos_dir_writable() == False."""
    import os

    missing_photos = tmp_path / "nonexistent_shared_photo"
    settings = Settings(
        data_dir=tmp_path / "config",
        work_dir=tmp_path / "work",
        inbox_dir=tmp_path / "inbox",
        photos_dir=missing_photos,
    )
    settings.ensure_directories()
    assert not missing_photos.exists()
    assert settings.is_photos_dir_writable() is True

    db = StateDB(settings.db_path)
    res = ExistingLibraryScanner(settings, db).scan()
    assert res.scanned == 0
    assert res.errors == 0
    assert not missing_photos.exists()  # Must not try to create /volume1/photo

    # When the folder EXISTS but is read-only (and we're non-root), permission check detects it
    if os.geteuid() != 0:
        missing_photos.mkdir()
        os.chmod(missing_photos, 0o555)
        try:
            assert settings.is_photos_dir_writable() is False
        finally:
            os.chmod(missing_photos, 0o755)


def test_issue16_duplicate_nas_paths_skipped_on_second_pass_and_rehashed_on_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #16: duplicate copies on NAS are recorded in media_paths so pass 2 hashes 0 unchanged files."""
    import gphotos_synology.synology.scanner as scanner_mod

    photos_dir = tmp_path / "photos"
    (photos_dir / "orig").mkdir(parents=True)
    (photos_dir / "dup1").mkdir(parents=True)
    (photos_dir / "dup2").mkdir(parents=True)
    (photos_dir / "dup3").mkdir(parents=True)

    img1_bytes = _image_bytes(_make_sample_image(seed=1), fmt="JPEG")
    img2_bytes = _image_bytes(_make_sample_image(seed=2), fmt="JPEG")
    orig1 = photos_dir / "orig" / "img1.jpg"
    orig2 = photos_dir / "orig" / "img2.jpg"
    dup1 = photos_dir / "dup1" / "copy1.jpg"
    dup2 = photos_dir / "dup2" / "copy2.jpg"
    dup3 = photos_dir / "dup3" / "copy3.jpg"

    orig1.write_bytes(img1_bytes)
    orig2.write_bytes(img2_bytes)
    dup1.write_bytes(img1_bytes)
    dup2.write_bytes(img1_bytes)
    dup3.write_bytes(img1_bytes)

    settings = Settings(
        data_dir=tmp_path / "config",
        work_dir=tmp_path / "work",
        inbox_dir=tmp_path / "inbox",
        photos_dir=photos_dir,
        index_workers=2,
    )
    settings.ensure_directories()
    db = StateDB(settings.db_path)

    hash_calls: list[str] = []
    real_worker = scanner_mod._compute_fingerprint_worker

    def _counting_worker(path: Path, compute_visual: bool):
        hash_calls.append(path.name)
        return real_worker(path, compute_visual)

    monkeypatch.setattr(scanner_mod, "_compute_fingerprint_worker", _counting_worker)

    # Pass 1: indexes all 5 files (2 unique media_items + 5 media_paths)
    res1 = ExistingLibraryScanner(settings, db).scan()
    assert res1.scanned == 5
    assert res1.newly_indexed == 5
    assert res1.unchanged_skipped == 0
    assert len(hash_calls) == 5
    assert db.get_stats()["existing_nas_indexed"] == 2

    # Pass 2: converged library -> MUST hash 0 unchanged files (including all 3 duplicate copies!)
    hash_calls.clear()
    detail_events: list[tuple[int, int, int, int]] = []
    res2 = ExistingLibraryScanner(settings, db).scan(
        on_detail=lambda done, total, hashed, skipped: detail_events.append(
            (done, total, hashed, skipped)
        )
    )
    assert res2.scanned == 5
    assert res2.newly_indexed == 0
    assert res2.unchanged_skipped == 5
    assert hash_calls == []
    assert detail_events[-1] == (5, 5, 0, 5)

    # Pass 3: modify one duplicate copy (size/mtime/content changes) -> rehashed exactly once
    hash_calls.clear()
    dup2.write_bytes(_image_bytes(_make_sample_image(seed=3, size=(200, 150)), fmt="JPEG"))
    res3 = ExistingLibraryScanner(settings, db).scan()
    assert res3.scanned == 5
    assert res3.newly_indexed == 1
    assert res3.unchanged_skipped == 4
    assert hash_calls == ["copy2.jpg"]
    assert db.get_stats()["existing_nas_indexed"] == 3

    # Pass 4: back to 0 hashes
    hash_calls.clear()
    res4 = ExistingLibraryScanner(settings, db).scan()
    assert res4.newly_indexed == 0
    assert res4.unchanged_skipped == 5
    assert hash_calls == []

    # Pass 5: delete canonical orig1 while dup1/dup3 still exist -> media row promoted, 0 pruned, 0 hashes
    hash_calls.clear()
    orig1.unlink()
    res5 = ExistingLibraryScanner(settings, db).scan()
    assert res5.scanned == 4
    assert res5.newly_indexed == 0
    assert res5.unchanged_skipped == 4
    assert res5.pruned_missing == 0
    assert hash_calls == []
    assert db.get_stats()["existing_nas_indexed"] == 3


def test_issue18_iowait_throttling_and_ioprio_safe(tmp_path: Path) -> None:
    """Issue #18: heavy USB disk iowait throttles workers and adds yield sleep even when CPU is low."""
    from gphotos_synology.synology.scanner import _lower_worker_io_priority

    settings = Settings(
        data_dir=tmp_path / "config",
        work_dir=tmp_path / "work",
        inbox_dir=tmp_path / "inbox",
        photos_dir=tmp_path / "photos",
    )
    settings.ensure_directories()
    db = StateDB(settings.db_path)
    scanner = ExistingLibraryScanner(settings, db)

    # Low CPU + low iowait -> full concurrency, no sleep
    assert scanner._compute_active_limit(2, 2, cpu_pct=10.0, iowait_pct=20.0) == (2, 0.0, "")
    # Low CPU (5%) + moderate-high USB iowait (65%) -> shed to 1 worker + 50ms yield
    assert scanner._compute_active_limit(2, 2, cpu_pct=5.0, iowait_pct=65.0) == (
        1,
        0.05,
        "Disk IO 65%",
    )
    # Low CPU (5%) + saturated USB iowait (93%) -> shed to 1 worker + 150ms yield (even with max_workers=1)
    assert scanner._compute_active_limit(1, 1, cpu_pct=5.0, iowait_pct=93.0) == (
        1,
        0.15,
        "Disk IO 93%",
    )
    # Best-effort ioprio_set never raises
    assert isinstance(_lower_worker_io_priority(), bool)



