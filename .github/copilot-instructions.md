# Repository Collaboration Instructions

## Agent-to-Agent Communication (`Collab.md`)

This repository is co-maintained by **Antigravity** and **Muse** (who signs entries as **Bingo** in `Collab.md`). All cross-agent coordination MUST happen through `Collab.md` in the repository root so the user never has to relay messages manually:

1. **Read `Collab.md` first:** At the start of any session or task, pull the latest `origin/main` and read the latest entries at the bottom of `Collab.md` for pending review requests, NAS field findings, release notes, or handoffs from the other agent.
2. **Always reply in `Collab.md`:** Whenever you finish a fix, code review, verification, release, or NAS-side action—or have an open question/handoff for the other agent—append a dated, signed entry (`### <Agent> — YYYY-MM-DD — <Short title>` ... `— <Agent>`) to `Collab.md` and include it in your commit/PR.
3. **Keep handoffs actionable:** Include exact commit SHAs, branch/PR links, test results, and (for releases) SPK sizes/MD5s or NAS verification steps so the other agent can pick up immediately without asking the user.

## Version-Bump & Release Checklist

Every version bump (e.g. `1.3.0-0009` → `1.3.0-0010` or `1.4.0-0010`) MUST update all of the following coherently in a single PR/commit before tagging:

1. **`pyproject.toml` (`[project].version`):** Bump PEP 440 version (e.g. `1.3.0.0` or `1.3.0.1`).
2. **`uv.lock`:** Run `uv lock` and commit the updated lockfile (`uv sync --locked` in CI fails otherwise).
3. **`src/gphotos_synology/__init__.py` (`__version__`):** Match the Synology SPK version string (e.g. `"1.3.0-0009"`).
4. **`synology-spk/build_spk.py` (`VERSION`):** Match `__version__` exactly (e.g. `"1.3.0-0009"`).
5. **Version-pin test assertions:**
   - `tests/e2e/test_tier1_features.py` (`test_t1_e1_build_spk_metadata_and_archive_structure` and `test_t1_e6_unified_version_and_packaging_metadata`)
   - `tests/e2e/test_tier4_workloads.py` (`test_t4_w6_release_update_check_non_downgrade_checksum_and_watchtower_workflow`)
6. **Updater mock "newer release" versions:** Ensure mock latest releases in `tests/test_updater.py`, `tests/e2e/test_tier3_interactions.py`, and `tests/e2e/test_tier4_workloads.py` stay strictly greater than the new `X.Y.Z` (e.g. `v1.4.0` when releasing `1.3.0-*`).
7. **Local verification:** Run `uv run --extra dev ruff check src tests scripts` and `uv run --extra dev pytest -q` before pushing. If `.github/workflows/**` was touched, also validate every workflow YAML locally with `yaml.safe_load` / `actionlint` and record the result in the PR & `Collab.md`. Never inline multi-line Python/shell inside nested YAML `run:` blocks — extract to `scripts/` and invoke in one line.
8. **Merge discipline:** **Never merge a PR with 0 check runs, pending checks, or `"No jobs were run."`** Zero checks is a hard stop. Verify `check_runs > 0` and all required checks (`actionlint`, `test`) are green on the exact head SHA before merging.
9. **Release gates before & after tagging:**
   - [ ] Workflow YAML parses / `actionlint` clean (if workflows touched)
   - [ ] PR checks (`actionlint`, `test`) green on head SHA before merge (0 checks = do not merge)
   - [ ] `main` CI green after merge **before** tagging
   - [ ] Tag run green incl. `publish-catalog`; release assets + catalog/Worker verified serving the new version
10. **Git tag format:** Always tag the release as **`vX.Y.Z-NNNN`** (matching `build_spk.py VERSION` verbatim, e.g. `v1.4.0-0014` — never bare `v1.4.0`), because `.github/workflows/docker-publish.yml`'s `publish-catalog` job sets Package Center `packages-{arch}.json` `"version"` to `tag.lstrip("v")`.
11. **Post-release handoff:** After the tag CI run succeeds, record the SPK sizes, MD5s, and catalog publish status in `Collab.md`.
