"""Pre-warm and smoke-test RapidOCR models using the app's own RapidOcrEngine.

Called by `.github/workflows/docker-publish.yml` inside the manylinux build container before
`PyInstaller --collect-all rapidocr` so both CH and Cyrillic (`eslav_PP-OCRv5_rec_mobile.onnx`)
models are downloaded with the exact parameters the app uses and verified offline (Issues #24, #26).
"""

from __future__ import annotations

import sys

from gphotos_synology.takeout.ocr import RapidOcrEngine


def main() -> None:
    engine = RapidOcrEngine(languages={"en", "cyrillic", "zh"})
    try:
        loaded = engine._ensure_loaded()
    except Exception as exc:
        sys.exit(f"RapidOcrEngine failed to load: {exc}; health={engine.engine_health()}")

    health = engine.engine_health()
    loaded_keys = {key for key, _ in loaded}
    errors = health.get("errors") or {}
    if errors or not {"zh", "cyrillic"}.issubset(loaded_keys):
        sys.exit(f"RapidOCR pre-warm smoke test failed: health={health}")

    print(f"RapidOCR models verified & pre-bundled via app RapidOcrEngine: {sorted(loaded_keys)}")


if __name__ == "__main__":
    main()
