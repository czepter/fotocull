"""Stufe 1b - Messung mit lokalen Modellen (Design 2026-11-28).

Ein Modell nach dem anderen laeuft ueber alle Bilder, die es noch nicht kennt,
und wird danach entladen. Gemessen wird auf dem Preview im Cache, nie auf dem
Raw. Schwere Pakete (torch, pyiqa, insightface, transformers, cv2) werden erst
in ``load()`` der Durchgaenge importiert: ``import fotocull.measure`` geht ohne.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import platform
import sqlite3
import threading
from pathlib import Path
from typing import Callable

import numpy as np

from .. import lock, runtime
from ..db import cache_dir
from . import device as device_mod
from . import embedding, remote, weights
from .aesthetic import Aesthetic
from .base import Pass
from .composition import Composition
from .embedding import Embedding
from .face_iqa import FaceIQA
from .faces import Faces
from .quality import Quality
from .saliency import Saliency
from .tonal import Tonal
from .vlm_tags import VlmTags

# In dieser Reihenfolge laufen sie: das leichte Tonal zuerst, damit auch ein
# abgebrochener Lauf ohne Modelle schon etwas gemessen hat.
REGISTRY: dict[str, type[Pass]] = {c.name: c for c in (
    Tonal, Faces, FaceIQA, Saliency, Aesthetic, Quality, Composition, Embedding, VlmTags)}

# Durchgaenge je Arbeitsweise (Abschnitt 5). `tonal` kostet nichts und liefert
# Dynamikumfang und Kontrast, die die Landschaftswertung und das Portrait
# brauchen, deshalb steht es bei allen.
GENRE_PASSES: dict[str, tuple[str, ...]] = {
    "hochzeit": ("tonal", "faces", "face_iqa", "saliency", "aesthetic", "quality", "embedding"),
    "portrait": ("tonal", "faces", "face_iqa", "aesthetic", "quality", "composition", "embedding"),
    "landschaft": ("tonal", "saliency", "aesthetic", "quality", "composition", "embedding"),
}
DEFAULT_GENRE = "hochzeit"
# Was die Oberflaeche sagt, wenn etwas fehlt; die Kommandozeile darf den Befehl nennen.
INSTALL_HINT = "In den Einstellungen unter „Lokale Modelle“ installieren"
CLI_HINT = "fotocull models --download"


def passes_for(genre: str | None, cfg: dict | None = None) -> list[str]:
    """Namen der Durchgaenge einer Arbeitsweise, in Laufreihenfolge.

    ``measure.passes`` in der Konfiguration ersetzt die Liste der Arbeitsweise,
    soweit die Namen bekannt sind. Eine unbekannte Arbeitsweise faellt auf die
    Hochzeit zurueck.
    """
    chosen = ((cfg or {}).get("measure") or {}).get("passes") or []
    names = [n for n in chosen if n in REGISTRY] if chosen else list(
        GENRE_PASSES.get((genre or DEFAULT_GENRE).lower(), GENRE_PASSES[DEFAULT_GENRE]))
    # Nur fuer die Hochzeit: der Prompt kennt Brautpaar, Ringe und Torte, nichts sonst.
    if (((cfg or {}).get("measure") or {}).get("vlm_tags") and "vlm_tags" not in names
            and (genre or DEFAULT_GENRE).lower() == "hochzeit" and not VlmTags.unsupported()):
        names.append("vlm_tags")             # der optionale Durchgang, mit der Installation eingeschaltet
    return [n for n in REGISTRY if n in names]


def genre_of(cfg: dict) -> str:
    return (cfg.get("shoot") or {}).get("genre") or DEFAULT_GENRE


CORE_MODULES = ("torch", "pyiqa", "transformers")


def mode() -> str:
    """Wo die Messung rechnet, an genau einer Stelle entschieden:

    - ``inprocess``: dieser Prozess kann die Pakete des Extras `lokal` importieren
      (Quellbaum), oder er *ist* der Worker;
    - ``runtime``: er kann es nicht, aber die eigene Laufzeit unter
      ``~/.fotocull/runtime`` steht (das DMG nach der Installation); gerechnet wird
      in einem Unterprozess;
    - ``missing``: weder noch.
    """
    if os.environ.get("FOTOCULL_WORKER") == "1":
        return "inprocess"
    if all(importlib.util.find_spec(m) is not None for m in CORE_MODULES):
        return "inprocess"
    return "runtime" if runtime.usable() else "missing"


def is_enabled(cfg: dict) -> bool:
    """``measure.enabled``: true/false gilt, "auto" heisst: laeuft mit, sobald die
    Modelle da sind (Pakete oder Laufzeit). Sonst bleibt der Scan, wie er war."""
    value = (cfg.get("measure") or {}).get("enabled", "auto")
    if value in (True, False):
        return bool(value)
    return mode() != "missing"


def absent_packages(p: Pass) -> list[str]:
    """Fehlende Pakete eines Durchgangs. In der Laufzeit entscheidet der Worker;
    der Elternprozess hat die Pakete bewusst nicht."""
    return [] if mode() == "runtime" else p.missing()


def device_words(cfg: dict | None = None) -> str:
    """Das Rechenwerk in Worten fuer die Oberflaeche."""
    if mode() == "inprocess":
        wo = {"mps": "dem Apple-Grafikprozessor (Metal)", "cuda": "der NVIDIA-Grafikkarte",
              "cpu": "dem Prozessor"}[device_mod.pick().torch]
    elif platform.system() == "Darwin":
        # PyPI-torch: auf Apple Silicon Metal; der Intel-Mac bekommt nur torch 2.2 und rechnet
        # auf dem Prozessor (Metal nur mit einer unterstuetzten AMD-Karte, das prueft der Worker).
        wo = ("dem Prozessor" if runtime.intel_mac()
              else "dem Apple-Grafikprozessor (Metal)")
    else:
        backend = (runtime.state().get("torch_backend") or "")
        if backend.startswith("cu"):
            wo = "der NVIDIA-Grafikkarte"
        elif backend == "cpu":
            wo = "dem Prozessor"
        else:                        # Laufzeit ohne gemerkte Fassung (aelterer Bau)
            wo = "dem Prozessor oder, wenn vorhanden, der NVIDIA-Grafikkarte"
    rest = "" if wo == "dem Prozessor" else " Die Gesichter rechnen immer auf dem Prozessor."
    return f"Die Modelle rechnen auf {wo}.{rest}"


def gpu_note() -> str:
    """Ein Hinweis, wenn eine NVIDIA-Karte da ist, die Modelle aber auf dem Prozessor rechnen
    (Treiber unter 580, siehe ``runtime.gpu_note``). Aendert nichts am Verhalten."""
    if platform.system() == "Darwin":
        return ""
    if mode() == "inprocess":
        try:
            backend = "cu" if device_mod.pick().torch == "cuda" else "cpu"
        except (RuntimeError, ValueError, ImportError):
            backend = "cpu"
    else:
        backend = runtime.state().get("torch_backend")
        if backend == "pypi":
            backend = None
    return runtime.gpu_note(backend)


# Es laeuft schon eine Messung oder Installation - in diesem Prozess oder, ueber die
# Dateisperre (lock.py), in einem anderen. Dieselbe Klasse wie ``lock.Busy``.
Busy = lock.Busy


# Ein Modell nach dem anderen, und das gilt fuer den ganzen Prozess: zwei Laeufe
# aus zwei Tabs wuerden zwei Modelle gleichzeitig laden (Speicher) und sich um
# das SigLIP-Modell der Suche streiten. Der zweite bekommt einen klaren Fehler
# statt einer Warteschlange: ein Messlauf dauert Stunden. Ueber Prozesse hinweg
# haelt das die Dateisperre ``lock.models_lock()``.
_RUN = threading.Lock()


def busy() -> bool:
    """Laeuft gerade eine Messung oder Installation, hier oder in einem anderen Prozess?"""
    return _RUN.locked() or lock.is_held(lock.models_path())


def release_text() -> None:
    """Das Textmodell (SigLIP der Suche und der Zero-Shot-Prompts) in diesem Prozess freigeben,
    im Prozess und im Worker der Laufzeit. Ein langlebiger Prozess (MCP-Server) haelt es sonst
    neben einer Messung in einem anderen Prozess."""
    embedding.release()
    remote.stop_text()


def ready(cfg: dict, genre: str | None = None) -> bool:
    """Sind die Modelle fuer diese Arbeitsweise einsatzbereit: Pakete oder Laufzeit
    da, und die Gewichte aller Durchgaenge mit Gewichten geladen?"""
    if mode() == "missing":
        return False
    models = weights.models_dir(cfg)
    return all(_make(REGISTRY[n], models, cfg).cached()
               for n in passes_for(genre or genre_of(cfg), cfg) if REGISTRY[n].size_mb)


@contextlib.contextmanager
def exclusive():
    if not _RUN.acquire(blocking=False):
        raise Busy("Es läuft schon eine Messung oder Installation der Modelle. "
                   "Erst warten, bis sie fertig ist.")
    # Der Worker der Laufzeit ist das Kind des Prozesses, der die Sperre haelt.
    held = None if os.environ.get("FOTOCULL_WORKER") == "1" else lock.models_lock()
    try:
        if held is not None:
            held.acquire()
        yield
    finally:
        if held is not None:
            held.release()
        _RUN.release()


def _make(cls: type[Pass], models: Path, cfg: dict) -> Pass:
    p = cls(models, {**(cfg.get("measure") or {}), "offline": bool(cfg.get("offline"))})
    p.batch = int(((cfg.get("measure") or {}).get("batch") or {}).get(p.name, p.batch))
    return p


def _plain(value):
    """numpy-Zahlen und NaN in das, was sqlite3 annimmt."""
    if value is None:
        return None
    if hasattr(value, "item"):
        value = value.item()
    if isinstance(value, float) and value != value:
        return None
    return value


def _store(con: sqlite3.Connection, image_id: int, p: Pass, values: dict) -> None:
    con.execute("INSERT OR IGNORE INTO measure (image_id) VALUES (?)", (image_id,))
    cols = {c: _plain(values.get(c)) for c in p.columns}
    done = json.loads(con.execute(
        "SELECT passes FROM measure WHERE image_id = ?", (image_id,)).fetchone()[0] or "{}")
    done[p.name] = p.model_id
    sets = "".join(f"{c} = :{c}, " for c in cols)
    con.execute(f"UPDATE measure SET {sets}passes = :passes WHERE image_id = :id",
                {**cols, "passes": json.dumps(done, sort_keys=True), "id": image_id})
    vector = values.get("vector")
    if vector is not None:
        con.execute(
            """INSERT INTO embedding (image_id, model, vector) VALUES (?, ?, ?)
               ON CONFLICT(image_id) DO UPDATE SET model=excluded.model, vector=excluded.vector""",
            (image_id, p.model_id, np.asarray(vector, dtype=np.float16).tobytes()))


def _run_batch(p: Pass, paths: list[Path], names: list[str],
               notes: list[str]) -> list[dict | None]:
    """Ein Buendel durch den Durchgang. Geht es als Ganzes schief (ein kaputtes
    Bild, Speichermangel), laeuft es Bild fuer Bild nach: ein Fehler kostet ein
    Bild, nicht das Bundel."""
    try:
        out = p.run(paths)
        if len(out) == len(paths):
            return out
        raise ValueError(f"{len(out)} Ergebnisse fuer {len(paths)} Bilder")
    except Exception as exc:                                  # noqa: BLE001
        if len(paths) == 1:
            notes.append(f"{names[0]}: {p.name}: {type(exc).__name__}: {exc}")
            return [None]
        if device_mod.is_oom(exc):
            device_mod.clear_cache(getattr(p, "device", None) or "cpu")
    return [r for path, name in zip(paths, names)
            for r in _run_batch(p, [path], [name], notes)]


def _pending(con: sqlite3.Connection, p: Pass) -> list[sqlite3.Row]:
    """Bilder mit Preview, die dieser Durchgang (in dieser Modellfassung) noch
    nicht gemessen hat."""
    rows = con.execute(
        """SELECT i.id, i.filename, i.preview_sha1, m.passes FROM image i
           LEFT JOIN measure m ON m.image_id = i.id
           WHERE i.preview_sha1 IS NOT NULL ORDER BY i.id""").fetchall()
    return [r for r in rows if json.loads(r["passes"] or "{}").get(p.name) != p.model_id]


def run(shoot: Path, con: sqlite3.Connection, cfg: dict,
        progress: Callable[[int, int, str], None] | None = None,
        genre: str | None = None,
        registry: dict[str, type[Pass]] | None = None,
        device: device_mod.Device | None = None,
        allow_download: bool = False) -> tuple[int, list[str]]:
    """Siehe ``_run``. Hoechstens ein Lauf zugleich im Prozess (``Busy``)."""
    with exclusive():
        if registry is None and device is None and mode() == "runtime":
            return _run_remote(shoot, con, cfg, progress, genre, allow_download)
        return _run(shoot, con, cfg, progress, genre, registry, device, allow_download)


def _remote_cfg(cfg: dict) -> dict:
    """Die Konfiguration fuer den Worker, mit dem Gewichteordner des Elternprozesses."""
    out = json.loads(json.dumps(cfg, default=str))
    out.setdefault("measure", {})["models_dir"] = str(weights.models_dir(cfg))
    return out


def _run_remote(shoot, con, cfg, progress, genre, allow_download):
    """Die Messung im Unterprozess der Laufzeit. Der Worker schreibt in dieselbe
    SQLite-Datei; hier wird vorher festgeschrieben und danach nichts angefasst."""
    con.commit()
    remote.stop_text()               # ein Modell zugleich: SigLIP gehoert jetzt dem Worker

    def on_event(ev: dict) -> None:
        if ev.get("event") == "progress" and progress:
            progress(ev["done"], ev["total"], ev["current"])

    out = remote.run_worker("run", {"shoot": str(shoot), "cfg": _remote_cfg(cfg), "genre": genre,
                                    "allow_download": allow_download}, on_event)
    return out["measured"], out["notes"]


def _run(shoot: Path, con: sqlite3.Connection, cfg: dict,
         progress: Callable[[int, int, str], None] | None,
         genre: str | None,
         registry: dict[str, type[Pass]] | None,
         device: device_mod.Device | None,
         allow_download: bool) -> tuple[int, list[str]]:
    """Alle Durchgaenge der Arbeitsweise, einer nach dem anderen.

    Gewichte, die fehlen, werden nicht still geladen: ein Scan soll nicht mitten
    in der Hochzeit Gigabyte ziehen. Der Durchgang faellt dann mit dem Hinweis auf
    `fotocull models --download` aus, ausser ``allow_download`` ist gesetzt.

    Gibt (Messungen, Anmerkungen) zurueck; eine Messung ist ein Bild in einem
    Durchgang. Fehlt das Paket eines Durchgangs, steht das in den Anmerkungen
    und die anderen laufen weiter. Idempotent je Durchgang und je Bild: nach
    jedem Bundel wird festgeschrieben.
    """
    registry = REGISTRY if registry is None else registry
    mcfg = cfg.get("measure") or {}
    models = weights.models_dir(cfg)
    cache = cache_dir(shoot)
    notes: list[str] = []

    plan: list[tuple[Pass, list[sqlite3.Row]]] = []
    for name in passes_for(genre or genre_of(cfg), cfg):
        cls = registry.get(name)
        if cls is None:
            continue
        p = _make(cls, models, cfg)
        todo = _pending(con, p)
        if not todo:
            continue
        if p.unsupported():
            notes.append(f"{name} übersprungen: {p.unsupported()}")
            continue
        absent = p.missing()
        if absent:
            notes.append(f"{name} übersprungen: Paket {', '.join(absent)} fehlt. "
                         f"{INSTALL_HINT}.")
            continue
        if not p.cached() and (cfg.get("offline") or not allow_download):
            notes.append(f"{name} übersprungen: Gewichte fehlen. {INSTALL_HINT} "
                         f"(Kommandozeile: {CLI_HINT}).")
            continue
        plan.append((p, todo))

    total = sum(len(todo) for _p, todo in plan)
    if not total:
        _refresh(con, cfg)
        return 0, notes
    try:
        dev = device or device_mod.pick()
    except (RuntimeError, ValueError) as exc:
        return 0, [*notes, f"Messung übersprungen: {exc}"]

    done = measured = 0
    for p, todo in plan:
        try:
            if not p.cached():
                p.fetch(dev)          # ausdrueckliches Herunterladen (allow_download), sonst ist der Durchgang schon uebersprungen
            p.load(dev)
        except Exception as exc:                              # noqa: BLE001
            notes.append(f"{p.name} übersprungen: {type(exc).__name__}: {exc}")
            done += len(todo)
            continue
        try:
            for start in range(0, len(todo), max(1, p.batch)):
                chunk = todo[start:start + max(1, p.batch)]
                paths = [cache / f"{r['preview_sha1']}.jpg" for r in chunk]
                names = [r["filename"] for r in chunk]
                results = _run_batch(p, paths, names, notes)
                for row, values in zip(chunk, results):
                    done += 1
                    if values is not None:
                        _store(con, row["id"], p, values)
                        measured += 1
                    if progress:
                        progress(done, total, f"{p.name}: {row['filename']}")
                con.commit()
        finally:
            p.unload()
            device_mod.clear_cache(dev)
            _refresh(con, cfg)       # auch bei Abbruch: das Gemessene soll zaehlen
    return measured, notes


def _refresh(con: sqlite3.Connection, cfg: dict) -> None:
    from .. import wertung

    wertung.refresh(con, cfg)


def embeddings(con: sqlite3.Connection,
               model: str | None = None) -> tuple[list[int], np.ndarray]:
    """Alle Bildvektoren als (image_ids, Matrix float32 [n, d]), L2-normiert.

    ``model`` ist die Modellkennung aus ``measure.passes``; ohne Angabe die des
    aktuellen Embedding-Durchgangs, damit Vektoren eines frueheren Modells nie
    mit denen des heutigen verrechnet werden. Ohne Vektoren: ([], Form (0, 0)).
    """
    model = model or Embedding.model_id
    ids: list[int] = []
    vecs: list[np.ndarray] = []
    for row in con.execute(
            "SELECT image_id, vector FROM embedding WHERE model = ? ORDER BY image_id", (model,)):
        vec = np.frombuffer(row["vector"], dtype=np.float16).astype(np.float32)
        if vecs and vec.shape != vecs[0].shape:
            continue
        ids.append(row["image_id"])
        vecs.append(vec)
    if not vecs:
        return [], np.zeros((0, 0), dtype=np.float32)
    matrix = np.stack(vecs)
    norm = np.linalg.norm(matrix, axis=1, keepdims=True)
    return ids, matrix / np.where(norm > 1e-9, norm, 1.0)


def measures(con: sqlite3.Connection) -> dict[int, dict]:
    """Alle Messwerte je Bild-ID, ``passes`` schon als Dict."""
    out = {}
    for row in con.execute("SELECT * FROM measure"):
        d = dict(row)
        d["passes"] = json.loads(d.get("passes") or "{}")
        out[d.pop("image_id")] = d
    return out


def package_status(cfg: dict, genre: str | None = None) -> tuple[list[str], dict[str, list[str]]]:
    """Fuer die Durchgaenge *dieser* Arbeitsweise: welche koennen laufen, und welche
    fallen mit welchen fehlenden Paketen aus. Ein fehlendes Paket eines Durchgangs,
    den die Arbeitsweise gar nicht braucht, zaehlt nicht."""
    models = weights.models_dir(cfg)
    runnable, skipped = [], {}
    for name in passes_for(genre or genre_of(cfg), cfg):
        absent = absent_packages(_make(REGISTRY[name], models, cfg))
        if absent:
            skipped[name] = absent
        else:
            runnable.append(name)
    return runnable, skipped


def info(cfg: dict | None = None,
         registry: dict[str, type[Pass]] | None = None) -> list[dict]:
    """Je Durchgang: Lizenz, fehlende Pakete, liegen die Gewichte da. Fuer ``fotocull models``."""
    models = weights.models_dir(cfg)
    out = []
    for name, cls in (REGISTRY if registry is None else registry).items():
        p = _make(cls, models, cfg or {})
        out.append({"name": name, "optional": p.optional, "licence": p.licence, "model": p.model_id,
                    "source": p.source, "size": p.size, "size_mb": p.size_mb,
                    "missing": absent_packages(p), "cached": p.cached(),
                    "unsupported": p.unsupported()})
    return out


def download(cfg: dict | None = None,
             registry: dict[str, type[Pass]] | None = None,
             progress: Callable[[str], None] | None = None,
             passes: list[str] | None = None,
             cancel: "threading.Event | None" = None) -> list[str]:
    """Gewichte vorab holen (alle oder ``passes``). Gibt Anmerkungen zurueck."""
    with exclusive():
        return download_locked(cfg, registry, progress, passes, cancel)


def download_locked(cfg, registry=None, progress=None, passes=None, cancel=None) -> list[str]:
    """Wie ``download``, fuer Aufrufer, die ``exclusive()`` schon halten (die Installation)."""
    cfg = cfg or {}
    if registry is None and mode() == "runtime":
        def on_event(ev):
            if ev.get("event") == "step" and progress:
                progress(ev["label"])

        out = remote.run_worker("download", {"cfg": _remote_cfg(cfg), "passes": passes},
                                on_event, cancel)
        return out["notes"]
    models = weights.models_dir(cfg)
    notes: list[str] = []
    dev = None
    for name, cls in (REGISTRY if registry is None else registry).items():
        if passes is not None and name not in passes:
            continue
        if passes is None and cls.optional:
            continue                     # ein optionaler Durchgang nur auf ausdruecklichen Wunsch
        if cancel is not None and cancel.is_set():
            raise runtime.Cancelled()
        p = _make(cls, models, cfg)
        if p.unsupported():
            notes.append(f"{name} übersprungen: {p.unsupported()}")
            continue
        absent = p.missing()
        if absent:
            notes.append(f"{name} übersprungen: Paket {', '.join(absent)} fehlt. {INSTALL_HINT}.")
            continue
        if p.cached():
            continue
        if progress:
            progress(f"{name}: lade {p.source} ({p.size})")
        try:
            dev = dev or device_mod.pick()
            p.fetch(dev)
        except Exception as exc:                              # noqa: BLE001
            notes.append(f"{name}: {type(exc).__name__}: {exc}")
    return notes
