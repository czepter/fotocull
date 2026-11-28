"""Bild- und Textvektoren: SigLIP 2 so400m NaFlex.

Modell und Normierung nach Facets ``utils/siglip.py`` und ``models/tagger.py``
(MIT, Copyright (c) 2026 Nicolas Coevoet, https://github.com/ncoevoet/facet):
Bildvektoren aus ``get_image_features``, L2-normiert; Text mit fester Laenge 64
aufgefuellt, weil dynamisches Auffuellen die Aehnlichkeiten zu Rauschen macht.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from . import weights
from .base import Pass, open_rgb, set_torch_dirs
from .device import Device, clear_cache, pick

MODEL = "google/siglip2-so400m-patch16-naflex"
TEXT_LENGTH = 64

# Das Textmodell bleibt nach dem ersten Aufruf geladen (Abschnitt 6): die Suche
# soll nicht je Anfrage vier Gigabyte lesen. Der Bilddurchgang teilt sich den
# Eintrag, damit nie zwei Kopien im Speicher liegen.
_loaded: dict = {}


def _features(out):
    """Neuere transformers geben ein Objekt mit ``pooler_output`` zurueck, aeltere den Tensor."""
    import torch

    if isinstance(out, torch.Tensor):
        return out
    if getattr(out, "pooler_output", None) is not None:
        return out.pooler_output
    raise RuntimeError(f"SigLIP: unbekannte Ausgabe {type(out).__name__}")


def _acquire(device: Device, models_dir: Path):
    if _loaded.get("device") == device.torch and _loaded.get("model") is not None:
        return _loaded["model"], _loaded["processor"]
    release()
    set_torch_dirs(models_dir)
    import torch
    from transformers import AutoModel, AutoProcessor

    cache = str(models_dir / "huggingface" / "hub")
    kwargs = {"cache_dir": cache}
    if device.torch == "cuda":
        kwargs["dtype"] = torch.float16       # sonst liegt kurz die float32-Kopie auf der Karte
    model = AutoModel.from_pretrained(MODEL, **kwargs).to(device.torch).eval()
    processor = AutoProcessor.from_pretrained(MODEL, cache_dir=cache)
    _loaded.update(device=device.torch, model=model, processor=processor)
    return model, processor


def release() -> None:
    """Das geladene Modell freigeben."""
    dev = _loaded.get("device")
    _loaded.clear()
    if dev:
        clear_cache(dev)


def encode_text(texts: list[str], models_dir: Path | None = None,
                device: Device | None = None) -> np.ndarray:
    """Textvektoren (n, 1152), float32, L2-normiert, im Raum der Bildvektoren."""
    import torch

    device = device or pick()
    model, processor = _acquire(device, models_dir or weights.models_dir())
    # SigLIP 2 wurde mit kleingeschriebenem Text trainiert.
    inputs = processor(text=[t.lower() for t in texts], padding="max_length",
                       max_length=TEXT_LENGTH, truncation=True, return_tensors="pt")
    inputs = {k: v.to(device.torch) for k, v in inputs.items()}
    with torch.no_grad():
        feats = _features(model.get_text_features(**inputs)).float()
    feats = torch.nn.functional.normalize(feats, dim=-1)
    return feats.cpu().numpy().astype(np.float32)


class Embedding(Pass):
    name = "embedding"
    licence = "Apache-2.0 (SigLIP 2)"
    model_id = "siglip2-so400m-patch16-naflex"
    source = f"Hugging Face {MODEL}"
    size = "rund 4,5 GB"
    columns = ()                      # der Vektor geht in die Tabelle embedding
    packages = (("transformers", "transformers"), ("torch", "torch"))
    batch = 8

    def __init__(self, models_dir: Path | None = None, options: dict | None = None):
        super().__init__(models_dir, options)
        self.device: Device | None = None

    def cached(self) -> bool:
        return (self.models_dir / "huggingface" / "hub"
                / "models--google--siglip2-so400m-patch16-naflex").is_dir()

    def load(self, device: Device) -> None:
        self.device = device
        _acquire(device, self.models_dir)

    def run(self, images: list[Path]) -> list[dict | None]:
        import torch

        model, processor = _acquire(self.device, self.models_dir)
        inputs = processor(images=[open_rgb(p) for p in images], return_tensors="pt")
        inputs = {k: v.to(self.device.torch) for k, v in inputs.items()}
        if self.device.torch == "cuda":
            inputs["pixel_values"] = inputs["pixel_values"].half()
        with torch.no_grad():
            feats = _features(model.get_image_features(**inputs)).float()
        vectors = torch.nn.functional.normalize(feats, dim=-1).cpu().numpy()
        return [{"vector": v} for v in vectors]

    def unload(self) -> None:
        release()
