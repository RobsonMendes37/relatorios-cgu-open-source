"""OCR Engine for Scanned Pages (Tesseract + Gemini Flash Fallback)."""

import os
import shutil
import subprocess
from typing import Tuple, Optional
from PIL import Image
import io

from ..config import GEMINI_API_KEY


def is_scanned_page(char_count: int, image_count: int) -> bool:
    """Detects if a page is scanned (< 45 characters and contains at least 1 image)."""
    return char_count < 45 and image_count > 0


def perform_ocr_on_image(image_bytes: bytes) -> Tuple[str, str]:
    """
    Performs OCR on image bytes.
    Tries Tesseract if installed, otherwise Gemini Vision if API key is present.
    Returns: (extracted_text, ocr_source)
    """
    # 1. Try local tesseract binary if available
    tesseract_bin = shutil.which("tesseract")
    if tesseract_bin:
        try:
            proc = subprocess.run(
                [tesseract_bin, "stdin", "stdout", "-l", "por+eng"],
                input=image_bytes,
                capture_output=True,
                check=True,
                timeout=30,
            )
            text = proc.stdout.decode("utf-8", errors="ignore").strip()
            if text:
                return text, "TESSERACT"
        except Exception:
            pass

    # 2. Try Gemini Flash Vision if GEMINI_API_KEY is available
    if GEMINI_API_KEY:
        try:
            # We can invoke Gemini Vision via google.genai or REST
            # Graceful attempt
            text = _call_gemini_vision_ocr(image_bytes)
            if text:
                return text, "GEMINI_VISION"
        except Exception:
            pass

    return "", "NONE"


def _call_gemini_vision_ocr(image_bytes: bytes) -> str:
    """Sends page image to Gemini 2.5 Flash for multimodal OCR."""
    import base64
    import requests

    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
    b64_img = base64.b64encode(image_bytes).decode("utf-8")

    payload = {
        "contents": [
            {
                "parts": [
                    {
                        "text": "Transcreva todo o texto contido nesta imagem oficial da CGU com fidelidade absoluta, incluindo tabelas e números.",
                    },
                    {
                        "inline_data": {
                            "mime_type": "image/png",
                            "data": b64_img,
                        }
                    },
                ]
            }
        ]
    }
    resp = requests.post(url, json=payload, timeout=40)
    if resp.status_code == 200:
        data = resp.json()
        candidates = data.get("candidates", [])
        if candidates:
            parts = candidates[0].get("content", {}).get("parts", [])
            return " ".join(p.get("text", "") for p in parts).strip()
    return ""
