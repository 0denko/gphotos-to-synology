"""Offline multilingual OCR (English, Cyrillic, Chinese), category auto-tagging, and EXIF/XMP write-back."""
# ruff: noqa: RUF001

from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from PIL import Image, ImageOps

from gphotos_synology.takeout.metadata import exiftool_available

logger = logging.getLogger(__name__)

OCR_BLOCK_HEADER = "[OCR]"
_OCR_BLOCK_RE = re.compile(r"(?:\r?\n)*\[OCR\][\s\S]*$")
_WHITESPACE_RE = re.compile(r"[ \t]+")
_PRICE_RE = re.compile(
    r"(?:[$€£¥₴]\s*\d+(?:[.,]\d{2})?|\d+[.,]\d{2}\s*(?:usd|eur|uah|грн|руб|元|¥|₴|€|\$))",
    re.IGNORECASE,
)
_RECEIPT_KEYWORDS_RE = re.compile(
    r"\b(?:total|subtotal|sub-total|tax|vat|receipt|change|cashier|visa|mastercard|debit|credit|"
    r"разом|всього|сума|чек|пдв|готівка|карта|решта|итого|сумма|касса|ндс|сдача)\b|"
    r"(?:合计|总计|小计|发票|收据|实付|找零|应付|消费|现金)",
    re.IGNORECASE,
)
_SCREENSHOT_NAME_RE = re.compile(r"^(?:screenshot|screen[\s_-]?shot|scr_)", re.IGNORECASE)
_SCREENSHOT_UI_RE = re.compile(
    r"(?:\b\d{1,2}:\d{2}\s*(?:am|pm)?\b.*(?:\b5g\b|\blte\b|\bwi-?fi\b|\d{1,3}%))|"
    r"(?:\b(?:https?://|www\.)\S+)|(?:\b(?:reply|forward|inbox|settings|notifications)\b)",
    re.IGNORECASE,
)
_MAX_OCR_SIDE_PX = 1600


@dataclass
class OcrLine:
    """Single detected text line with recognition confidence in [0.0, 1.0]."""

    text: str
    confidence: float


@dataclass
class OcrResult:
    """Normalized OCR extraction result for one image."""

    text: str = ""
    lines: list[OcrLine] = field(default_factory=list)
    mean_confidence: float = 0.0
    tags: list[str] = field(default_factory=list)
    engine: str = "rapidocr"


class OcrBackend(Protocol):
    """Protocol implemented by OCR engines (real RapidOCR or test doubles)."""

    engine_name: str

    def extract_lines(self, image_path: Path) -> list[OcrLine]: ...


def ocr_engine_info() -> dict[str, Any]:
    """Report whether the optional offline RapidOCR + ONNX Runtime stack is installed."""
    has_rapidocr = importlib.util.find_spec("rapidocr") is not None
    has_ort = importlib.util.find_spec("onnxruntime") is not None
    if has_rapidocr and has_ort:
        return {
            "available": True,
            "engine": "rapidocr",
            "languages_supported": ["en", "cyrillic", "zh"],
            "reason": "RapidOCR (ONNX Runtime) ready",
        }
    missing = [name for name, ok in (("rapidocr", has_rapidocr), ("onnxruntime", has_ort)) if not ok]
    return {
        "available": False,
        "engine": "none",
        "languages_supported": ["en", "cyrillic", "zh"],
        "reason": f"Optional OCR packages not installed ({', '.join(missing)}). Install with extra '[ocr]'.",
    }


