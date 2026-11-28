"""Bild- und Textvektoren: SigLIP 2 so400m NaFlex.

Modell und Normierung nach Facets ``utils/siglip.py`` und ``models/tagger.py``
(MIT, Copyright (c) 2026 Nicolas Coevoet, https://github.com/ncoevoet/facet):
Bildvektoren aus ``get_image_features``, L2-normiert; Text mit fester Laenge 64
aufgefuellt, weil dynamisches Auffuellen die Aehnlichkeiten zu Rauschen macht.
"""

from __future__ import annotations

from pathlib import Path

import threading

import numpy as np

from . import weights
from .base import Pass, hf_cached, offline_guard, open_rgb, set_torch_dirs
from .device import Device, clear_cache, pick

MODEL = "google/siglip2-so400m-patch16-naflex"
TEXT_LENGTH = 64

# Das Textmodell bleibt nach dem ersten Aufruf geladen (Abschnitt 6): die Suche
# soll nicht je Anfrage vier Gigabyte lesen. Der Bilddurchgang teilt sich den
# Eintrag, damit nie zwei Kopien im Speicher liegen.
_loaded: dict = {}

# Ein Schloss fuer Laden, Rechnen und Freigeben. Die Suche laeuft im Thread-Pool
# des Servers, der Bilddurchgang in einem Job-Thread: ohne das liesse ``release``
# das Modell unter einer laufenden Suche verschwinden, und zwei Threads koennten
# es gleichzeitig laden. Reentrant, weil ``encode_text`` und ``run`` ``_acquire``
# unter dem Schloss rufen.
_lock = threading.RLock()


def _features(out):
    """Neuere transformers geben ein Objekt mit ``pooler_output`` zurueck, aeltere den Tensor."""
    import torch

    if isinstance(out, torch.Tensor):
        return out
    if getattr(out, "pooler_output", None) is not None:
        return out.pooler_output
    raise RuntimeError(f"SigLIP: unbekannte Ausgabe {type(out).__name__}")


def _torch_compat(torch) -> None:
    """torch 2.2 (der letzte Stand fuer Intel-Macs, siehe requirements-lokal-macos-x86_64.txt)
    kennt ``torch.compiler.is_compiling`` noch nicht; der schnelle Bildprozessor von
    transformers 4.5x ruft es beim Skalieren. Ausserhalb von torch.compile ist die Antwort
    immer falsch."""
    compiler = getattr(torch, "compiler", None)
    if compiler is not None and not hasattr(compiler, "is_compiling"):
        compiler.is_compiling = lambda: False


def _acquire(device: Device, models_dir: Path, offline: bool = False):
    with _lock:
        return _acquire_locked(device, models_dir, offline)


def _acquire_locked(device: Device, models_dir: Path, offline: bool):
    if _loaded.get("device") == device.torch and _loaded.get("model") is not None:
        return _loaded["model"], _loaded["processor"]
    release()
    set_torch_dirs(models_dir)
    import torch
    from transformers import AutoModel, AutoProcessor

    _torch_compat(torch)
    cache = str(models_dir / "huggingface" / "hub")
    kwargs = {"cache_dir": cache}
    if device.torch == "cuda":
        kwargs["dtype"] = torch.float16       # sonst liegt kurz die float32-Kopie auf der Karte
    kwargs["local_files_only"] = bool(offline)
    with offline_guard(offline):
        model = AutoModel.from_pretrained(MODEL, **kwargs).to(device.torch).eval()
        processor = AutoProcessor.from_pretrained(MODEL, cache_dir=cache, local_files_only=bool(offline))
    _loaded.update(device=device.torch, model=model, processor=processor)
    return model, processor


def release() -> None:
    """Das geladene Modell freigeben. Wartet, bis eine laufende Suche oder Messung
    fertig ist. Der Bilddurchgang gibt es nach dem Lauf frei, auch wenn die Suche
    es gerade geladen hatte: die naechste Suche laedt es dann neu (einmalig,
    wenige Sekunden). So liegt nach einem Lauf kein Modell herum, das ein
    anderer Durchgang als Speicher braucht."""
    with _lock:
        dev = _loaded.get("device")
        _loaded.clear()
        if dev:
            clear_cache(dev)


def encode_text(texts: list[str], models_dir: Path | None = None,
                device: Device | None = None, offline: bool = False) -> np.ndarray:
    """Textvektoren (n, 1152), float32, L2-normiert, im Raum der Bildvektoren."""
    with _lock:
        # Textvektoren brauchen installierte Gewichte; geladen wird hier nie aus dem Netz.
        return _encode_text(texts, models_dir, device, True)


def encode_prompts(texts: list[str], models_dir: Path | None = None,
                   offline: bool = False) -> tuple[np.ndarray, float, float]:
    """Textvektoren wie ``encode_text``, dazu die zwei Zahlen der SigLIP-Kalibrierung:
    ``exp(logit_scale)`` und ``logit_bias``. Wahrscheinlichkeit eines Bild-Text-Paares:
    ``sigmoid(exp(logit_scale) * cosinus + logit_bias)``. Im Prozess und in der Laufzeit."""
    with _lock:
        from . import mode, remote

        if mode() == "runtime":
            vecs, scale, bias = remote.encode_prompts(
                [t.lower() for t in texts], models_dir or weights.models_dir(), True)
            return np.asarray(vecs, dtype=np.float32), scale, bias
        vecs = _encode_text(texts, models_dir, None, True)
        model = _loaded["model"]
        return vecs, float(model.logit_scale.exp().item()), float(model.logit_bias.item())


def _encode_text(texts, models_dir, device, offline) -> np.ndarray:
    from . import mode, remote

    if device is None and mode() == "runtime":
        # Die App hat keine Pakete: ein langlebiger Worker haelt SigLIP geladen.
        return np.asarray(remote.encode_text(
            [t.lower() for t in texts], models_dir or weights.models_dir(), True),
            dtype=np.float32)
    device = device or pick()
    model, processor = _acquire(device, models_dir or weights.models_dir(), offline)
    import torch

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
    size_mb = 4500
    columns = ()                      # der Vektor geht in die Tabelle embedding
    packages = (("transformers", "transformers"), ("torch", "torch"))
    batch = 8

    def __init__(self, models_dir: Path | None = None, options: dict | None = None):
        super().__init__(models_dir, options)
        self.device: Device | None = None

    def cached(self) -> bool:
        return hf_cached(self.models_dir, MODEL, ("config.json", "*.safetensors*", "tokenizer*"))

    def fetch(self, device: Device) -> None:
        # Lock-Reihenfolge wie die Suche: erst das Schloss des Modells, dann das Netzfenster.
        with _lock:
            super().fetch(device)

    def load(self, device: Device) -> None:
        self.device = device
        _acquire(device, self.models_dir, self._offline)

    def run(self, images: list[Path]) -> list[dict | None]:
        import torch

        with _lock:                # das Modell darf waehrend der Rechnung nicht freigegeben werden
            model, processor = _acquire(self.device, self.models_dir, self._offline)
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
