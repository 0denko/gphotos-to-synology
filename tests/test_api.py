"""FastAPI dashboard and control endpoint tests."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from gphotos_synology.config import Settings
from gphotos_synology.main import create_app


def _make_client(tmp_path: Path) -> TestClient:
    settings = Settings(
        data_dir=tmp_path / "config",
        work_dir=tmp_path / "work",
        inbox_dir=tmp_path / "inbox",
        photos_dir=tmp_path / "photos",
        min_free_disk_gb=0.1,
        api_token="test-api-token",
    )
    app = create_app(base_settings=settings, start_worker=False)
    return TestClient(
        app,
        headers={
            "Authorization": "Bearer test-api-token",
            "X-Requested-With": "XMLHttpRequest",
        },
    )


def test_dashboard_health_status_and_settings_roundtrip(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        # Dashboard HTML served at root
        resp = client.get("/")
        assert resp.status_code == 200
        assert "Google Photos" in resp.text

        # Health & status
        health = client.get("/api/health").json()
        assert health["status"] == "ok"

        status = client.get("/api/status").json()
        assert status["stats"]["total_media"] == 0
        assert status["worker_paused"] is False

        # Pause & resume controls
        assert client.post("/api/actions/pause").json()["worker_paused"] is True
        assert client.get("/api/status").json()["worker_paused"] is True
        assert client.post("/api/actions/resume").json()["worker_paused"] is False

        # Settings update persists & masks secrets
        put_resp = client.put(
            "/api/settings",
            json={
                "updates": {
                    "poll_interval_minutes": 30,
                    "synology_api_enabled": True,
                    "synology_password": "super-secret-password",
                }
            },
        )
        assert put_resp.status_code == 200
        saved = put_resp.json()["settings"]
        assert saved["poll_interval_minutes"] == 30
        assert saved["synology_api_enabled"] is True
        assert saved["synology_password"] == "********"

        # Sending masked sentinel preserves real secret
        put_resp2 = client.put(
            "/api/settings",
            json={"updates": {"synology_password": "********", "folder_template": "year_ym"}},
        )
        assert put_resp2.status_code == 200
        assert client.app.state.ctx.config_manager.settings.synology_password == "super-secret-password"
        assert client.app.state.ctx.config_manager.settings.folder_template == "year_ym"


def test_status_reports_photos_dir_for_permission_banner(tmp_path: Path) -> None:
    import os

    photos_dir = tmp_path / "photos"
    with _make_client(tmp_path) as client:
        status = client.get("/api/status").json()
        assert status["photos_dir"] == str(photos_dir)
        assert status["photos_dir_writable"] is True

        # Dashboard HTML & JS wire the dynamic path and hint into #perm-banner
        html = client.get("/").text
        assert 'id="perm-banner-path"' in html
        assert 'id="perm-banner-hint"' in html
        js = client.get("/static/app.js").text
        assert "perm-banner-path" in js
        assert "perm-banner-hint" in js

        if os.geteuid() != 0:
            photos_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(photos_dir, 0o555)
            try:
                unwritable = client.get("/api/status").json()
                assert unwritable["photos_dir_writable"] is False
                assert unwritable["photos_dir"] == str(photos_dir)
            finally:
                os.chmod(photos_dir, 0o755)


def test_issue18_request_timing_header_and_frontend_retry_resilience(tmp_path: Path) -> None:
    """Issue #18: API responses emit X-Response-Time-Ms and app.js includes GET retry + staggered boot."""
    with _make_client(tmp_path) as client:
        resp = client.get("/api/settings")
        assert resp.status_code == 200
        assert "x-response-time-ms" in resp.headers
        assert float(resp.headers["x-response-time-ms"]) >= 0.0

        js = client.get("/static/app.js").text
        assert "isTransientFetchError" in js
        assert "refreshPrimaryStatus" in js
        assert "refreshSecondaryTabs" in js
        assert "NAS disk is busy" in js


def test_ui_usability_enhancements_controls_and_hooks(tmp_path: Path) -> None:
    """Verify usability controls (sticky save bar, OCR overview bar, filters, audit log, theme toggle)."""
    with _make_client(tmp_path) as client:
        html = client.get("/").text
        for token in (
            'id="btn-theme-toggle"',
            'id="ocr-overview-bar"',
            'id="btn-overview-toggle-ocr"',
            'id="btn-overview-retry-ocr"',
            'id="log-filter-bar"',
            'id="log-search-input"',
            'id="btn-copy-logs"',
            'id="albums-search-input"',
            'id="albums-filter-select"',
            'id="dedup-kpi-reclaim"',
            'id="dedup-audit-details"',
            'id="btn-copy-redirect-uri"',
            'id="ocr-lang-pills"',
            'id="settings-dirty-bar"',
            'class="settings-nav"',
            'role="tab"',
        ):
            assert token in html, f"Missing {token} in index.html"

        css = client.get("/static/styles.css").text
        for token in (".settings-layout", ".sticky-save-bar", ".ocr-overview-bar", ".filter-chip", ".lang-pill"):
            assert token in css, f"Missing {token} in styles.css"

        js = client.get("/static/app.js").text
        for token in ("withButtonLoading", "setSettingsDirty", "syncOcrLangCheckboxesFromInput", "loadDedupAudit", "activateTab"):
            assert token in js, f"Missing {token} in app.js"


