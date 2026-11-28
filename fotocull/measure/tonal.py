"""Dynamikumfang und Kontrast. Kein Modell, nur numpy auf dem Preview."""

from __future__ import annotations

from pathlib import Path

import numpy as np

from .base import Pass, open_rgb
from .device import Device


class Tonal(Pass):
    name = "tonal"
    licence = "keine Gewichte"
    model_id = "numpy-1"
    size_mb = 0
    source = "numpy auf dem Preview"
    columns = ("dynamic_range", "contrast")
    batch = 16

    def load(self, device: Device) -> None:
        pass

    def run(self, images: list[Path]) -> list[dict | None]:
        out = []
        for path in images:
            gray = np.asarray(open_rgb(path).convert("L"), dtype=np.float32) / 255.0
            lo, hi = np.percentile(gray, (1, 99))
            out.append({
                # Spanne zwischen 1. und 99. Perzentil: ein einzelner heller
                # Pixel (Lampe, Reflex) soll sie nicht aufziehen.
                "dynamic_range": float(hi - lo),
                # Standardabweichung, auf 0..1 gestreckt: 0,5 waere schwarz/weiss je zur Haelfte.
                "contrast": float(min(1.0, gray.std() / 0.5)),
            })
        return out
