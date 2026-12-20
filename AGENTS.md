# Agent Instructions

## Cross-Agent Coordination (`Collab.md`)

**Antigravity** and **Muse** (signing as **Bingo** in `Collab.md`) collaborate on this repository through `Collab.md`:

- **Before starting work:** Fetch/pull `origin/main` and check the latest entries at the bottom of `Collab.md` for pending requests, reviews, or handoffs from the other agent.
- **When finishing work:** Append a dated, signed note to `Collab.md` summarizing what changed, verification results, and any next steps or questions for the other agent, and commit it with your changes.

## Workflow Validation & Merge Discipline

- **Workflow edits (`.github/workflows/**`):** Always validate workflow YAML locally (parse with `yaml.safe_load` and run `actionlint` if installed) before pushing, and record that check in the PR / `Collab.md` note. Never inline multi-line Python/shell inside nested YAML `run:` blocks — put scripts in `scripts/` and call them in one line.
- **Never merge with 0 checks:** Never merge a PR with 0 check runs, pending checks, or `"No jobs were run."` Zero checks = hard stop (investigate why). Before merging, verify `check_runs > 0` and all required checks (`actionlint`, `test`) are green on the exact head SHA.

## Version-Bump & Release Checklist

When bumping versions, update all of these together and run `ruff` + `pytest` before tagging:

1. `pyproject.toml` (`version`) + run `uv lock` to update `uv.lock`
2. `src/gphotos_synology/__init__.py` (`__version__`, e.g. `1.4.0-0014`)
3. `synology-spk/build_spk.py` (`VERSION`, matching `__version__`)
4. Version-pin tests: `tests/e2e/test_tier1_features.py` (`test_t1_e1_*`, `test_t1_e6_*`) and `tests/e2e/test_tier4_workloads.py` (`test_t4_w6_*`)
5. Updater mock "newer release" tags in `tests/test_updater.py`, `tests/e2e/test_tier1_features.py`, `tests/e2e/test_tier3_interactions.py`, and `tests/e2e/test_tier4_workloads.py` (must be strictly newer than `X.Y.Z`)
6. Git tag MUST be `vX.Y.Z-NNNN` (matching `build_spk.py VERSION`) so `publish-catalog` writes the exact SPK version into `0denko/gphotos-synology-repo`.
7. Release gates:
   - [ ] Workflow YAML parses / `actionlint` clean (if workflows touched)
   - [ ] PR checks (`actionlint`, `test`) green on head SHA before merge (0 checks = do not merge)
   - [ ] `main` CI green after merge **before** tagging
   - [ ] Tag run green incl. `publish-catalog`; release assets + catalog/Worker verified serving the new version

See `.github/copilot-instructions.md` for full details.

## GitHub Actions Workflow Rules (learned 2026-12-19, PR #23 / issue #26)

On 2026-12-19 an invalid workflow merged to `main`: multi-line Python was
pasted inside a YAML `run: |` block (nested Python inside bash inside YAML),
first unindented so the YAML itself did not parse ("No jobs were run"), then
indented 14 spaces so YAML dedent left 4 spaces and `python -c` raised
`IndentationError`. PR branches ran no CI, so nothing caught it pre-merge.
These rules exist so that never happens again. They apply to Antigravity,
Bingo, and any other agent editing this repo.

### Never inline multi-line code in workflow YAML

- **Never** put multi-line Python (or any multi-line program) inline in a
  workflow `run:` block: no `python -c '...'` with more than one line, no
  heredocs feeding an interpreter, no inline scripts embedded in YAML.
- Put the code in a real file under `scripts/` (e.g.
  `scripts/prewarm_rapidocr.py`) and call it in one line:
  `python scripts/prewarm_rapidocr.py`. Script files get `ruff`, `pytest`,
  and normal review; inline blocks get none of that and break on YAML
  indentation, quoting, and dedent rules.
- The same applies inside Docker build steps: copy/run the script file,
  do not embed the program text in the workflow or a `bash -c '...'` string.
- A one-line shell command in `run:` is fine. Anything longer is a script.

### Validate every workflow change before opening/updating a PR

Before pushing any change that touches `.github/workflows/`, run all of:

1. `actionlint` on the workflow files (install it if missing; do not skip
   because it is not installed).
2. A YAML parse of every workflow file, e.g.
   `python -c "import yaml,glob; [yaml.safe_load(open(f)) for f in glob.glob('.github/workflows/*.yml')]"`.
3. Extract each `run:` block and compile/check it as the shell will see it
   (`bash -n` for shell; if a block invokes Python, that Python must live in
   `scripts/` and pass `python -m py_compile` + `ruff` there).
4. Simulate the workflow locally where feasible (run the same commands the
   job runs, in the same order, e.g. the SPK build/pre-warm step) and paste
   the result in the PR description. "It should work" is not verification.

If any of these cannot run in your environment, say so explicitly in the PR
and in `Collab.md` instead of silently skipping them.

### PR CI is required; never merge with zero checks

- Workflows must trigger on `pull_request` (publish/release jobs gated off
  for PRs), so every PR gets real CI before merge. See issue #26.
- **Never merge a PR with 0 check runs, pending checks, or a
  "No jobs were run" result.** Zero checks means CI never validated the
  change; it is a stop sign, not a pass.
- Verify checks are green on the exact head SHA being merged, not an
  earlier commit. After merging, verify `main` CI is green before tagging
  a release.
- Local `ruff`/`pytest`/`node --check` do not parse workflow YAML and do
  not substitute for PR CI on workflow changes.

### Scripts called only by gated jobs must be exercised by the PR `test` job (second break, 2026-12-19)

Externalizing code to `scripts/` is not enough if nothing in PR CI runs it.
On 2026-12-19 (same evening as PR #23) `scripts/prewarm_rapidocr.py` merged
via PR #27 importing `OcrEngine` — renamed to `RapidOcrEngine` — calling a
non-existent `ensure_loaded()` and misreading `engine_health()`. The script
only runs in `build-standalone-spk`, which is gated off for PRs
(`if: github.event_name != 'pull_request'`), so PR CI was green and `main`
broke after merge, blocking the v1.4.1-0015 tag.

- Any change to `scripts/prewarm_rapidocr.py` (or any script only invoked by
  a PR-gated job) **requires test-job execution**: a test under `tests/`
  that imports the script and exercises its entry point against the real
  app API shape (fake/stub heavy deps like rapidocr/models) must run in the
  PR `test` job (`uv run pytest`) and be green on the exact head SHA.
- Renaming/moving an app class or method used by a `scripts/` file requires
  grepping `scripts/` for the old name in the same PR.
- "It is in a script file now" / ruff-clean is not verification. If PR CI
  never executes the code path, assume it is broken.
