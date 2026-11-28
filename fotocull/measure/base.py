"""Die gemeinsame Schnittstelle der Durchgaenge (Design lokale Modelle, Stufe 1b)."""

from __future__ import annotations

import contextlib
import importlib.util
import os
from pathlib import Path

import numpy as np
from PIL import Image

from . import weights
from ..technical import laplacian_variance  # noqa: F401 - die Durchgaenge messen wie Stufe 1
from .device import Device


class Pass:
    """Ein Durchgang: ein Modell, ein paar Spalten in ``measure``.

    ``run`` bekommt Preview-Pfade und liefert je Pfad ein Dict mit Spalten aus
    ``columns`` (``None`` fuer ein Bild, das nicht ging). Ein Durchgang ohne
    Treffer ist trotzdem ein Messwert: ``faces = 0`` ist keine Luecke.
    """

    name: str = ""
    licence: str = ""
    model_id: str = ""               # steht in measure.passes; neues Modell = neu messen
    source: str = ""                 # woher die Gewichte kommen, fuer `fotocull models`
    size: str = ""
    size_mb: int = 0                 # grobe Groesse der Gewichte, fuer Platzpruefung und Fortschritt
    columns: tuple[str, ...] = ()
    optional: bool = False           # nicht bei den Durchgaengen einer Arbeitsweise, nur auf Wunsch
    # (Importname, pip-Name). find_spec laedt das Paket nicht.
    packages: tuple[tuple[str, str], ...] = ()
    batch: int = 4

    def __init__(self, models_dir: Path | None = None, options: dict | None = None):
        self.models_dir = models_dir or weights.models_dir()
        # Der Abschnitt [measure] der Konfiguration, soweit ein Durchgang ihn liest.
        self.options = options or {}

    # Netz gibt es nur im ausdruecklichen Herunterladen (``fetch``): jedes andere Laden liest
    # den Cache und nichts sonst. Ein bewegter ``main``-Zweig laedt so nie still neue Dateien.
    _net = False

    @property
    def _offline(self) -> bool:
        return bool(self.options.get("offline")) or not self._net

    def missing(self) -> list[str]:
        out = []
        for module, pip_name in self.packages:
            try:
                found = importlib.util.find_spec(module) is not None
            except (ImportError, ValueError):
                found = False
            if not found:
                out.append(pip_name)
        return out

    def cached(self) -> bool:
        """Liegen die Gewichte schon da? Ohne Netz und ohne das Modell zu laden."""
        return True

    def load(self, device: Device) -> None:
        raise NotImplementedError

    def run(self, images: list[Path]) -> list[dict | None]:
        raise NotImplementedError

    def unload(self) -> None:
        pass

    def fetch(self, device: Device) -> None:
        """Gewichte vorab holen: laden und gleich wieder freigeben."""
        self._net = not self.options.get("offline")
        try:
            self.load(device)
        finally:
            self._net = False
        self.unload()


def open_rgb(path: Path) -> Image.Image:
    image = Image.open(path)
    image.load()
    return image.convert("RGB")


def set_torch_dirs(models_dir: Path) -> None:
    """Hugging Face und torch.hub unter ``models_dir`` ablegen, nicht in ``~/.cache``.
    Der Nutzer behaelt mit einem eigenen ``HF_HOME`` das letzte Wort."""
    import os

    os.environ.setdefault("HF_HOME", str(models_dir / "huggingface"))
    try:
        import torch.hub

        torch.hub.set_dir(str(models_dir / "torch"))
    except ImportError:
        pass


def hf_cached(models_dir: Path, repo: str, files: tuple[str, ...]) -> bool:
    """Liegt ein Snapshot von ``repo`` im Hugging-Face-Cache unter ``models_dir``
    mit allen ``files`` (Muster, je eines muss passen)? Der Ordner allein sagt
    nichts: ein abgebrochener Download legt ihn an, bevor die Gewichte da sind."""
    snaps = models_dir / "huggingface" / "hub" / f"models--{repo.replace('/', '--')}" / "snapshots"
    if not snaps.is_dir():
        return False
    return any(all(any(snap.glob(pattern)) for pattern in files) for snap in snaps.iterdir())


@contextlib.contextmanager
def offline_guard(offline: bool):
    """Waehrend ``offline`` keine Netzzugriffe von Hugging Face. Die Umgebungs-
    variablen allein genuegen nicht, wenn ``huggingface_hub`` schon importiert ist:
    es liest sie beim Import in eine Konstante, die hier mit umgestellt wird."""
    if not offline:
        yield
        return
    keys = ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")
    before = {k: os.environ.get(k) for k in keys}
    os.environ.update(dict.fromkeys(keys, "1"))
    # torch.hub (pyiqa, SAMP-Net, facexlib) kennt die Umgebungsvariablen nicht: sein Download
    # wird solange gesperrt. Fehlt eine Datei, ist das ein klarer Fehler statt eines Zugriffs.
    patched: list[tuple[object, str, object]] = []

    def _no_net(*_a, **_k):
        raise ConnectionError("Offline: Gewichte werden nur beim Installieren geladen")

    import sys
    for modname in ("torch.hub", "pyiqa.utils.download_util"):
        mod = sys.modules.get(modname)
        if mod is not None and hasattr(mod, "download_url_to_file"):
            patched.append((mod, "download_url_to_file", mod.download_url_to_file))
            mod.download_url_to_file = _no_net
    consts = None
    try:
        import huggingface_hub.constants as consts  # type: ignore[no-redef]
        was = consts.HF_HUB_OFFLINE
        consts.HF_HUB_OFFLINE = True
    except ImportError:
        pass
    try:
        yield
    finally:
        for mod, attr, orig in patched:
            setattr(mod, attr, orig)
        for k, v in before.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        if consts is not None:
            consts.HF_HUB_OFFLINE = was
