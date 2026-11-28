"""Die gemeinsame Schnittstelle der Durchgaenge (Design lokale Modelle, Stufe 1b)."""

from __future__ import annotations

import contextlib
import importlib.util
import os
import sys
import threading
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

    @classmethod
    def unsupported(cls) -> str:
        """Warum dieser Durchgang auf diesem System gar nicht laufen kann (deutscher Text
        fuer die Oberflaeche), sonst ``""``. Anders als ``missing`` hilft hier keine Installation."""
        return ""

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
        if self.options.get("offline"):
            self.load(device)                # --offline: auch das Herunterladen bleibt lokal
        else:
            with network_window():
                self._net = True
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
    # huggingface_hub liest HF_HOME beim Import in Konstanten: war es schon importiert (eine
    # Suche, ein Waechter), wuerden die Gewichte sonst in ~/.cache/huggingface gesucht.
    hf = sys.modules.get("huggingface_hub.constants")
    if hf is not None and os.environ.get("HF_HOME") == str(models_dir / "huggingface"):
        home = os.environ["HF_HOME"]
        hf.HF_HOME = home
        hf.HF_HUB_CACHE = hf.HUGGINGFACE_HUB_CACHE = os.path.join(home, "hub")
        hf.HF_ASSETS_CACHE = os.path.join(home, "assets")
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


# ---------------------------------------------------------------------------- Netz sperren
# Zustand des ganzen Prozesses, darum unter einem Schloss. Ein Waechter (``offline_guard``) ist
# gezaehlt: der erste Eintritt setzt die Sperre und merkt sich die urspruenglichen Werte, der
# letzte Austritt stellt sie her, gleich in welcher Reihenfolge die Waechter enden. Ein
# ausdrueckliches Herunterladen (``network_window``) laeuft nie zugleich mit einem Waechter:
# wer laedt, wartet auf die lokalen Ladevorgaenge, und sie warten auf ihn (die Suche wartet
# also, solange ein Download laeuft). Lock-Reihenfolge: erst das Schloss des Modells
# (``embedding._lock``), dann dieses.
_cv = threading.Condition()
_depth = 0
_net_busy = False
_saved: dict = {}
_ENV_KEYS = ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")


def offline_active() -> bool:
    return _depth > 0


def _no_net() -> ConnectionError:
    return ConnectionError("Offline: Gewichte werden nur beim Installieren geladen")


def _gate_hub(orig):
    """Ein Downloader, der sich waehrend der Sperre weigert. Er bleibt eingebaut und prueft bei
    jedem Aufruf: ein Modul, das ihn waehrend der Sperre importiert, behaelt nie eine tote Fassung."""
    if getattr(orig, "_fotocull_gate", False):
        return orig

    def gated(*args, **kwargs):
        if _depth > 0:
            raise _no_net()
        return orig(*args, **kwargs)

    gated._fotocull_gate = True            # type: ignore[attr-defined]
    return gated


def _gate_clip(orig):
    """Der CLIP-Download von pyiqa (urllib, nicht torch.hub): eine vorhandene, passende Datei
    gilt, sonst gibt es waehrend der Sperre keinen Zugriff."""
    if getattr(orig, "_fotocull_gate", False):
        return orig
    import hashlib

    def gated(url, root, *args, **kwargs):
        if _depth > 0:
            target = os.path.join(root, os.path.basename(url))
            if os.path.isfile(target):
                with open(target, "rb") as fh:
                    if hashlib.sha256(fh.read()).hexdigest() == url.split("/")[-2]:
                        return target
            raise _no_net()
        return orig(url, root, *args, **kwargs)

    gated._fotocull_gate = True            # type: ignore[attr-defined]
    return gated


def _install_hooks() -> None:
    """Die Downloader einmal einbauen: torch.hub, was pyiqa und facexlib daraus gebunden haben,
    und den CLIP-Download. Module, die noch nicht importiert sind, bekommen beim Import die
    gesperrte Fassung von torch.hub."""
    import importlib

    for modname, attr, gate in (("torch.hub", "download_url_to_file", _gate_hub),
                                ("pyiqa.utils.download_util", "download_url_to_file", _gate_hub),
                                ("facexlib.utils.misc", "download_url_to_file", _gate_hub),
                                ("pyiqa.archs.clip_model", "_download", _gate_clip),
                                ("pyiqa.archs.afineclip_model", "_download", _gate_clip)):
        top = modname.split(".")[0]
        if top not in sys.modules:
            continue
        try:
            mod = importlib.import_module(modname)
        except ImportError:
            continue
        if hasattr(mod, attr):
            setattr(mod, attr, gate(getattr(mod, attr)))


def _apply() -> None:
    _saved["env"] = {k: os.environ.get(k) for k in _ENV_KEYS}
    os.environ.update(dict.fromkeys(_ENV_KEYS, "1"))
    try:
        import huggingface_hub.constants as consts
        _saved["const"] = consts.HF_HUB_OFFLINE
        consts.HF_HUB_OFFLINE = True
    except ImportError:
        _saved.pop("const", None)
    _install_hooks()


def _restore() -> None:
    for k, v in _saved.get("env", {}).items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    if "const" in _saved:
        import huggingface_hub.constants as consts
        consts.HF_HUB_OFFLINE = _saved["const"]
    _saved.clear()


@contextlib.contextmanager
def offline_guard(offline: bool):
    """Waehrend ``offline`` kein Netzzugriff beim Laden von Gewichten (Hugging Face,
    torch.hub, facexlib, CLIP). Gezaehlt und unter einem Schloss, siehe oben."""
    global _depth
    if not offline:
        yield
        return
    with _cv:
        while _net_busy:
            _cv.wait()
        if _depth == 0:
            _apply()
        _depth += 1
    try:
        yield
    finally:
        with _cv:
            _depth -= 1
            if _depth == 0:
                _restore()
                _cv.notify_all()


@contextlib.contextmanager
def network_window():
    """Das ausdrueckliche Herunterladen: wartet, bis kein Waechter mehr aktiv ist, und haelt
    neue Waechter solange auf."""
    global _net_busy
    with _cv:
        while _depth > 0 or _net_busy:
            _cv.wait()
        _net_busy = True
    try:
        yield
    finally:
        with _cv:
            _net_busy = False
            _cv.notify_all()
