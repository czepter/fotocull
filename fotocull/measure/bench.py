"""``fotocull bench``: Millisekunden je Bild und Durchgang auf diesem Rechner.

Schreibt nichts in die Datenbank. Der erste Aufruf eines Modells ist
ausgenommen (Kompilieren, Speicher anlegen), sonst misst man den Start und nicht
den Durchsatz, auf den es bei 3000 Bildern ankommt.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Callable

from ..db import cache_dir
from . import REGISTRY, _make, device as device_mod, genre_of, passes_for, weights
from .base import Pass


def sample(con: sqlite3.Connection, shoot: Path, n: int) -> list[Path]:
    """``n`` Previews, gleichmaessig ueber das Shooting verteilt (nicht die ersten n:
    die sind meist ein einziges Motiv)."""
    cache = cache_dir(shoot)
    rows = [r["preview_sha1"] for r in con.execute(
        "SELECT preview_sha1 FROM image WHERE preview_sha1 IS NOT NULL ORDER BY id")]
    paths = [cache / f"{sha}.jpg" for sha in rows if (cache / f"{sha}.jpg").is_file()]
    if len(paths) <= n:
        return paths
    step = len(paths) / n
    return [paths[int(i * step)] for i in range(n)]


def run(shoot: Path, con: sqlite3.Connection, cfg: dict, n: int = 12,
        names: list[str] | None = None,
        progress: Callable[[str], None] | None = None,
        registry: dict[str, type[Pass]] | None = None,
        device: device_mod.Device | None = None,
        allow_download: bool = False) -> dict:
    """Ohne ``allow_download`` laeuft bench nur, was schon geladen ist - wie ein
    Messlauf: Gigabyte zieht man nicht nebenbei."""
    from . import exclusive

    from . import mode, remote, _remote_cfg

    with exclusive():
        if registry is None and device is None and mode() == "runtime":
            ev = (lambda e: progress(e["label"]) if progress and e.get("event") == "step" else None)
            return remote.run_worker("bench", {
                "shoot": str(shoot), "cfg": _remote_cfg(cfg), "n": n, "names": names,
                "allow_download": allow_download}, ev)
        return _bench(shoot, con, cfg, n, names, progress, registry, device, allow_download)


def _bench(shoot, con, cfg, n, names, progress, registry, device, allow_download) -> dict:
    registry = REGISTRY if registry is None else registry
    paths = sample(con, shoot, n)
    if not paths:
        raise ValueError("Keine Previews im Cache - erst `fotocull scan` laufen lassen")
    models = weights.models_dir(cfg)
    dev = device or device_mod.pick()
    rows = []
    for name in names or passes_for(genre_of(cfg), cfg):
        cls = registry.get(name)
        if cls is None:
            rows.append({"name": name, "note": "unbekannter Durchgang"})
            continue
        p = _make(cls, models, cfg)
        absent = p.missing()
        if absent:
            rows.append({"name": name, "note": f"Paket {', '.join(absent)} fehlt"})
            continue
        if not p.cached() and (cfg.get("offline") or not allow_download):
            rows.append({"name": name, "note": "Gewichte fehlen, `fotocull models --download` "
                                               "oder bench --download"})
            continue
        if progress:
            progress(f"{name} ...")
        row: dict = {"name": name, "batch": p.batch, "images": len(paths)}
        try:
            if not p.cached():
                p.fetch(dev)                                  # allow_download: ausdruecklich laden
            t0 = time.perf_counter()
            p.load(dev)
            row["load_s"] = time.perf_counter() - t0
            try:
                p.run(paths[:1])                              # Anlauf, nicht gemessen
                t0 = time.perf_counter()
                for i in range(0, len(paths), max(1, p.batch)):
                    p.run(paths[i:i + max(1, p.batch)])
                row["ms_per_image"] = (time.perf_counter() - t0) * 1000 / len(paths)
            finally:
                p.unload()
                device_mod.clear_cache(dev)
        except Exception as exc:                              # noqa: BLE001
            row["note"] = f"{type(exc).__name__}: {exc}"
        rows.append(row)
    return {"device": dev.name, "images": len(paths), "passes": rows}
