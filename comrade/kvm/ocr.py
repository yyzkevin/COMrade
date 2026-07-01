"""
ocr.py — local OCR of a KVM screen grab (Tesseract, no cloud).

The KVM gives *pixels*; for a text screen this turns them into text so the agent
gets a token-cheap transcript instead of a whole image — useful when the serial
COMrade agent (screen_read, perfect B800 text) isn't available, or the screen is
in a graphics/full-screen mode B800 can't read.

Needs the `tesseract` binary (e.g. `apt-get install tesseract-ocr`) plus the
`pytesseract` Python package. Console screens are light-on-dark, so we invert to
dark-on-light and upscale — Tesseract's happy zone. OCR is approximate (bitmap
fonts, inverse-video bars); prefer COMrade's serial `screen_read` for exact DOS
text when you have it.
"""
from __future__ import annotations

import io


def _mean_brightness(img) -> float:
    h = img.histogram()
    total = sum(h) or 1
    return sum(i * n for i, n in enumerate(h)) / total


def image_to_text(png_bytes: bytes, lang: str = "eng", psm: int = 6,
                  scale: int = 2, invert: str | bool = "auto") -> str:
    """OCR PNG bytes -> text. invert: True/False or 'auto' (invert when the image
    is mostly dark, i.e. a light-on-dark console)."""
    try:
        import pytesseract
        from PIL import Image, ImageOps
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "OCR needs pytesseract + Pillow (`pip install pytesseract Pillow`)"
        ) from exc

    img = Image.open(io.BytesIO(png_bytes)).convert("L")
    do_invert = invert is True or (invert == "auto" and _mean_brightness(img) < 128)
    if do_invert:
        img = ImageOps.invert(img)
    if scale and scale != 1:
        img = img.resize((img.width * scale, img.height * scale), Image.LANCZOS)
    try:
        return pytesseract.image_to_string(img, lang=lang, config=f"--psm {psm}")
    except pytesseract.TesseractNotFoundError as exc:
        raise RuntimeError(
            "the 'tesseract' binary was not found — install it "
            "(e.g. `apt-get install tesseract-ocr`, `brew install tesseract`)"
        ) from exc