def clean_ocr_lines(
    lines: list[OcrLine],
    *,
    min_confidence: float = 0.65,
    max_chars: int = 1500,
) -> tuple[str, float]:
    """Filter low-confidence noise, normalize whitespace, deduplicate, and bound length."""
    kept: list[OcrLine] = []
    seen_recent: set[str] = set()

    for line in lines:
        if line.confidence < min_confidence:
            continue
        cleaned = _WHITESPACE_RE.sub(" ", line.text).strip()
        if not cleaned:
            continue
        # Drop isolated 1-character punctuation noise
        if len(cleaned) == 1 and not cleaned.isalnum():
            continue
        norm_key = cleaned.casefold()
        if norm_key in seen_recent:
            continue
        seen_recent.add(norm_key)
        kept.append(OcrLine(text=cleaned, confidence=line.confidence))

    if not kept:
        return "", 0.0

    mean_conf = sum(item.confidence for item in kept) / len(kept)
    joined = "\n".join(item.text for item in kept)
    if len(joined) > max_chars:
        truncated = joined[:max_chars].rsplit(" ", 1)[0].rstrip()
        if not truncated:
            truncated = joined[:max_chars].rstrip()
        joined = f"{truncated}…"
    return joined, round(mean_conf, 4)


def merge_ocr_description(existing_description: str, ocr_text: str) -> str:
    """Merge OCR text into an existing photo description idempotently without losing human captions."""
    base = _OCR_BLOCK_RE.sub("", existing_description or "").strip()
    clean_ocr = (ocr_text or "").strip()
    if not clean_ocr:
        return base
    if not base:
        return f"{OCR_BLOCK_HEADER}\n{clean_ocr}"
    return f"{base}\n\n{OCR_BLOCK_HEADER}\n{clean_ocr}"


def classify_ocr_tags(
    *,
    text: str,
    lines: list[OcrLine],
    mean_confidence: float,
    filename: str,
    width: int = 0,
    height: int = 0,
) -> list[str]:
    """Assign clean, mobile-friendly category tags based on OCR text and image heuristics."""
    clean = text.strip()
    if not clean:
        return []

    tags: list[str] = []
    if len(clean) >= 15 and mean_confidence >= 0.70:
        tags.append("has-text")

    # 1. Screenshot detection (filename cue or screen-aspect PNG with UI text)
    is_screenshot = bool(_SCREENSHOT_NAME_RE.match(filename))
    if not is_screenshot and Path(filename).suffix.lower() == ".png" and width > 0 and height > 0:
        ratio = max(width, height) / min(width, height)
        screen_ratio = 1.65 <= ratio <= 2.35 or abs(ratio - (4 / 3)) <= 0.05
        if screen_ratio and _SCREENSHOT_UI_RE.search(clean):
            is_screenshot = True
    if is_screenshot:
        tags.append("screenshot")

    # 2. Receipt detection (receipt keywords + price/currency patterns)
    price_hits = len(_PRICE_RE.findall(clean))
    keyword_hits = len(_RECEIPT_KEYWORDS_RE.findall(clean))
    is_receipt = (keyword_hits >= 1 and price_hits >= 2) or (keyword_hits >= 2 and price_hits >= 1)
    if is_receipt:
        tags.append("receipt")

    # 3. Document detection (dense multi-line text not already classified as screenshot/receipt)
    line_count = len([ln for ln in clean.splitlines() if ln.strip()])
    if not is_screenshot and not is_receipt and (len(clean) >= 150 or line_count >= 8):
        tags.append("document")

    return list(dict.fromkeys(tags))


