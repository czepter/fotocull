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
import sqlite3
import threading
from pathlib import Path
from typing import Callable

import numpy as np

from ..db import cache_dir
from . import device as device_mod
from . import embedding, weights
from .aesthetic import Aesthetic
from .base import Pass
from .composition import Composition
from .embedding import Embedding
from .face_iqa import FaceIQA
from .faces import Faces
from .quality import Quality
from .saliency import Saliency
from .tonal import Tonal

# In dieser Reihenfolge laufen sie: das leichte Tonal zuerst, damit auch ein
# abgebrochener Lauf ohne Modelle schon etwas gemessen hat.
REGISTRY: dict[str, type[Pass]] = {c.name: c for c in (
    Tonal, Faces, FaceIQA, Saliency, Aesthetic, Quality, Composition, Embedding)}

# Durchgaenge je Arbeitsweise (Abschnitt 5). `tonal` kostet nichts und liefert
# Dynamikumfang und Kontrast, die die Landschaftswertung und das Portrait
# brauchen, deshalb steht es bei allen.
GENRE_PASSES: dict[str, tuple[str, ...]] = {
    "hochzeit": ("tonal", "faces", "face_iqa", "saliency", "aesthetic", "quality", "embedding"),
    "portrait": ("tonal", "faces", "face_iqa", "aesthetic", "quality", "composition", "embedding"),
    "landschaft": ("tonal", "saliency", "aesthetic", "quality", "composition", "embedding"),
}
DEFAULT_GENRE = "hochzeit"
INSTALL_HINT = "pip install -e '.[lokal]'"


def passes_for(genre: str | None, cfg: dict | None = None) -> list[str]:
    """Namen der Durchgaenge einer Arbeitsweise, in Laufreihenfolge.

    ``measure.passes`` in der Konfiguration ersetzt die Liste der Arbeitsweise,
    soweit die Namen bekannt sind. Eine unbekannte Arbeitsweise faellt auf die
    Hochzeit zurueck.
    """
    chosen = ((cfg or {}).get("measure") or {}).get("passes") or []
    names = [n for n in chosen if n in REGISTRY] if chosen else list(
        GENRE_PASSES.get((genre or DEFAULT_GENRE).lower(), GENRE_PASSES[DEFAULT_GENRE]))
    return [n for n in REGISTRY if n in names]


def genre_of(cfg: dict) -> str:
    return (cfg.get("shoot") or {}).get("genre") or DEFAULT_GENRE


def is_enabled(cfg: dict) -> bool:
    """``measure.enabled``: true/false gilt, "auto" heisst: laeuft mit, sobald das
    Extra `lokal` importierbar ist. Ohne die Pakete bleibt der Scan, wie er war."""
    value = (cfg.get("measure") or {}).get("enabled", "auto")
    if value in (True, False):
        return bool(value)
    return all(importlib.util.find_spec(m) is not None
               for m in ("torch", "pyiqa", "transformers"))


class Busy(RuntimeError):
    """Es laeuft schon eine Messung (in irgendeinem Shooting dieses Prozesses)."""


# Ein Modell nach dem anderen, und das gilt fuer den ganzen Prozess: zwei Laeufe
# aus zwei Tabs wuerden zwei Modelle gleichzeitig laden (Speicher) und sich um
# das SigLIP-Modell der Suche streiten. Der zweite bekommt einen klaren Fehler
# statt einer Warteschlange: ein Messlauf dauert Stunden.
_RUN = threading.Lock()


@contextlib.contextmanager
def exclusive():
    if not _RUN.acquire(blocking=False):
        raise Busy("Es läuft schon eine Messung (in einem anderen Shooting). "
                   "Erst warten, bis sie fertig ist.")
    try:
        yield
    finally:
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
        return _run(shoot, con, cfg, progress, genre, registry, device, allow_download)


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
        absent = p.missing()
        if absent:
            notes.append(f"{name} übersprungen: Paket {', '.join(absent)} fehlt "
                         f"({INSTALL_HINT})")
            continue
        if not p.cached() and (cfg.get("offline") or not allow_download):
            notes.append(f"{name} übersprungen: Gewichte fehlen, "
                         f"`fotocull models --download` lädt sie")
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
        absent = _make(REGISTRY[name], models, cfg).missing()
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
        out.append({"name": name, "licence": p.licence, "model": p.model_id,
                    "source": p.source, "size": p.size, "missing": p.missing(),
                    "cached": p.cached()})
    return out


def download(cfg: dict | None = None,
             registry: dict[str, type[Pass]] | None = None,
             progress: Callable[[str], None] | None = None) -> list[str]:
    """Gewichte aller Durchgaenge vorab holen. Gibt Anmerkungen zurueck."""
    with exclusive():
        return _download(cfg, registry, progress)


def _download(cfg, registry, progress) -> list[str]:
    models = weights.models_dir(cfg)
    notes: list[str] = []
    dev = None
    for name, cls in (REGISTRY if registry is None else registry).items():
        p = _make(cls, models, cfg or {})
        absent = p.missing()
        if absent:
            notes.append(f"{name} übersprungen: Paket {', '.join(absent)} fehlt ({INSTALL_HINT})")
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
