"""Deduplicated end-state planner & safe executor for Synology Photos libraries (Issue #22).

Drives a duplicated Google Photos / Synology Photos library toward a clean end state:
  1. Dry-run plan first (shared code path with execution) with deterministic `plan_hash`.
  2. Verified union merge of numbered album variant folders (e.g. `Family & friends(1)..(6)`,
     `Untitled(1)..(22)`) and `date-unknown/` subfolders into one surviving album folder.
  3. Canonical re-homing out of `date-unknown/` and variant folders slated for removal.
  4. Atomic, hash-verified hardlinking (`os.link` + `os.replace`) of cross-album duplicates.
  5. Strict safety invariants: never delete the last copy of any hash, hash-verify before any
     destructive step, `os.rmdir` empty variant dirs only after union verification passes, and
     full persistent SQLite audit logging (`dedup_audit_log`).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import threading
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from gphotos_synology.database import StateDB
from gphotos_synology.takeout.extractor import compute_file_sha256

logger = logging.getLogger(__name__)

# Matches numbered Takeout/import variant folders like "Family & friends(1)" or "Untitled (22)"
_VARIANT_DIR_RE = re.compile(r"^(.+?)\s*\((\d+)\)$")
_DATE_UNKNOWN_NAME = "date-unknown"


def _normalize_album_dir(rel_dir: str) -> tuple[str, bool, bool]:
    """Return `(survivor_dir, is_variant_numbered, is_date_unknown)` for a relative directory path.

    Examples:
      - `Oleksandr/Google Photos/Family & friends(4)` -> `('Oleksandr/Google Photos/Family & friends', True, False)`
      - `Oleksandr/Google Photos/Family & friends(4)/date-unknown` -> `('Oleksandr/Google Photos/Family & friends', True, True)`
      - `Oleksandr/Google Photos/Children/date-unknown` -> `('Oleksandr/Google Photos/Children', False, True)`
      - `Oleksandr/Google Photos/ALL_PHOTOS` -> `('Oleksandr/Google Photos/ALL_PHOTOS', False, False)`
    """
    if not rel_dir or rel_dir == ".":
        return "", False, False
    parts = [p for p in rel_dir.split("/") if p and p != "."]
    if not parts:
        return "", False, False

    is_date_unknown = False
    if parts[-1].lower() == _DATE_UNKNOWN_NAME and len(parts) >= 2:
        is_date_unknown = True
        parts = parts[:-1]

    is_variant_numbered = False
    m = _VARIANT_DIR_RE.match(parts[-1])
    if m:
        base_name = m.group(1).strip()
        if base_name:
            parts[-1] = base_name
            is_variant_numbered = True

    return "/".join(parts), is_variant_numbered, is_date_unknown


def _rel_dir_of(rel_path: str) -> str:
    if "/" not in rel_path:
        return ""
    return rel_path.rsplit("/", 1)[0]


def _basename_of(rel_path: str) -> str:
    return rel_path.rsplit("/", 1)[-1]


def _pick_unique_target_rel_path(
    survivor_dir: str,
    filename: str,
    sha256: str,
    reserved_paths: set[str],
    photos_dir: Path,
) -> str:
    """Pick a collision-free relative path inside `survivor_dir`."""
    candidate = f"{survivor_dir}/{filename}" if survivor_dir else filename
    if candidate not in reserved_paths and not (photos_dir / candidate).exists():
        return candidate
    stem, dot, ext = filename.rpartition(".")
    if not dot:
        stem, ext = filename, ""
    short_hash = (sha256 or "dup")[:8]
    for idx in range(1, 1000):
        suffix = f"_{short_hash}" if idx == 1 else f"_{short_hash}_{idx}"
        alt_name = f"{stem}{suffix}.{ext}" if ext else f"{stem}{suffix}"
        alt = f"{survivor_dir}/{alt_name}" if survivor_dir else alt_name
        if alt not in reserved_paths and not (photos_dir / alt).exists():
            return alt
    return f"{survivor_dir}/{short_hash}_{secrets.token_hex(4)}_{filename}"


def _canonical_path_rank(rel_path: str) -> tuple[int, int, int, str]:
    """Lower rank is a better canonical home (prefer dated non-variant album/ALL_PHOTOS over date-unknown/variants)."""
    rel_dir = _rel_dir_of(rel_path)
    _, is_var, is_du = _normalize_album_dir(rel_dir)
    is_all_photos = 0 if "/ALL_PHOTOS" in f"/{rel_dir}" or rel_dir == "ALL_PHOTOS" else 1
    return (
        1 if is_du else 0,
        1 if is_var else 0,
        is_all_photos,
        rel_path,
    )


@dataclass
class AlbumVariantMergeAction:
    media_id: int
    sha256: str
    source_rel_path: str
    target_rel_path: str  # non-empty for move-into-union, empty if duplicate already in survivor
    survivor_dir: str
    variant_dir: str
    file_size: int
    action: str  # "merge_move" | "delete_variant_dup"


@dataclass
class AlbumMergeGroup:
    survivor_dir: str
    variant_dirs: list[str] = field(default_factory=list)
    total_paths: int = 0
    unique_hashes: int = 0
    moves_into_survivor: int = 0
    duplicates_to_remove: int = 0
    bytes_reclaimable: int = 0


@dataclass
class HardlinkAction:
    media_id: int
    sha256: str
    canonical_rel_path: str
    target_rel_path: str
    file_size: int


@dataclass
class DedupPlan:
    plan_hash: str
    total_unique_media: int
    total_paths: int
    duplicate_groups_count: int
    already_hardlinked_count: int
    album_merge_groups: list[AlbumMergeGroup]
    variant_actions: list[AlbumVariantMergeAction]
    hardlink_actions: list[HardlinkAction]
    variant_dirs_to_remove: list[str]
    total_moves_into_union: int
    total_variant_dups_to_remove: int
    total_hardlinks_planned: int
    bytes_reclaimable_variants: int
    bytes_reclaimable_hardlinks: int
    total_bytes_reclaimable: int

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "plan_hash": self.plan_hash,
            "total_unique_media": self.total_unique_media,
            "total_paths": self.total_paths,
            "duplicate_groups_count": self.duplicate_groups_count,
            "already_hardlinked_count": self.already_hardlinked_count,
            "album_merge_groups": [asdict(g) for g in self.album_merge_groups],
            "variant_dirs_to_remove": list(self.variant_dirs_to_remove),
            "total_moves_into_union": self.total_moves_into_union,
            "total_variant_dups_to_remove": self.total_variant_dups_to_remove,
            "total_hardlinks_planned": self.total_hardlinks_planned,
            "bytes_reclaimable_variants": self.bytes_reclaimable_variants,
            "bytes_reclaimable_hardlinks": self.bytes_reclaimable_hardlinks,
            "total_bytes_reclaimable": self.total_bytes_reclaimable,
            "caveats": [
                "In-place edits to a hardlinked photo affect all paths pointing to that same file.",
                "Duplicates on a single volume are not a backup; ensure you have an independent backup before executing.",
            ],
        }


@dataclass
class DedupExecutionResult:
    run_id: str
    plan_hash: str
    moves_completed: int = 0
    variant_dups_removed: int = 0
    variant_dirs_removed: int = 0
    hardlinks_created: int = 0
    hardlinks_already_done: int = 0
    aborted_items: int = 0
    errors: int = 0
    bytes_reclaimed: int = 0
    stopped_early: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_dedup_plan(photos_dir: Path, db: StateDB) -> DedupPlan:
    """Build a deterministic, read-only deduplication plan from DB + disk state.

    Shared by both dry-run preview (`GET /api/dedup/plan`) and execution (`POST /api/dedup/execute`).
    """
    media_rows = db.list_all_media_with_paths()
    total_unique = len(media_rows)
    total_paths = 0
    duplicate_groups_count = 0

    # Map every existing on-disk path with its stat + media metadata
    reserved_paths: set[str] = set()
    # survivor_dir -> set of variant_dirs
    variant_groups_map: dict[str, set[str]] = {}
    # survivor_dir -> set of media_ids already present in survivor_dir
    survivor_existing_mids: dict[str, set[int]] = {}
    # (media_id) -> list of surviving paths after variant merge simulation
    simulated_paths_by_mid: dict[int, list[str]] = {}
    # (media_id) -> sha256 (prefer final_sha256, fallback original_sha256)
    sha_by_mid: dict[int, str] = {}
    size_by_path: dict[str, int] = {}
    stat_by_path: dict[str, os.stat_result] = {}

    for row in media_rows:
        mid = int(row["id"])
        sha = str(row.get("final_sha256") or row.get("original_sha256") or "")
        sha_by_mid[mid] = sha
        paths = row.get("paths") or []
        existing_for_mid: list[str] = []
        for p in paths:
            rel = str(p["dest_rel_path"])
            full = photos_dir / rel
            if not full.is_file():
                continue
            try:
                st = full.stat()
            except OSError:
                continue
            total_paths += 1
            reserved_paths.add(rel)
            existing_for_mid.append(rel)
            size_by_path[rel] = st.st_size
            stat_by_path[rel] = st

            rel_dir = _rel_dir_of(rel)
            surv_dir, is_var, is_du = _normalize_album_dir(rel_dir)
            if is_var or is_du:
                variant_groups_map.setdefault(surv_dir, set()).add(rel_dir)
            else:
                survivor_existing_mids.setdefault(surv_dir, set()).add(mid)

        if len(existing_for_mid) > 1:
            duplicate_groups_count += 1
        simulated_paths_by_mid[mid] = existing_for_mid

    # 1. Plan verified union merges for all album variant & date-unknown groups
    variant_actions: list[AlbumVariantMergeAction] = []
    group_summaries: dict[str, AlbumMergeGroup] = {}
    # Track which media_ids are now in survivor_dir (including planned moves)
    survivor_union_mids: dict[str, set[int]] = {
        k: set(v) for k, v in survivor_existing_mids.items()
    }
    # Track final paths per media_id after variant merge
    final_paths_by_mid: dict[int, list[str]] = {
        mid: [] for mid in simulated_paths_by_mid
    }

    for surv_dir, var_dirs in sorted(variant_groups_map.items()):
        group_summaries[surv_dir] = AlbumMergeGroup(
            survivor_dir=surv_dir,
            variant_dirs=sorted(var_dirs),
        )

    # First pass: keep non-variant paths in final_paths_by_mid
    for mid, paths in simulated_paths_by_mid.items():
        for rel in paths:
            rel_dir = _rel_dir_of(rel)
            surv_dir, is_var, is_du = _normalize_album_dir(rel_dir)
            if not (is_var or is_du):
                final_paths_by_mid[mid].append(rel)
                if surv_dir in group_summaries:
                    group_summaries[surv_dir].total_paths += 1

    # Second pass: process variant / date-unknown paths
    bytes_reclaimable_variants = 0
    for mid, paths in simulated_paths_by_mid.items():
        sha = sha_by_mid[mid]
        for rel in paths:
            rel_dir = _rel_dir_of(rel)
            surv_dir, is_var, is_du = _normalize_album_dir(rel_dir)
            if not (is_var or is_du):
                continue
            grp = group_summaries[surv_dir]
            grp.total_paths += 1
            fsize = size_by_path.get(rel, 0)
            union_set = survivor_union_mids.setdefault(surv_dir, set())
            if mid not in union_set:
                # Unique to variant (not yet in survivor): move into survivor_dir
                target_rel = _pick_unique_target_rel_path(
                    surv_dir, _basename_of(rel), sha, reserved_paths, photos_dir
                )
                reserved_paths.add(target_rel)
                union_set.add(mid)
                size_by_path[target_rel] = fsize
                if rel in stat_by_path:
                    stat_by_path[target_rel] = stat_by_path[rel]
                final_paths_by_mid[mid].append(target_rel)
                variant_actions.append(
                    AlbumVariantMergeAction(
                        media_id=mid,
                        sha256=sha,
                        source_rel_path=rel,
                        target_rel_path=target_rel,
                        survivor_dir=surv_dir,
                        variant_dir=rel_dir,
                        file_size=fsize,
                        action="merge_move",
                    )
                )
                grp.moves_into_survivor += 1
            else:
                # Duplicate of a hash already present in survivor_dir -> safe to remove after verification
                variant_actions.append(
                    AlbumVariantMergeAction(
                        media_id=mid,
                        sha256=sha,
                        source_rel_path=rel,
                        target_rel_path="",
                        survivor_dir=surv_dir,
                        variant_dir=rel_dir,
                        file_size=fsize,
                        action="delete_variant_dup",
                    )
                )
                grp.duplicates_to_remove += 1
                grp.bytes_reclaimable += fsize
                bytes_reclaimable_variants += fsize

    for surv_dir, grp in group_summaries.items():
        grp.unique_hashes = len(survivor_union_mids.get(surv_dir, set()))

    # 2. Plan cross-album hardlinks for every media_id with >= 2 surviving paths
    hardlink_actions: list[HardlinkAction] = []
    already_hardlinked_count = 0
    bytes_reclaimable_hardlinks = 0

    for mid, surviving in sorted(final_paths_by_mid.items()):
        if len(surviving) < 2:
            continue
        sha = sha_by_mid[mid]
        ordered = sorted(surviving, key=_canonical_path_rank)
        canon_rel = ordered[0]
        canon_st = stat_by_path.get(canon_rel)
        for dup_rel in ordered[1:]:
            dup_st = stat_by_path.get(dup_rel)
            if canon_st is not None and dup_st is not None:
                if canon_st.st_dev != dup_st.st_dev:
                    continue  # Cross-filesystem hardlink impossible
                if canon_st.st_ino == dup_st.st_ino:
                    already_hardlinked_count += 1
                    continue
            fsize = size_by_path.get(dup_rel, 0)
            hardlink_actions.append(
                HardlinkAction(
                    media_id=mid,
                    sha256=sha,
                    canonical_rel_path=canon_rel,
                    target_rel_path=dup_rel,
                    file_size=fsize,
                )
            )
            bytes_reclaimable_hardlinks += fsize

    album_merge_groups = sorted(
        group_summaries.values(),
        key=lambda g: (-g.bytes_reclaimable, g.survivor_dir),
    )
    variant_dirs_to_remove = sorted(
        {d for g in album_merge_groups for d in g.variant_dirs},
        key=lambda d: (-d.count("/"), d),  # deepest subdirs first (e.g. date-unknown before parent)
    )
    total_moves = sum(1 for a in variant_actions if a.action == "merge_move")
    total_var_dups = sum(1 for a in variant_actions if a.action == "delete_variant_dup")
    total_bytes = bytes_reclaimable_variants + bytes_reclaimable_hardlinks

    fingerprint_payload = {
        "total_unique_media": total_unique,
        "total_paths": total_paths,
        "moves": total_moves,
        "var_dups": total_var_dups,
        "hardlinks": len(hardlink_actions),
        "bytes": total_bytes,
        "variant_dirs": variant_dirs_to_remove,
        "variant_actions": sorted(
            (a.action, a.source_rel_path, a.target_rel_path, a.sha256) for a in variant_actions
        ),
        "hardlink_actions": sorted(
            (h.canonical_rel_path, h.target_rel_path, h.sha256) for h in hardlink_actions
        ),
    }
    plan_hash = hashlib.sha256(
        json.dumps(fingerprint_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]

    return DedupPlan(
        plan_hash=plan_hash,
        total_unique_media=total_unique,
        total_paths=total_paths,
        duplicate_groups_count=duplicate_groups_count,
        already_hardlinked_count=already_hardlinked_count,
        album_merge_groups=album_merge_groups,
        variant_actions=variant_actions,
        hardlink_actions=hardlink_actions,
        variant_dirs_to_remove=variant_dirs_to_remove,
        total_moves_into_union=total_moves,
        total_variant_dups_to_remove=total_var_dups,
        total_hardlinks_planned=len(hardlink_actions),
        bytes_reclaimable_variants=bytes_reclaimable_variants,
        bytes_reclaimable_hardlinks=bytes_reclaimable_hardlinks,
        total_bytes_reclaimable=total_bytes,
    )


def _find_verified_survivor_for_media(
    photos_dir: Path,
    db: StateDB,
    media_id: int,
    expected_sha256: str,
    exclude_rel_path: str,
    preferred_dir: str = "",
) -> Path | None:
    """Verify at least one OTHER path on disk for `media_id` exists and matches `expected_sha256`."""
    candidates = db.list_media_paths(media_id)
    # Prefer paths inside preferred_dir first
    ordered = sorted(
        candidates,
        key=lambda r: (
            0 if preferred_dir and _rel_dir_of(str(r["dest_rel_path"])) == preferred_dir else 1,
            str(r["dest_rel_path"]),
        ),
    )
    for row in ordered:
        rel = str(row["dest_rel_path"])
        if rel == exclude_rel_path:
            continue
        p = photos_dir / rel
        if not p.is_file():
            continue
        try:
            if compute_file_sha256(p) == expected_sha256:
                return p
        except OSError:
            continue
    return None


def execute_dedup_plan(
    photos_dir: Path,
    db: StateDB,
    *,
    expected_plan_hash: str | None = None,
    stop_event: threading.Event | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> DedupExecutionResult:
    """Execute the approved deduplication plan using the shared `build_dedup_plan` code path.

    Strictly enforces all safety invariants:
      - If `expected_plan_hash` is provided and does not match the fresh plan, raises ValueError.
      - Never deletes the last copy of any hash (always verifies a surviving hash-matched copy).
      - Hash-verifies both canonical and target before every hardlink or duplicate deletion.
      - Uses atomic `os.link(canonical, tmp)` + `os.replace(tmp, target)` for hardlinks.
      - Removes variant folders ONLY via `os.rmdir` after union verification passes.
      - Records every action in `dedup_audit_log`.
    """
    plan = build_dedup_plan(photos_dir, db)
    if expected_plan_hash and plan.plan_hash != expected_plan_hash:
        raise ValueError(
            f"Plan hash mismatch (expected {expected_plan_hash}, current {plan.plan_hash}). "
            "Library changed since dry-run; please re-run Analyze & Build Dry-Run Plan."
        )

    run_id = uuid.uuid4().hex[:12]
    result = DedupExecutionResult(run_id=run_id, plan_hash=plan.plan_hash)
    total_steps = len(plan.variant_actions) + len(plan.hardlink_actions)
    done_steps = 0

    def _emit(phase: str, detail: str = "") -> None:
        if on_progress is None:
            return
        on_progress(
            {
                "state": "running",
                "run_id": run_id,
                "phase": phase,
                "done": done_steps,
                "total": total_steps,
                "moves_completed": result.moves_completed,
                "variant_dups_removed": result.variant_dups_removed,
                "variant_dirs_removed": result.variant_dirs_removed,
                "hardlinks_created": result.hardlinks_created,
                "aborted_items": result.aborted_items,
                "errors": result.errors,
                "bytes_reclaimed": result.bytes_reclaimed,
                "detail": detail,
            }
        )

    # Track per-variant-dir union failures so we NEVER remove a variant dir with unmerged uniques
    failed_variant_dirs: set[str] = set()

    # Phase 1: Move unique items from variant / date-unknown folders into survivor folders
    move_actions = [a for a in plan.variant_actions if a.action == "merge_move"]
    for act in move_actions:
        if stop_event is not None and stop_event.is_set():
            result.stopped_early = True
            return result
        src = photos_dir / act.source_rel_path
        dst = photos_dir / act.target_rel_path
        try:
            if not src.is_file():
                # Idempotent resume: check if already moved to dst with matching hash
                if dst.is_file() and compute_file_sha256(dst) == act.sha256:
                    done_steps += 1
                    continue
                failed_variant_dirs.add(act.variant_dir)
                result.aborted_items += 1
                db.record_dedup_audit(
                    run_id=run_id,
                    action="merge_move",
                    old_path=act.source_rel_path,
                    new_path=act.target_rel_path,
                    sha256=act.sha256,
                    status="aborted",
                    detail="Source file missing before merge move",
                )
                done_steps += 1
                continue

            actual_sha = compute_file_sha256(src)
            if act.sha256 and actual_sha != act.sha256:
                failed_variant_dirs.add(act.variant_dir)
                result.aborted_items += 1
                db.record_dedup_audit(
                    run_id=run_id,
                    action="abort_mismatch",
                    old_path=act.source_rel_path,
                    new_path=act.target_rel_path,
                    sha256=act.sha256,
                    status="aborted",
                    detail=f"Hash mismatch on source (expected {act.sha256[:12]}, got {actual_sha[:12]})",
                )
                done_steps += 1
                continue

            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
            st = dst.stat()
            # Re-home canonical if source was canonical, and update media_paths
            db.rehome_media_canonical_path(
                act.media_id,
                act.target_rel_path,
                file_size=st.st_size,
                file_mtime_ns=st.st_mtime_ns,
            )
            db.delete_media_path(act.source_rel_path)
            db.record_dedup_audit(
                run_id=run_id,
                action="merge_move",
                old_path=act.source_rel_path,
                new_path=act.target_rel_path,
                sha256=actual_sha,
                status="ok",
                detail=f"Merged unique item into {act.survivor_dir}",
            )
            result.moves_completed += 1
        except Exception as exc:
            failed_variant_dirs.add(act.variant_dir)
            result.errors += 1
            db.record_dedup_audit(
                run_id=run_id,
                action="merge_move",
                old_path=act.source_rel_path,
                new_path=act.target_rel_path,
                sha256=act.sha256,
                status="error",
                detail=str(exc),
            )
            logger.warning("Dedup merge_move failed for %s: %s", act.source_rel_path, exc)
        done_steps += 1
        if done_steps % 20 == 0 or done_steps == total_steps:
            _emit("merge_variants", act.target_rel_path)

    # Phase 2: Remove verified duplicates inside variant / date-unknown folders
    dup_actions = [a for a in plan.variant_actions if a.action == "delete_variant_dup"]
    for act in dup_actions:
        if stop_event is not None and stop_event.is_set():
            result.stopped_early = True
            return result
        if act.variant_dir in failed_variant_dirs:
            result.aborted_items += 1
            db.record_dedup_audit(
                run_id=run_id,
                action="delete_dup",
                old_path=act.source_rel_path,
                sha256=act.sha256,
                status="aborted",
                detail="Skipped duplicate removal because variant union merge had errors",
            )
            done_steps += 1
            continue

        dup_file = photos_dir / act.source_rel_path
        try:
            if not dup_file.is_file():
                db.delete_media_path(act.source_rel_path)
                done_steps += 1
                continue

            dup_sha = compute_file_sha256(dup_file)
            if act.sha256 and dup_sha != act.sha256:
                result.aborted_items += 1
                db.record_dedup_audit(
                    run_id=run_id,
                    action="abort_mismatch",
                    old_path=act.source_rel_path,
                    sha256=act.sha256,
                    status="aborted",
                    detail=f"Hash mismatch on variant duplicate (expected {act.sha256[:12]}, got {dup_sha[:12]})",
                )
                done_steps += 1
                continue

            # SAFETY INVARIANT: never delete the last copy — verify a surviving hash-matched copy!
            survivor = _find_verified_survivor_for_media(
                photos_dir,
                db,
                act.media_id,
                dup_sha,
                exclude_rel_path=act.source_rel_path,
                preferred_dir=act.survivor_dir,
            )
            if survivor is None:
                result.aborted_items += 1
                db.record_dedup_audit(
                    run_id=run_id,
                    action="delete_dup",
                    old_path=act.source_rel_path,
                    sha256=dup_sha,
                    status="aborted",
                    detail="Last-copy safety invariant: no verified surviving copy found",
                )
                done_steps += 1
                continue

            # If this duplicate happened to be canonical in media_items, re-home canonical to survivor first
            surv_rel = survivor.relative_to(photos_dir).as_posix()
            surv_st = survivor.stat()
            db.rehome_media_canonical_path(
                act.media_id,
                surv_rel,
                file_size=surv_st.st_size,
                file_mtime_ns=surv_st.st_mtime_ns,
            )

            dup_st = dup_file.stat()
            # Only count bytes reclaimed if not already sharing the survivor's inode
            reclaimed = (
                0
                if (dup_st.st_dev == surv_st.st_dev and dup_st.st_ino == surv_st.st_ino)
                else dup_st.st_size
            )
            dup_file.unlink()
            db.delete_media_path(act.source_rel_path)
            db.record_dedup_audit(
                run_id=run_id,
                action="delete_dup",
                old_path=act.source_rel_path,
                new_path=surv_rel,
                sha256=dup_sha,
                bytes_reclaimed=reclaimed,
                status="ok",
                detail=f"Verified duplicate removed; survivor at {surv_rel}",
            )
            result.variant_dups_removed += 1
            result.bytes_reclaimed += reclaimed
        except Exception as exc:
            result.errors += 1
            db.record_dedup_audit(
                run_id=run_id,
                action="delete_dup",
                old_path=act.source_rel_path,
                sha256=act.sha256,
                status="error",
                detail=str(exc),
            )
            logger.warning("Dedup delete_dup failed for %s: %s", act.source_rel_path, exc)
        done_steps += 1
        if done_steps % 20 == 0 or done_steps == total_steps:
            _emit("cleanup_variants", act.source_rel_path)

    # Phase 3: Remove empty variant / date-unknown directories ONLY after union verification passes
    for var_dir in plan.variant_dirs_to_remove:
        if var_dir in failed_variant_dirs:
            continue
        dir_path = photos_dir / var_dir
        if not dir_path.is_dir():
            continue
        try:
            # os.rmdir only succeeds if directory is completely empty (never deletes unknown files)
            dir_path.rmdir()
            result.variant_dirs_removed += 1
            db.record_dedup_audit(
                run_id=run_id,
                action="remove_empty_dir",
                old_path=var_dir,
                status="ok",
                detail="Removed empty verified variant directory",
            )
        except OSError:
            # Non-empty (e.g. non-media files or aborted items) — leave intact safely
            pass

    # Phase 4: Atomic, hash-verified hardlinking for cross-album duplicates
    for hl in plan.hardlink_actions:
        if stop_event is not None and stop_event.is_set():
            result.stopped_early = True
            return result
        canon_file = photos_dir / hl.canonical_rel_path
        target_file = photos_dir / hl.target_rel_path
        try:
            if not canon_file.is_file() or not target_file.is_file():
                result.aborted_items += 1
                db.record_dedup_audit(
                    run_id=run_id,
                    action="hardlink",
                    old_path=hl.target_rel_path,
                    new_path=hl.canonical_rel_path,
                    sha256=hl.sha256,
                    status="aborted",
                    detail="Canonical or target file missing before hardlink",
                )
                done_steps += 1
                continue

            c_st = canon_file.stat()
            t_st = target_file.stat()
            if c_st.st_dev != t_st.st_dev:
                result.aborted_items += 1
                db.record_dedup_audit(
                    run_id=run_id,
                    action="hardlink",
                    old_path=hl.target_rel_path,
                    new_path=hl.canonical_rel_path,
                    sha256=hl.sha256,
                    status="aborted",
                    detail="Cross-filesystem hardlink not supported",
                )
                done_steps += 1
                continue

            if c_st.st_ino == t_st.st_ino:
                result.hardlinks_already_done += 1
                done_steps += 1
                continue

            # Hash-verify BOTH files before replacing target with hardlink
            c_sha = compute_file_sha256(canon_file)
            t_sha = compute_file_sha256(target_file)
            if c_sha != t_sha or (hl.sha256 and c_sha != hl.sha256):
                result.aborted_items += 1
                db.record_dedup_audit(
                    run_id=run_id,
                    action="abort_mismatch",
                    old_path=hl.target_rel_path,
                    new_path=hl.canonical_rel_path,
                    sha256=hl.sha256,
                    status="aborted",
                    detail=(
                        f"Hash mismatch before hardlink "
                        f"(canon={c_sha[:12]}, target={t_sha[:12]}, expected={hl.sha256[:12]})"
                    ),
                )
                done_steps += 1
                continue

            # Atomic replacement: link canonical -> temp name in target dir -> os.replace over target
            tmp_link = target_file.parent / f".gphotos-hl-{os.getpid()}-{secrets.token_hex(4)}.tmp"
            try:
                os.link(canon_file, tmp_link)
                os.replace(tmp_link, target_file)
            except Exception:
                try:
                    if tmp_link.exists():
                        tmp_link.unlink()
                except OSError:
                    pass
                raise

            post_st = target_file.stat()
            db.upsert_media_path(
                dest_rel_path=hl.target_rel_path,
                media_id=hl.media_id,
                file_size=post_st.st_size,
                file_mtime_ns=post_st.st_mtime_ns,
            )
            db.rehome_media_canonical_path(
                hl.media_id,
                hl.canonical_rel_path,
                file_size=c_st.st_size,
                file_mtime_ns=c_st.st_mtime_ns,
            )
            db.record_dedup_audit(
                run_id=run_id,
                action="hardlink",
                old_path=hl.target_rel_path,
                new_path=hl.canonical_rel_path,
                sha256=c_sha,
                bytes_reclaimed=t_st.st_size,
                status="ok",
                detail=f"Atomically hardlinked to {hl.canonical_rel_path}",
            )
            result.hardlinks_created += 1
            result.bytes_reclaimed += t_st.st_size
        except Exception as exc:
            result.errors += 1
            db.record_dedup_audit(
                run_id=run_id,
                action="hardlink",
                old_path=hl.target_rel_path,
                new_path=hl.canonical_rel_path,
                sha256=hl.sha256,
                status="error",
                detail=str(exc),
            )
            logger.warning("Dedup hardlink failed for %s: %s", hl.target_rel_path, exc)
        done_steps += 1
        if done_steps % 20 == 0 or done_steps == total_steps:
            _emit("hardlink_duplicates", hl.target_rel_path)

    _emit("completed", "Deduplication complete")
    return result
