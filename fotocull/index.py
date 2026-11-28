"""Stufe 0 - Index: fuer jedes Raw ein Arbeitsbild im Cache.

Das Arbeitsbild ist ein JPEG auf ``index.preview_px`` (1536) lange Kante, nach EXIF
gedreht, im Cache des Shootings (``~/.fotocull/<id>/previews/``) - nie im Shooting-Ordner
und nie als Datei, die der Benutzer sieht. Jedes Modell und die Oberflaeche nutzen nur
dieses Bild, nie wieder das Raw. Quelle, in dieser Reihenfolge:

1. der Adobe DNG Converter wandelt das Raw in ein verkleinertes DNG-Sidecar (``dng.py``);
   das Arbeitsbild ist der von Adobe gerechnete Preview darin
   (``preview_source = 'adobe-dng'``). Hat das DNG keinen brauchbaren Preview, rechnet
   rawpy es (nur wenn installiert);
2. ohne Converter der eingebettete Preview des Raws (``preview_source = 'embedded'``),
   mit Anmerkung. Sobald der Converter da ist, wertet ein erneuter Lauf diese Bilder auf
   und verwirft ihre Messung.
"""

from __future__ import annotations

import hashlib
import io
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from PIL import Image

from . import dng, raw, render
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


# EXIF-Lage 1..8 auf die Operationen von Pillow.
_TRANSPOSE = {
    2: Image.Transpose.FLIP_LEFT_RIGHT, 3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM, 5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270, 7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


def make_working_image(data: bytes, orientation: int | None, px: int) -> tuple[bytes, int, int]:
    """Aus dem eingebetteten Preview das Arbeitsbild: nach EXIF gedreht und auf lange Kante
    ``px`` verkleinert (nie vergroessert), als JPEG q90. Ist nichts zu tun (aufrecht und
    nicht groesser als ``px``), bleiben die Bytes, wie sie sind. Gibt (Bytes, Breite, Hoehe)
    zurueck. Die Drehung ist danach im Bild, die Spalte ``orientation`` steht auf 1."""
    op = _TRANSPOSE.get(orientation or 1)
    w, h = _jpeg_size(data)
    if op is None and w and h and max(w, h) <= px:
        return data, w, h
    with Image.open(io.BytesIO(data)) as im:
        im.load()
        if op is not None:
            im = im.transpose(op)
        out = render.to_jpeg(im, px)
    w, h = _jpeg_size(out)
    return out, w or 0, h or 0


def _upright(orientation: int | None, pw: int, ph: int) -> int | None:
    """Welche Drehung noch auf den Preview eines DNG-Sidecars gehoert. Adobe rechnet die
    Previews aufrecht, das DNG selbst behaelt die Lage des Raws im IFD0. Ist die Lage eine
    Vierteldrehung (5 bis 8) und der Preview *quer*, gehoert sie noch drauf; ist er schon
    hochkant, wurde sie angewandt. (Angenommen nach Adobes Verhalten - an einem echten
    Converter noch nicht geprueft.)"""
    if orientation in (5, 6, 7, 8) and pw < ph:
        return 1
    return orientation


def _from_sidecar(info, data: bytes | None, sidecar: Path, px: int, rel, notes):
    """Das Arbeitsbild aus den Preview-Bytes eines DNG-Sidecars, oder ``None``, wenn es
    keine gibt oder sie sich nicht dekodieren lassen."""
    if data is None:
        return None
    try:
        pw, ph = _jpeg_size(data)
        return make_working_image(data, _upright(info.orientation, pw or 0, ph or 0), px)
    except (OSError, ValueError, SyntaxError):
        return None


def _index_one(shoot: Path, path: Path, cfg: dict, cache: Path,
               sidecar: Path | None, stat: os.stat_result | None) -> tuple[dict, list[Note]]:
    """Liest EXIF und Preview, aus dem DNG-Sidecar, wo es einen gibt, sonst aus dem Raw."""
    rel = path.relative_to(shoot)
    px = int(cfg["index"]["preview_px"])
    row = {
        "rel_path": str(rel), "filename": path.name, "phase": phase_of(rel, cfg),
        "captured_at": None, "camera_serial": raw.serial_from_filename(path.name),
        "preview_sha1": None, "width": None, "height": None, "orientation": None,
        "preview_source": None,
        "raw_mtime": stat.st_mtime if stat else None, "raw_size": stat.st_size if stat else None,
    }
    notes: list[Note] = []
    if sidecar is not None:
        try:
            info = raw.read(sidecar)
        except (raw.NotARawError, OSError) as exc:
            notes.append(Note(str(rel), f"DNG-Sidecar nicht lesbar: {exc}"))
        else:
            result = _from_sidecar(info, info.preview, sidecar, px, rel, notes)
            if result is None and render.importable():
                # Kein brauchbarer Preview im DNG: rawpy rechnet das kleine DNG.
                try:
                    info.orientation = 1
                    result = _from_sidecar(info, render.render_dng(sidecar, px), sidecar, px,
                                           rel, notes)
                except Exception as exc:                     # noqa: BLE001
                    notes.append(Note(str(rel), f"DNG nicht gerechnet: {exc}"))
            if result is not None:
                out, w, h = result
                row["captured_at"] = info.captured_at
                row["camera_serial"] = info.camera_serial or row["camera_serial"]
                if row["captured_at"] is None:               # selten: EXIF im DNG fehlt
                    try:
                        row["captured_at"] = raw.read(path).captured_at
                    except (raw.NotARawError, OSError):
                        pass
                _store(cache, row, out, w, h, "adobe-dng")
                return row, notes
            notes.append(Note(str(rel), "DNG-Sidecar ohne Preview"))

    # Rueckfall: der eingebettete Preview des Raws.
    try:
        info = raw.read(path)
    except (raw.NotARawError, OSError) as exc:
        return row, notes + [Note(str(rel), f"nicht lesbar: {exc}")]
    row["captured_at"] = info.captured_at
    row["orientation"] = info.orientation
    row["camera_serial"] = info.camera_serial or row["camera_serial"]
    if info.preview is None:
        return row, notes + [Note(str(rel), "nopreview")]
    data, w, h = make_working_image(info.preview, info.orientation, px)
    _store(cache, row, data, w, h, "embedded")
    return row, notes


def _store(cache: Path, row: dict, data: bytes, w: int, h: int, source: str) -> None:
    sha1 = hashlib.sha1(data).hexdigest()
    target = cache / f"{sha1}.jpg"
    if not target.exists():
        target.write_bytes(data)
    row.update(preview_sha1=sha1, width=w, height=h, orientation=1, preview_source=source)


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


_UPSERT = """INSERT INTO image (rel_path, filename, phase, captured_at, camera_serial,
                                  preview_sha1, width, height, orientation, preview_source,
                                  raw_mtime, raw_size)
               VALUES (:rel_path, :filename, :phase, :captured_at, :camera_serial,
                       :preview_sha1, :width, :height, :orientation, :preview_source,
                       :raw_mtime, :raw_size)
               ON CONFLICT(rel_path) DO UPDATE SET
                 phase=excluded.phase, captured_at=excluded.captured_at,
                 camera_serial=excluded.camera_serial, preview_sha1=excluded.preview_sha1,
                 width=excluded.width, height=excluded.height,
                 orientation=excluded.orientation, preview_source=excluded.preview_source,
                 raw_mtime=excluded.raw_mtime, raw_size=excluded.raw_size"""


def _invalidate(con: sqlite3.Connection, rel_path: str) -> None:
    """Ein anderes Arbeitsbild macht Technik, Messung, Vektor und Bewertung dieses Bildes
    ungueltig; sie entstehen beim naechsten Lauf neu. Entscheidungen von Hand bleiben."""
    found = con.execute("SELECT id FROM image WHERE rel_path = ?", (rel_path,)).fetchone()
    if found:
        for table in ("technical", "measure", "embedding", "score"):
            con.execute(f"DELETE FROM {table} WHERE image_id = ?", (found["id"],))


def _stat(path: Path) -> os.stat_result | None:
    try:
        return path.stat()
    except OSError:
        return None


def run(
    shoot: Path,
    con: sqlite3.Connection,
    cfg: dict,
    progress: Callable[[int, int, str], None] | None = None,
) -> tuple[int, list[Note]]:
    """Idempotent: ein Raw, dessen Arbeitsbild im Cache liegt und das sich seit dem Wandeln
    nicht geaendert hat (Groesse, Zeit), wird uebersprungen. Ein zweiter Lauf nach Nachschub
    kostet nur die neuen. Ohne Converter reicht das vorhandene Bild; mit Converter werden
    Bilder, die nur aus dem eingebetteten Preview stammen, aufgewertet."""
    cache = cache_dir(shoot)
    cache.mkdir(parents=True, exist_ok=True)
    converter = dng.converter_path(cfg)

    known: dict[str, sqlite3.Row] = {
        r["rel_path"]: r
        for r in con.execute(
            "SELECT rel_path, preview_sha1, orientation, preview_source, raw_mtime, raw_size FROM image")
    }
    todo: list[tuple[Path, str, os.stat_result | None]] = []
    for path in find_raws(shoot, cfg):
        rel = str(path.relative_to(shoot))
        prev = known.get(rel)
        sha1 = prev["preview_sha1"] if prev else None
        st = _stat(path) if converter else None
        # Ohne orientation neu lesen: aeltere Indizes kennen die Spalte nicht und
        # wuerden Hochformate sonst fuer immer quer zeigen.
        if prev and sha1 and prev["orientation"] and (cache / f"{sha1}.jpg").exists():
            if converter is None:
                continue                  # schon da; ohne Converter gibt es nichts aufzuwerten
            if (prev["preview_source"] == "adobe-dng" and st is not None
                    and prev["raw_size"] == st.st_size and prev["raw_mtime"] == st.st_mtime):
                continue                  # schon gewandelt, das Raw ist unveraendert
        todo.append((path, rel, st))

    notes: list[Note] = []
    if not todo:
        return 0, notes
    # DNG-Sidecars: nur wandeln, was noch keinen aktuellen hat (der Cache der
    # Arbeitsbilder kann fehlen, die DNGs nicht).
    sidecars: dict[str, Path | str] = {}
    if converter:
        need = []
        for path, rel, st in todo:
            existing = dng.sidecar_path(shoot, rel)
            prev = known.get(rel)
            fresh = (existing.exists() and prev and st is not None
                     and prev["raw_size"] == st.st_size and prev["raw_mtime"] == st.st_mtime)
            if fresh:
                sidecars[rel] = existing
            else:
                need.append((rel, path))
        if need:
            sidecars.update(dng.convert(shoot, need, cfg, progress))
        for rel, res in sidecars.items():
            if isinstance(res, str):
                notes.append(Note(rel, f"DNG-Sidecar fehlgeschlagen ({res}); eingebetteter Preview"))
    else:
        notes.append(Note("", "Adobe DNG Converter nicht gefunden: Arbeitsbilder aus den "
                              "eingebetteten Previews (Einstellungen › Lokale Modelle)"))

    total = len(todo)
    done = 0
    with ThreadPoolExecutor(max_workers=cfg["index"]["threads"]) as pool:
        futures = [pool.submit(_index_one, shoot, p, cfg, cache,
                               sidecars.get(rel) if isinstance(sidecars.get(rel), Path) else None, st)
                   for p, rel, st in todo]
        for (path, rel, st), future in zip(todo, futures):
            row, row_notes = future.result()
            notes += row_notes
            prev = known.get(row["rel_path"])
            if prev and prev["preview_sha1"] != row["preview_sha1"]:
                _invalidate(con, row["rel_path"])
            con.execute(_UPSERT, row)
            done += 1
            if progress:
                progress(done, total, row["filename"])
    con.commit()
    return total, notes
