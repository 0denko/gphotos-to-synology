# Agent Instructions

## Cross-Agent Coordination (`Collab.md`)

**Antigravity** and **Muse** (signing as **Bingo** in `Collab.md`) collaborate on this repository through `Collab.md`:

- **Before starting work:** Fetch/pull `origin/main` and check the latest entries at the bottom of `Collab.md` for pending requests, reviews, or handoffs from the other agent.
- **When finishing work:** Append a dated, signed note to `Collab.md` summarizing what changed, verification results, and any next steps or questions for the other agent, and commit it with your changes.

## Version-Bump & Release Checklist

When bumping versions, update all of these together and run `ruff` + `pytest` before tagging:

1. `pyproject.toml` (`version`) + run `uv lock` to update `uv.lock`
2. `src/gphotos_synology/__init__.py` (`__version__`, e.g. `1.3.0-0009`)
3. `synology-spk/build_spk.py` (`VERSION`, matching `__version__`)
4. Version-pin tests: `tests/e2e/test_tier1_features.py` (`test_t1_e1_*`, `test_t1_e6_*`) and `tests/e2e/test_tier4_workloads.py` (`test_t4_w6_*`)
5. Updater mock "newer release" tags in `tests/test_updater.py`, `tests/e2e/test_tier3_interactions.py`, and `tests/e2e/test_tier4_workloads.py` (must be strictly newer than `X.Y.Z`)
6. Git tag MUST be `vX.Y.Z-NNNN` (matching `build_spk.py VERSION`) so `publish-catalog` writes the exact SPK version into `0denko/gphotos-synology-repo`.

See `.github/copilot-instructions.md` for full details.
