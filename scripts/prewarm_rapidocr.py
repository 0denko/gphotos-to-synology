"""Pre-warm and smoke-test RapidOCR models using the app's own OcrEngine.

Called by `.github/workflows/docker-publish.yml` inside the manylinux build container before
`PyInstaller --collect-all rapidocr` so both CH and Cyrillic (`eslav_PP-OCRv5_rec_mobile.onnx`)
models are downloaded with the exact parameters the app uses and verified offline (Issues #24, #26).
"""

from __future__ import annotations

import sys

from gphotos_synology.takeout.ocr import OcrEngine


def main() -> None:
    engine = OcrEngine(languages=("en", "cyrillic", "zh"))
    if not engine.ensure_loaded():
        sys.exit(f"OcrEngine failed to load: {engine.engine_health()}")

    health = engine.engine_health()
    engines = health.get("engines") or {}
    unhealthy = [name for name, info in engines.items() if not info.get("healthy", True)]
    if unhealthy or not {"zh", "cyrillic"}.issubset(engines.keys()):
        sys.exit(f"RapidOCR pre-warm smoke test failed: health={health}")

    print(f"RapidOCR models verified & pre-bundled via app OcrEngine: {sorted(engines.keys())}")


if __name__ == "__main__":
    main()
