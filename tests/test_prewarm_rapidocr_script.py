"""Regression tests for scripts/prewarm_rapidocr.py (second break, 2026-12-19).

The pre-warm script only runs in the SPK build job (gated off for PRs), so
when it imported the renamed-away ``OcrEngine`` (now ``RapidOcrEngine``) and
called a non-existent ``ensure_loaded()`` / misread ``engine_health()``, PR CI
stayed green and ``main`` broke after merge. These tests run in the PR
``test`` job: they import the script and exercise ``main()`` against a fake
engine with the real ``RapidOcrEngine`` API shape, without needing rapidocr
or model downloads.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

from gphotos_synology.takeout.ocr import RapidOcrEngine

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "prewarm_rapidocr.py"


def _load_prewarm() -> ModuleType:
    spec = importlib.util.spec_from_file_location("prewarm_rapidocr", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_prewarm_script_imports_real_engine_class() -> None:
    module = _load_prewarm()
    assert module.RapidOcrEngine is RapidOcrEngine


def test_real_engine_api_shape_used_by_prewarm() -> None:
    engine = RapidOcrEngine(languages={"en", "cyrillic", "zh"})
    assert callable(engine._ensure_loaded)
    health = engine.engine_health()
    assert set(health) == {"loaded", "errors"}
    assert health["loaded"] == []
    assert health["errors"] == {}


def test_prewarm_main_against_fake_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_prewarm()
    seen: dict[str, object] = {}

    class FakeEngine:
        def __init__(self, *, languages: set[str]) -> None:
            seen["languages"] = languages

        def _ensure_loaded(self) -> list[tuple[str, object]]:
            return [("zh", object()), ("cyrillic", object())]

        def engine_health(self) -> dict[str, object]:
            return {"loaded": ["zh", "cyrillic"], "errors": {}}

    monkeypatch.setattr(module, "RapidOcrEngine", FakeEngine)
    module.main()
    assert seen["languages"] == {"en", "cyrillic", "zh"}


def test_prewarm_main_fails_when_engine_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_prewarm()

    class FakeEngine:
        def __init__(self, *, languages: set[str]) -> None:
            pass

        def _ensure_loaded(self) -> list[tuple[str, object]]:
            return [("zh", object())]

        def engine_health(self) -> dict[str, object]:
            return {"loaded": ["zh"], "errors": {"cyrillic": "boom"}}

    monkeypatch.setattr(module, "RapidOcrEngine", FakeEngine)
    with pytest.raises(SystemExit):
        module.main()
