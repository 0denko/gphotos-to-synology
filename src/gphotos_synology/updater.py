"""GitHub update checker (semver non-downgrading + .sha256) and Watchtower self-update trigger."""

from __future__ import annotations

import logging
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from gphotos_synology import __version__
from gphotos_synology.config import Settings

logger = logging.getLogger(__name__)

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-.](\d+))?")


def _host_spk_arch() -> str:
    machine = (platform.machine() or "").lower()
    if machine in {"aarch64", "arm64"}:
        return "arm64"
    return "x86_64"


def _is_native_spk_install() -> bool:
    return bool(getattr(sys, "frozen", False)) or Path("/var/packages/gphotos-migrator").is_dir()


def _parse_semver(version: str) -> tuple[int, int, int, int] | None:
    match = _SEMVER_RE.match((version or "").strip())
    if not match:
        return None
    return (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3)),
        int(match.group(4) or 0),
    )


def is_newer_version(latest: str, current: str) -> bool:
    """Return True strictly when `latest` is a higher semantic version than `current`."""
    latest_t = _parse_semver(latest)
    current_t = _parse_semver(current)
    if latest_t is None or current_t is None:
        return False
    return latest_t > current_t


@dataclass
class UpdateStatus:
    current_version: str
    current_sha: str
    build_date: str
    latest_version: str = ""
    latest_sha: str = ""
    latest_commit_message: str = ""
    latest_commit_date: str = ""
    update_available: bool = False
    release_url: str = ""
    spk_download_url: str = ""
    spk_sha256_url: str = ""
    auto_updater_configured: bool = False
    is_spk_install: bool = False
    checked_at: str | None = None
    error: str = ""
    release_error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class UpdateService:
    """Checks GitHub Releases for strictly newer builds and triggers Watchtower self-updates."""

    def __init__(self, *, cache_ttl_seconds: int = 1800) -> None:
        self._lock = threading.Lock()
        self._cache_ttl = cache_ttl_seconds
        self._last_checked_mono: float = 0.0
        self._cached: UpdateStatus | None = None

    @staticmethod
    def _short_sha(sha: str) -> str:
        cleaned = (sha or "").strip()
        return cleaned[:7] if len(cleaned) >= 7 else cleaned

    def get_status(
        self,
        settings: Settings,
        *,
        force: bool = False,
        http_client: httpx.Client | None = None,
    ) -> dict[str, Any]:
        """Return cached or freshly checked update status against GitHub."""
        with self._lock:
            now_mono = time.monotonic()
            if (
                not force
                and self._cached is not None
                and (now_mono - self._last_checked_mono) < self._cache_ttl
            ):
                self._cached.auto_updater_configured = bool(
                    settings.watchtower_url.strip() and settings.watchtower_token.strip()
                )
                return self._cached.to_dict()

        status = self._fetch_from_github(settings, http_client=http_client)
        with self._lock:
            self._cached = status
            self._last_checked_mono = time.monotonic()
        return status.to_dict()

    def _fetch_from_github(
        self,
        settings: Settings,
        *,
        http_client: httpx.Client | None = None,
    ) -> UpdateStatus:
        repo = settings.github_repo.strip()
        current_sha = settings.app_build_sha.strip() or "dev"
        arch = _host_spk_arch()
        status = UpdateStatus(
            current_version=__version__,
            current_sha=self._short_sha(current_sha),
            build_date=settings.app_build_date.strip(),
            release_url=f"https://github.com/{repo}/releases/latest",
            spk_download_url=f"https://github.com/{repo}/releases/latest/download/gphotos-migrator-dsm7-{arch}.spk",
            spk_sha256_url=f"https://github.com/{repo}/releases/latest/download/gphotos-migrator-dsm7-{arch}.spk.sha256",
            auto_updater_configured=bool(
                settings.watchtower_url.strip() and settings.watchtower_token.strip()
            ),
            is_spk_install=_is_native_spk_install(),
            checked_at=datetime.now(UTC).isoformat(),
        )

        if not repo:
            return status

        owns_client = http_client is None
        client = http_client or httpx.Client(
            timeout=12.0,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"gphotos-to-synology/{__version__}",
            },
        )
        try:
            # 1. Primary: check latest GitHub release tag, SPK asset URL & .sha256 checksum URL
            try:
                rel_resp = client.get(f"https://api.github.com/repos/{repo}/releases/latest")
                if rel_resp.status_code == 200:
                    rel_data = rel_resp.json()
                    status.latest_version = str(rel_data.get("tag_name") or "").lstrip("v")
                    if rel_data.get("html_url"):
                        status.release_url = str(rel_data["html_url"])
                    fallback_spk = ""
                    for asset in rel_data.get("assets") or []:
                        name = str(asset.get("name", ""))
                        dl_url = str(asset.get("browser_download_url") or "")
                        if not dl_url:
                            continue
                        if name.endswith(f"-{arch}.spk.sha256"):
                            status.spk_sha256_url = dl_url
                        elif name.endswith(f"-{arch}.spk"):
                            status.spk_download_url = dl_url
                            fallback_spk = ""
                        elif name.endswith(".spk") and not fallback_spk:
                            fallback_spk = dl_url
                    if fallback_spk and not status.spk_download_url:
                        status.spk_download_url = fallback_spk
                else:
                    status.release_error = f"GitHub release check returned HTTP {rel_resp.status_code}"
                    status.error = status.release_error
            except Exception as exc:
                status.release_error = f"Release check failed: {exc}"
                status.error = status.release_error
                logger.warning("GitHub release check failed: %s", exc)

            # 2. Optional diagnostic metadata: latest commit on main (never drives update_available)
            try:
                commit_resp = client.get(f"https://api.github.com/repos/{repo}/commits/main")
                if commit_resp.status_code == 200:
                    commit_data = commit_resp.json()
                    full_latest_sha = str(commit_data.get("sha") or "")
                    commit_obj = commit_data.get("commit") or {}
                    raw_msg = (
                        str(commit_obj.get("message") or "").splitlines()[0]
                        if commit_obj.get("message")
                        else ""
                    )
                    commit_date = str((commit_obj.get("committer") or {}).get("date") or "")
                    status.latest_sha = self._short_sha(full_latest_sha)
                    status.latest_commit_message = raw_msg[:140]
                    status.latest_commit_date = commit_date
            except Exception as exc:
                logger.debug("Optional GitHub commit metadata check skipped: %s", exc)

            # Compare strictly by release semver — never trigger on docs/Collab.md commits or downgrades
            if status.latest_version:
                status.update_available = is_newer_version(status.latest_version, __version__)
                if status.update_available:
                    self._notify_dsm_update_available(settings, status.latest_version)
            else:
                status.update_available = False
        finally:
            if owns_client:
                client.close()

        return status

    @staticmethod
    def _notify_dsm_update_available(
        settings: Settings,
        latest_version: str,
        *,
        synodsmnotify_path: str = "/usr/syno/bin/synodsmnotify",
    ) -> bool:
        """Send a one-time DSM desktop notification via synodsmnotify when a new release is found."""
        binary = synodsmnotify_path if Path(synodsmnotify_path).is_file() else shutil.which("synodsmnotify")
        if not binary:
            return False

        marker_path = settings.data_dir / "last_notified_update.txt"
        try:
            if marker_path.is_file() and marker_path.read_text(encoding="utf-8").strip() == latest_version:
                return False
        except OSError:
            pass

        try:
            proc = subprocess.run(
                [
                    binary,
                    "@administrators",
                    "Google Photos Migrator",
                    f"Update available: v{latest_version} (installed: v{__version__}). Open Package Center to update.",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0:
                try:
                    settings.data_dir.mkdir(parents=True, exist_ok=True)
                    marker_path.write_text(latest_version + "\n", encoding="utf-8")
                except OSError:
                    pass
                return True
        except Exception as exc:
            logger.debug("synodsmnotify skipped: %s", exc)
        return False

    def trigger_self_update(
        self,
        settings: Settings,
        *,
        http_client: httpx.Client | None = None,
    ) -> dict[str, Any]:
        """Ask the scoped Watchtower companion container via POST to pull the latest image and restart."""
        wt_url = settings.watchtower_url.strip().rstrip("/")
        wt_token = settings.watchtower_token.strip()
        if not wt_url or not wt_token:
            raise RuntimeError(
                "Auto-updater (Watchtower) is not configured. Re-deploy with the included "
                "docker-compose.yml or pull the latest image in Synology Container Manager."
            )

        owns_client = http_client is None
        client = http_client or httpx.Client(timeout=20.0)
        headers = {"Authorization": f"Bearer {wt_token}"}
        try:
            resp = client.post(f"{wt_url}/v1/update", params={"async": "1"}, headers=headers)
            resp.raise_for_status()
            return {
                "ok": True,
                "message": "Update triggered! Pulling the latest image and restarting — this window will reconnect automatically.",
            }
        finally:
            if owns_client:
                client.close()
