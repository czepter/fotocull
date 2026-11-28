"""Rueckfall fuer die DNG-Sidecars: ein verlustbehaftetes DNG ohne brauchbaren Preview
mit rawpy (LibRaw) zu einem JPEG rechnen. Nur dafuer: rohe Sensordaten eines vollen Raws
dekodiert fotocull nie (das Raw selbst wird nur vom Adobe DNG Converter gelesen).
Fehlt rawpy, bleibt es beim eingebetteten Preview des Raws.
"""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path

from PIL import Image

JPEG_QUALITY = 90


def importable() -> bool:
    return importlib.util.find_spec("rawpy") is not None


def to_jpeg(img: Image.Image, px: int) -> bytes:
    """Auf lange Kante ``px`` verkleinern (nie vergroessern) und als JPEG q90."""
    img = img.convert("RGB")
    img.thumbnail((px, px), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=JPEG_QUALITY)
    return buf.getvalue()


def render_dng(path: Path, px: int) -> bytes:
    """Ein (kleines, verlustbehaftetes) DNG in ein JPEG: Kameraweissabgleich, sRGB,
    Drehung aus der Datei."""
    import rawpy

    with rawpy.imread(str(path)) as raw:
        rgb = raw.postprocess(use_camera_wb=True, output_bps=8)
    return to_jpeg(Image.fromarray(rgb), px)
