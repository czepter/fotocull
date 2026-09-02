"""Stufe 0 - Index. Preview und EXIF lesen, in den Cache schreiben."""

from __future__ import annotations

import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from . import raw
from .db import cache_dir


@dataclass
class Note:
    """Ein Bild, das nicht sauber durchlief. Es faellt nie heraus, es wird vermerkt."""
    rel_path: str
    reason: str


def find_raws(shoot: Path, cfg: dict) -> list[Path]:
    """Alle Raws unterhalb des Shootings, ohne die Ordner, die nichts beitragen."""
    skip = tuple(cfg["index"]["skip_folder_prefixes"])
    out: list[Path] = []
    for path in sorted(shoot.rglob("*")):
        if path.is_dir() or path.suffix.upper() not in raw.RAW_SUFFIXES:
            continue
        rel = path.relative_to(shoot)
        if any(part.startswith(skip) or part == ".fotocull" for part in rel.parts[:-1]):
            continue
        out.append(path)
    return out


def phase_of(rel: Path, cfg: dict) -> str | None:
    """Erstes Pfadsegment unterhalb des Shootings; ``99 Import`` ist keine Phase."""
    if len(rel.parts) < 2:
        return None
    first = rel.parts[0]
    if first in cfg["index"]["phaseless_folders"]:
        return None
    return first


def _index_one(shoot: Path, path: Path, cfg: dict, cache: Path) -> tuple[dict, Note | None]:
    rel = path.relative_to(shoot)
    row = {
        "rel_path": str(rel),
        "filename": path.name,
        "phase": phase_of(rel, cfg),
        "captured_at": None,
        "camera_serial": raw.serial_from_filename(path.name),
        "preview_sha1": None,
        "width": None,
        "height": None,
        "orientation": None,
    }
    try:
        info = raw.read(path)
    except (raw.NotARawError, OSError) as exc:
        return row, Note(str(rel), f"nicht lesbar: {exc}")

    row["captured_at"] = info.captured_at
    row["orientation"] = info.orientation
    row["camera_serial"] = info.camera_serial or row["camera_serial"]
    if info.preview is None:
        return row, Note(str(rel), "nopreview")

    sha1 = hashlib.sha1(info.preview).hexdigest()
    target = cache / f"{sha1}.jpg"
    if not target.exists():
        target.write_bytes(info.preview)
    row["preview_sha1"] = sha1
    row["width"], row["height"] = _jpeg_size(info.preview)
    return row, None


def _jpeg_size(data: bytes) -> tuple[int | None, int | None]:
    """Groesse aus dem SOF-Marker. Kein PIL noetig, und es ist genau der Wert,
    gegen den der Test des IFD-Parsers prueft (Design, Abschnitt 12)."""
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height = int.from_bytes(data[i + 5:i + 7], "big")
            width = int.from_bytes(data[i + 7:i + 9], "big")
            return width, height
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        length = int.from_bytes(data[i + 2:i + 4], "big")
        i += 2 + length
    return None, None


def run(
    shoot: Path,
    con: sqlite3.Connection,
    cfg: dict,
    progress: Callable[[int, int, str], None] | None = None,
) -> tuple[int, list[Note]]:
    """Idempotent: was schon indiziert ist und dessen Preview noch im Cache liegt,
    wird uebersprungen. Ein zweiter Lauf nach Nachschub kostet nur die neuen."""
    cache = cache_dir(shoot)
    cache.mkdir(parents=True, exist_ok=True)

    known: dict[str, sqlite3.Row] = {
        r["rel_path"]: r
        for r in con.execute("SELECT rel_path, preview_sha1, orientation FROM image")
    }
    todo: list[Path] = []
    for path in find_raws(shoot, cfg):
        rel = str(path.relative_to(shoot))
        prev = known.get(rel)
        sha1 = prev["preview_sha1"] if prev else None
        # Ohne orientation neu lesen: aeltere Indizes kennen die Spalte nicht und
        # wuerden Hochformate sonst fuer immer quer zeigen.
        if prev and sha1 and prev["orientation"] and (cache / f"{sha1}.jpg").exists():
            continue                      # schon da, Preview auch
        todo.append(path)

    notes: list[Note] = []
    total = len(todo)
    done = 0
    with ThreadPoolExecutor(max_workers=cfg["index"]["threads"]) as pool:
        futures = [pool.submit(_index_one, shoot, p, cfg, cache) for p in todo]
        for future in futures:
            row, note = future.result()
            if note:
                notes.append(note)
            con.execute(
                """INSERT INTO image (rel_path, filename, phase, captured_at, camera_serial,
                                      preview_sha1, width, height, orientation)
                   VALUES (:rel_path, :filename, :phase, :captured_at, :camera_serial,
                           :preview_sha1, :width, :height, :orientation)
                   ON CONFLICT(rel_path) DO UPDATE SET
                     phase=excluded.phase, captured_at=excluded.captured_at,
                     camera_serial=excluded.camera_serial, preview_sha1=excluded.preview_sha1,
                     width=excluded.width, height=excluded.height,
                     orientation=excluded.orientation""",
                row,
            )
            done += 1
            if progress:
                progress(done, total, row["filename"])
    con.commit()
    return total, notes
