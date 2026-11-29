"""Gemeinsamer Unterbau der drei pyiqa-Durchgaenge.

Nach Facets ``models/pyiqa_scorer.py`` (MIT, Copyright (c) 2026 Nicolas Coevoet,
https://github.com/ncoevoet/facet): dieselben pyiqa-Kennungen, dieselbe
Begrenzung auf 1024 px an der langen Kante, dieselbe Aufteilung in Modelle, die
gestapelt werden duerfen, und solche, die einzeln laufen muessen.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image

from .base import Pass, offline_guard, open_rgb, set_torch_dirs
from .device import Device, clear_cache

# pyiqa-Modelle sind auf <= 1024 px trainiert; mehr kostet nur Speicher.
MAX_EDGE = 1024
# Antworten des Modells, keine Fehler: das Gesichtsmodell findet kein Gesicht,
# LIQE verlangt 224 px an der kurzen Kante. Wie bei Facet am Text erkannt.
EXPECTED_SKIPS = ("No face detected", "Short side is less than")


def _bound(image: Image.Image) -> Image.Image:
    w, h = image.size
    long_edge = max(w, h)
    if long_edge <= MAX_EDGE:
        return image
    scale = MAX_EDGE / long_edge
    return image.resize((int(w * scale), int(h * scale)), Image.Resampling.LANCZOS)


def _numpy_shim() -> None:
    """imgaug (Abhaengigkeit von pyiqa) liest np.sctypes, das NumPy 2 entfernt hat."""
    if not hasattr(np, "sctypes"):
        np.sctypes = {
            "float": [np.float16, np.float32, np.float64],
            "int": [np.int8, np.int16, np.int32, np.int64],
            "uint": [np.uint8, np.uint16, np.uint32, np.uint64],
            "complex": [np.complex64, np.complex128],
            "others": [bool, object, bytes, str, np.void],
        }


class PyIQAPass(Pass):
    pyiqa_id = ""
    weight_files: tuple[tuple[str, str], ...] = ()    # (Ordner unter models_dir, Muster)
    column = ""
    low = 0.0
    high = 1.0
    # Stapeln nur, wo jedes Bild im Stapel unabhaengig bleibt. Das
    # Gesichtsmodell verlangt Stapelgroesse 1, LIQE gibt je Bild eine Verteilung aus.
    batchable = False
    packages = (("pyiqa", "pyiqa"), ("torch", "torch"))

    def __init__(self, models_dir: Path | None = None, options: dict | None = None):
        super().__init__(models_dir, options)
        self.metric = None
        self.device: Device | None = None

    @property
    def columns(self) -> tuple[str, ...]:  # type: ignore[override]
        return (self.column,)

    @property
    def model_id(self) -> str:  # type: ignore[override]
        return f"pyiqa-{self.pyiqa_id}"

    def cached(self) -> bool:
        # pyiqa benennt die Datei nach der Architektur, nicht nach der Kennung
        # (topiq_iaa liegt als cfanet_iaa_ava_*.pth da), deshalb je Durchgang
        # Muster, auch fuer die Huelldateien (Backbone, Gesichtsdetektor), die
        # pyiqa beim ersten Lauf nachlaedt.
        return all(any((self.models_dir / folder).glob(pattern))
                   for folder, pattern in self.weight_files)

    def load(self, device: Device) -> None:
        set_torch_dirs(self.models_dir)
        _numpy_shim()
        import pyiqa
        import torch

        self.device = device
        with offline_guard(self._offline):
            self.metric = pyiqa.create_metric(self.pyiqa_id, device=torch.device(device.torch))

    def _tensor(self, path: Path):
        import torch

        arr = np.asarray(_bound(open_rgb(path)), dtype=np.float32) / 255.0
        return torch.from_numpy(arr).permute(2, 0, 1).unsqueeze(0).to(self.device.torch)

    def _clip(self, raw) -> float:
        value = float(raw.item() if hasattr(raw, "item") else raw)
        return max(self.low, min(self.high, value))

    def _one(self, tensor) -> dict:
        import torch

        try:
            with torch.no_grad():
                return {self.column: self._clip(self.metric(tensor))}
        except Exception as exc:                          # noqa: BLE001
            if any(known in str(exc) for known in EXPECTED_SKIPS):
                return {self.column: None}
            raise

    def run(self, images: list[Path]) -> list[dict | None]:
        import torch

        tensors = [self._tensor(p) for p in images]
        out: list[dict | None] = [None] * len(images)
        if not self.batchable or len(images) == 1:
            return [self._one(t) for t in tensors]
        groups: dict[tuple, list[int]] = {}
        for i, t in enumerate(tensors):
            groups.setdefault(tuple(t.shape[2:]), []).append(i)
        for idxs in groups.values():
            with torch.no_grad():
                raw = self.metric(torch.cat([tensors[i] for i in idxs], dim=0))
            flat = raw.detach().cpu().flatten().tolist()
            if len(flat) != len(idxs):
                raise ValueError(f"Stapel gab {len(flat)} Werte fuer {len(idxs)} Bilder")
            for i, value in zip(idxs, flat):
                out[i] = {self.column: self._clip(value)}
        return out

    def unload(self) -> None:
        if self.metric is not None and hasattr(self.metric, "cpu"):
            self.metric.cpu()
        self.metric = None
        if self.device is not None:
            clear_cache(self.device)