def _build_smoke_test_image_array() -> Any:
    """Create a small synthetic white image with crisp black text for startup engine smoke-testing."""
    import numpy as np
    from PIL import ImageDraw

    img = Image.new("RGB", (240, 64), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.text((16, 20), "TEST 12345", fill=(0, 0, 0))
    return np.asarray(img)


class RapidOcrEngine:
    """Lazy, thread-safe RapidOCR wrapper supporting English, Cyrillic, and Chinese on CPU."""

    engine_name = "rapidocr"

    def __init__(
        self,
        *,
        languages: set[str] | None = None,
        models_dir: Path | None = None,
        smoke_test_on_load: bool = True,
    ) -> None:
        self.languages = languages or {"en", "cyrillic", "zh"}
        self.models_dir = models_dir
        self.smoke_test_on_load = smoke_test_on_load
        self._lock = threading.Lock()
        self._engines: list[tuple[str, Any]] | None = None
        self._engine_errors: dict[str, str] = {}
        self._logged_runtime_errors: set[str] = set()

    def engine_health(self) -> dict[str, Any]:
        """Return per-engine load/smoke-test health for UI diagnostics."""
        return {
            "loaded": [k for k, _ in (self._engines or [])],
            "errors": dict(self._engine_errors),
        }

    def _smoke_test_engine(self, lang_key: str, engine: Any) -> bool:
        """Run a fast synthetic smoke test so misconfigured models fail at load, not per-image."""
        if not self.smoke_test_on_load:
            return True
        try:
            arr = _build_smoke_test_image_array()
            engine(arr)
            return True
        except Exception as exc:
            msg = str(exc)
            self._engine_errors[lang_key] = msg
            logger.error(
                "OCR engine '%s' failed startup smoke test and will be disabled: %s",
                lang_key,
                msg,
            )
            return False

    def _ensure_loaded(self) -> list[tuple[str, Any]]:
        if self._engines is not None:
            return self._engines
        with self._lock:
            if self._engines is not None:
                return self._engines

            info = ocr_engine_info()
            if not info["available"]:
                raise RuntimeError(info["reason"])

            import rapidocr as _rapidocr_mod
            from rapidocr import LangRec, RapidOCR

            ocr_version_enum = getattr(_rapidocr_mod, "OCRVersion", None)
            ppocr_v5 = getattr(ocr_version_enum, "PPOCRV5", None) if ocr_version_enum else None
            model_type_enum = getattr(_rapidocr_mod, "ModelType", None)
            model_mobile = getattr(model_type_enum, "MOBILE", None) if model_type_enum else None

            if self.models_dir is not None:
                self.models_dir.mkdir(parents=True, exist_ok=True)

            specs: list[tuple[str, dict[str, Any]]] = []
            want_zh = "zh" in self.languages
            want_cyr = "cyrillic" in self.languages
            want_en = "en" in self.languages

            # PP-OCR CH model natively handles Chinese + English + digits in one pass
            if want_zh:
                specs.append(("zh", {"Rec.lang_type": LangRec.CH}))
            elif want_en and not want_cyr:
                specs.append(("en", {"Rec.lang_type": LangRec.EN}))

            # Cyrillic model handles Ukrainian/Russian/Belarusian + English.
            # Issue #24: eslav is supported by PP-OCRv5/v3 (NOT PP-OCRv6 small), so pin PPOCRV5.
            if want_cyr:
                cyr_lang = getattr(LangRec, "ESLAV", None) or getattr(LangRec, "CYRILLIC", None)
                if cyr_lang is not None:
                    cyr_params: dict[str, Any] = {"Rec.lang_type": cyr_lang}
                    if ppocr_v5 is not None:
                        cyr_params["Rec.ocr_version"] = ppocr_v5
                    # eslav PP-OCRv5 only ships as mobile; default small is invalid
                    if model_mobile is not None:
                        cyr_params["Rec.model_type"] = model_mobile
                    specs.append(("cyrillic", cyr_params))
                elif not specs:
                    specs.append(("default", {}))

            if not specs:
                specs.append(("default", {}))

            loaded: list[tuple[str, Any]] = []
            for lang_key, params in specs:
                try:
                    eng = RapidOCR(params=params) if params else RapidOCR()
                except Exception as exc:
                    self._engine_errors[lang_key] = str(exc)
                    logger.error("Failed initializing OCR engine '%s': %s", lang_key, exc)
                    continue
                if self._smoke_test_engine(lang_key, eng):
                    loaded.append((lang_key, eng))

            if not loaded:
                err_summary = "; ".join(f"{k}: {v}" for k, v in self._engine_errors.items())
                raise RuntimeError(f"All OCR engines failed initialization: {err_summary or 'unknown error'}")

            self._engines = loaded
            return self._engines

    @staticmethod
    def _prepare_image_array(image_path: Path) -> Any:
        import numpy as np

        with Image.open(image_path) as raw:
            img = ImageOps.exif_transpose(raw).convert("RGB")
            max_side = max(img.width, img.height)
            if max_side > _MAX_OCR_SIDE_PX:
                scale = _MAX_OCR_SIDE_PX / max_side
                img = img.resize(
                    (max(1, int(img.width * scale)), max(1, int(img.height * scale))),
                    Image.Resampling.LANCZOS,
                )
            return np.asarray(img)

    @staticmethod
    def _parse_rapidocr_output(result: Any) -> list[OcrLine]:
        if result is None:
            return []
        # rapidocr v3 returns a RapidOCROutput object with .txts and .scores
        txts = getattr(result, "txts", None)
        scores = getattr(result, "scores", None)
        if txts is not None and scores is not None:
            return [
                OcrLine(text=str(t), confidence=float(s))
                for t, s in zip(txts, scores, strict=False)
                if str(t).strip()
            ]
        # Legacy list-of-tuples fallback: [(box, text, score), ...]
        if isinstance(result, (list, tuple)):
            parsed: list[OcrLine] = []
            for item in result:
                if isinstance(item, (list, tuple)) and len(item) >= 3:
                    parsed.append(OcrLine(text=str(item[1]), confidence=float(item[2])))
            return parsed
        return []

    def extract_lines(self, image_path: Path) -> list[OcrLine]:
        engines = self._ensure_loaded()
        img_arr = self._prepare_image_array(image_path)

        best_lines: list[OcrLine] = []
        best_score = -1.0
        succeeded = 0
        last_exc: Exception | None = None

        for lang_key, engine in engines:
            try:
                raw = engine(img_arr)
            except Exception as exc:
                last_exc = exc
                self._engine_errors[lang_key] = str(exc)
                if lang_key not in self._logged_runtime_errors:
                    self._logged_runtime_errors.add(lang_key)
                    logger.warning(
                        "OCR engine '%s' raised during recognition (continuing with other engines): %s",
                        lang_key,
                        exc,
                    )
                continue
            succeeded += 1
            lines = self._parse_rapidocr_output(raw)
            if not lines:
                continue
            avg_conf = sum(ln.confidence for ln in lines) / len(lines)
            # Prefer the script engine with higher mean confidence (weighted slightly by coverage)
            score = avg_conf * (1.0 + min(len(lines), 10) * 0.01)
            if score > best_score:
                best_score = score
                best_lines = lines

        if succeeded == 0 and last_exc is not None:
            raise last_exc
        return best_lines


def run_ocr_on_image(
    image_path: Path,
    *,
    backend: OcrBackend,
    min_confidence: float = 0.65,
    max_chars: int = 1500,
    auto_tag: bool = True,
    width: int = 0,
    height: int = 0,
) -> OcrResult:
    """Run OCR via `backend`, clean text, and optionally derive clean category tags."""
    raw_lines = backend.extract_lines(image_path)
    text, mean_conf = clean_ocr_lines(
        raw_lines,
        min_confidence=min_confidence,
        max_chars=max_chars,
    )
    tags: list[str] = []
    if auto_tag and text:
        tags = classify_ocr_tags(
            text=text,
            lines=raw_lines,
            mean_confidence=mean_conf,
            filename=image_path.name,
            width=width,
            height=height,
        )
    return OcrResult(
        text=text,
        lines=raw_lines,
        mean_confidence=mean_conf,
        tags=tags,
        engine=backend.engine_name,
    )


def read_existing_description(media_path: Path, *, exiftool_path: str = "exiftool") -> str:
    """Read an existing photo's XMP/EXIF description so OCR text can be appended safely."""
    if exiftool_available(exiftool_path):
        try:
            proc = subprocess.run(
                [
                    exiftool_path,
                    "-j",
                    "-charset",
                    "filename=utf8",
                    "-XMP-dc:Description",
                    "-EXIF:ImageDescription",
                    str(media_path),
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                payload = json.loads(proc.stdout)
                if isinstance(payload, list) and payload:
                    rec = payload[0]
                    for key in ("Description", "ImageDescription"):
                        val = rec.get(key)
                        if isinstance(val, str) and val.strip():
                            return val.strip()
        except Exception as exc:
            logger.debug("ExifTool description read failed for %s: %s", media_path.name, exc)

    if media_path.suffix.lower() in {".jpg", ".jpeg"}:
        try:
            import piexif
            from piexif import helper as piexif_helper

            exif_dict = piexif.load(str(media_path))
            raw_desc = exif_dict.get("0th", {}).get(piexif.ImageIFD.ImageDescription)
            if isinstance(raw_desc, bytes) and raw_desc.strip():
                return raw_desc.decode("utf-8", errors="ignore").strip("\x00 ").strip()
            raw_comment = exif_dict.get("Exif", {}).get(piexif.ExifIFD.UserComment)
            if isinstance(raw_comment, bytes) and raw_comment:
                return str(piexif_helper.UserComment.load(raw_comment)).strip()
        except Exception:
            pass
    return ""


def write_ocr_metadata_to_file(
    media_path: Path,
    *,
    ocr_text: str,
    tags: list[str],
    exiftool_path: str = "exiftool",
) -> tuple[str, str]:
    """Write OCR description & category tags to EXIF/XMP while preserving original mtime.

    Raises PermissionError when the file or parent directory is read-only so callers can
    fall back cleanly to the Synology Photos API.
    Returns (merged_description, method) where method is 'exiftool' or 'piexif'.
    """
    if not media_path.is_file():
        raise FileNotFoundError(f"Media file not found: {media_path}")
    if not os.access(media_path, os.W_OK) or not os.access(media_path.parent, os.W_OK):
        raise PermissionError(f"Media file or directory is read-only: {media_path}")

    orig_stat = media_path.stat()
    orig_times_ns = (orig_stat.st_atime_ns, orig_stat.st_mtime_ns)

    existing_desc = read_existing_description(media_path, exiftool_path=exiftool_path)
    merged_desc = merge_ocr_description(existing_desc, ocr_text)

    if exiftool_available(exiftool_path):
        args: list[str] = [
            exiftool_path,
            "-overwrite_original",
            "-ignoreMinorErrors",
            "-q",
            "-q",
            "-charset",
            "filename=utf8",
            "-charset",
            "exif=utf8",
        ]
        if merged_desc:
            args.append(f"-XMP-dc:Description={merged_desc}")
            try:
                merged_desc.encode("ascii")
                args.append(f"-EXIF:ImageDescription={merged_desc}")
            except UnicodeEncodeError:
                pass
        for tag in dict.fromkeys(t.strip() for t in tags if t.strip()):
            args.append(f"-XMP-dc:Subject-={tag}")
            args.append(f"-XMP-dc:Subject+={tag}")
            args.append(f"-IPTC:Keywords-={tag}")
            args.append(f"-IPTC:Keywords+={tag}")
        args.append(str(media_path))

        proc = subprocess.run(args, capture_output=True, text=True, timeout=60, check=False)
        os.utime(media_path, ns=orig_times_ns)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            if "permission denied" in err.lower() or "error opening" in err.lower():
                raise PermissionError(err)
            raise RuntimeError(f"ExifTool returned {proc.returncode}: {err}")
        return merged_desc, "exiftool"

    # Pure-Python JPEG fallback via piexif when ExifTool isn't installed
    if media_path.suffix.lower() not in {".jpg", ".jpeg"}:
        raise RuntimeError(f"ExifTool unavailable for non-JPEG file: {media_path.name}")

    import piexif
    from piexif import helper as piexif_helper

    exif_dict = piexif.load(str(media_path))
    if merged_desc:
        try:
            exif_dict["0th"][piexif.ImageIFD.ImageDescription] = merged_desc.encode("ascii")
        except UnicodeEncodeError:
            exif_dict["Exif"][piexif.ExifIFD.UserComment] = piexif_helper.UserComment.dump(
                merged_desc, encoding="unicode"
            )
    exif_bytes = piexif.dump(exif_dict)
    piexif.insert(exif_bytes, str(media_path))
    os.utime(media_path, ns=orig_times_ns)
    return merged_desc, "piexif"
