"""Motivmaske: BiRefNet_dynamic. Daraus Motivschaerfe und Motivanteil.

Aufbau nach Facets ``models/saliency_scorer.py`` (MIT, Copyright (c) 2026 Nicolas
Coevoet, https://github.com/ncoevoet/facet): BiRefNet_dynamic ueber transformers
mit ``trust_remote_code``, 1024 px, Maskenschwelle 0,3. Facet rechnet auf CUDA
und MPS in float16, wie der Checkpoint gespeichert ist; auf der CPU in float32,
weil die CPU-Kerne fuer float16 einen Weg ohne Vektorisierung nehmen (Facet
misst 50 s statt 1 s fuer ein 256-px-Bild).
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from .base import Pass, hf_cached, offline_guard, open_rgb, set_torch_dirs
from .device import Device, clear_cache

MODEL = "ZhengPeng7/BiRefNet_dynamic"
RESOLUTION = 1024        # Vorgabe; measure.saliency_px ueberschreibt
MASK_THRESHOLD = 0.3
MIN_SUBJECT_PIXELS = 50


class Saliency(Pass):
    name = "saliency"
    licence = "MIT (BiRefNet)"

    source = f"Hugging Face {MODEL} (Quellcode des Modells wird mitgeladen)"
    size = "rund 900 MB; auf der CPU rund 15 s je Bild bei 1024 px, 512 ist der Ausweg"
    size_mb = 900
    columns = ("subject_sharpness", "subject_ratio")
    packages = (("transformers", "transformers"), ("torch", "torch"),
                ("torchvision", "torchvision"), ("cv2", "opencv-python-headless"),
                ("timm", "timm"), ("einops", "einops"), ("kornia", "kornia"))
    batch = 2

    @property
    def px(self) -> int:
        return int(self.options.get("saliency_px") or RESOLUTION)

    @property
    def model_id(self) -> str:  # type: ignore[override]
        # Die Aufloesung ist Teil der Kennung: andere Eingabegroesse, andere Maske.
        return f"birefnet-dynamic@{self.px}"

    def __init__(self, models_dir: Path | None = None, options: dict | None = None):
        super().__init__(models_dir, options)
        self.model = None
        self.device: Device | None = None

    def _hub(self) -> Path:
        return self.models_dir / "huggingface" / "hub"

    def cached(self) -> bool:
        return hf_cached(self.models_dir, MODEL,
                         ("config.json", "birefnet.py", "*.safetensors"))

    def load(self, device: Device) -> None:
        set_torch_dirs(self.models_dir)
        from transformers import AutoModelForImageSegmentation

        self.device = device
        # Der Quellcode des Netzes liegt im Modell-Repository, nicht in transformers.
        with offline_guard(self._offline):
            self.model = AutoModelForImageSegmentation.from_pretrained(
                MODEL, trust_remote_code=True, cache_dir=str(self._hub()),
                local_files_only=self._offline)
        if device.torch not in ("cuda", "mps"):
            self.model = self.model.float()
        self.model.to(device.torch).eval()

    def run(self, images: list[Path]) -> list[dict | None]:
        import cv2
        import torch
        from torchvision import transforms as T

        prep = T.Compose([T.Resize((self.px, self.px)), T.ToTensor(),
                          T.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225])])
        pils = [open_rgb(p) for p in images]
        batch = torch.stack([prep(im) for im in pils]).to(
            self.device.torch, dtype=next(self.model.parameters()).dtype)
        with torch.no_grad():
            preds = self.model(batch)[-1].sigmoid().float().cpu().numpy()

        out: list[dict | None] = []
        for pred, im in zip(preds, pils):
            w, h = im.size
            mask = (pred.squeeze() > MASK_THRESHOLD).astype(np.uint8) * 255
            mask = cv2.resize(mask, (w, h), interpolation=cv2.INTER_LINEAR) > 128
            count = int(mask.sum())
            if count < MIN_SUBJECT_PIXELS:
                # Kein Motiv gefunden: der Anteil ist 0, die Schaerfe unbekannt.
                out.append({"subject_sharpness": None, "subject_ratio": 0.0})
                continue
            gray = cv2.cvtColor(np.asarray(im), cv2.COLOR_RGB2GRAY)
            lap = cv2.Laplacian(gray, cv2.CV_64F)
            out.append({"subject_sharpness": float(np.var(lap[mask])),
                        "subject_ratio": count / float(w * h)})
        return out

    def unload(self) -> None:
        self.model = None
        if self.device is not None:
            clear_cache(self.device)
