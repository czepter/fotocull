"""Stufe 0 - Index: fuer jedes Raw ein Arbeitsbild im Cache.

Das Arbeitsbild ist ein JPEG auf ``index.preview_px`` (1536) lange Kante, nach EXIF
gedreht, im Cache des Shootings (``~/.fotocull/<id>/previews/``) - nie im Shooting-Ordner
und nie als Datei, die der Benutzer sieht. Jedes Modell und die Oberflaeche nutzen nur
dieses Bild, nie wieder das Raw. Quelle, in dieser Reihenfolge:

1. der Adobe DNG Converter wandelt das Raw in ein verkleinertes DNG-Sidecar (``dng.py``);
   das Arbeitsbild ist der von Adobe gerechnete Preview darin
   (``preview_source = 'adobe-dng'``), mit der Lage aus dem IFD0 des DNG gedreht. Ein DNG
   ohne brauchbaren Preview wird einmal neu gewandelt, dann gilt Punkt 2;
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

from . import dng, raw
from .db import cache_dir
from .pathutil import name_key


@dataclass
class Note:
    """Ein Bild, das nicht sauber durchlief. Es faellt nie heraus, es wird vermerkt."""
    rel_path: str
    reason: str


def find_raws(shoot: Path, cfg: dict) -> list[Path]:
    """Alle Raws unterhalb des Shootings, ohne die Ordner, die nichts beitragen."""
    skip = tuple(name_key(s) for s in cfg["index"]["skip_folder_prefixes"])
    out: list[Path] = []
    for path in sorted(shoot.rglob("*")):
        if path.is_dir() or path.suffix.upper() not in raw.RAW_SUFFIXES:
            continue
        rel = path.relative_to(shoot)
        if any(name_key(part).startswith(skip) or part == ".fotocull" for part in rel.parts[:-1]):
            continue
        out.append(path)
    return out


def phase_of(rel: Path, cfg: dict) -> str | None:
    """Erstes Pfadsegment unterhalb des Shootings; ``99 Import`` ist keine Phase."""
    if len(rel.parts) < 2:
        return None
    first = rel.parts[0]
    if name_key(first) in {name_key(f) for f in cfg["index"]["phaseless_folders"]}:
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
        out = _to_jpeg(im, px)
    w, h = _jpeg_size(out)
    return out, w or 0, h or 0


def _to_jpeg(img: Image.Image, px: int) -> bytes:
    """Auf lange Kante ``px`` verkleinern (nie vergroessern) und als JPEG q90."""
    img = img.convert("RGB")
    img.thumbnail((px, px), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _sidecar_image(sidecar: Path, px: int):
    """(info, (Bytes, Breite, Hoehe)) aus einem DNG-Sidecar, oder ``(None, Grund)``. Ein
    Sidecar zaehlt nur, wenn es sich lesen laesst und einen dekodierbaren Preview traegt: eine
    abgeschnittene oder preview-lose Datei darf nicht fuer immer wiederverwendet werden.
    Die Lage ist die aus dem IFD0 des DNG (das Standardverfahren fuer Previews aus DNG)."""
    try:
        info = raw.read(sidecar)
    except (raw.NotARawError, OSError) as exc:
        return None, f"nicht lesbar: {exc}"
    if info.preview is None:
        return None, "ohne Preview"
    try:
        return info, make_working_image(info.preview, info.orientation, px)
    except (OSError, ValueError, SyntaxError):
        return None, "Preview nicht dekodierbar"


def _index_one(shoot: Path, path: Path, cfg: dict, cache: Path, sidecar: Path | None,
               stat: os.stat_result | None, fallback: bool = True
               ) -> tuple[dict, list[Note], str]:
    """Liest EXIF und Preview, aus dem DNG-Sidecar, wo es einen gibt, sonst aus dem Raw.
    Der dritte Wert: ``ok`` (aus dem Sidecar), ``bad`` (Sidecar unbrauchbar; mit
    ``fallback=False`` wird dann gar nicht erst das Raw gelesen) oder ``none``."""
    rel = path.relative_to(shoot)
    px = int(cfg["index"]["preview_px"])
    row = {
        "rel_path": rel.as_posix(), "filename": path.name, "phase": phase_of(rel, cfg),
        "captured_at": None, "camera_serial": raw.serial_from_filename(path.name),
        "preview_sha1": None, "width": None, "height": None, "orientation": None,
        "preview_source": None,
        "raw_mtime": stat.st_mtime if stat else None, "raw_size": stat.st_size if stat else None,
    }
    notes: list[Note] = []
    status = "none"
    if sidecar is not None:
        info, got = _sidecar_image(sidecar, px)
        if info is not None:
            out, w, h = got
            row["captured_at"] = info.captured_at
            row["camera_serial"] = info.camera_serial or row["camera_serial"]
            if row["captured_at"] is None:               # selten: EXIF im DNG fehlt
                try:
                    row["captured_at"] = raw.read(path).captured_at
                except (raw.NotARawError, OSError):
                    pass
            _store(cache, row, out, w, h, "adobe-dng")
            return row, notes, "ok"
        notes.append(Note(rel.as_posix(), f"DNG-Sidecar {got}"))
        status = "bad"
        if not fallback:
            return row, notes, status

    # Rueckfall: der eingebettete Preview des Raws.
    try:
        info = raw.read(path)
    except (raw.NotARawError, OSError) as exc:
        return row, notes + [Note(rel.as_posix(), f"nicht lesbar: {exc}")], status
    row["captured_at"] = info.captured_at
    row["orientation"] = info.orientation
    row["camera_serial"] = info.camera_serial or row["camera_serial"]
    if info.preview is None:
        return row, notes + [Note(rel.as_posix(), "nopreview")], status
    try:
        data, w, h = make_working_image(info.preview, info.orientation, px)
    except (OSError, ValueError, SyntaxError):
        return row, notes + [Note(rel.as_posix(), "Preview nicht dekodierbar")], status
    _store(cache, row, data, w, h, "embedded")
    return row, notes, status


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


def _write(con: sqlite3.Connection, known: dict, row: dict, notes: list[Note],
           note_list: list[Note]) -> None:
    """Eine Zeile festschreiben. Hat das Lesen diesmal nichts ergeben (das Netzlaufwerk
    ruckelte), bleibt die alte Zeile samt ihren abgeleiteten Daten, wie sie war. Nur ein
    tatsaechlich anderes neues Arbeitsbild verwirft Technik, Messung, Vektor und Bewertung."""
    prev = known.get(row["rel_path"])
    if row["preview_sha1"] is None and prev is not None and prev["preview_sha1"]:
        note_list.append(Note(row["rel_path"], "Lesen schlug fehl, die vorhandene Zeile bleibt"))
        return
    if prev and row["preview_sha1"] and prev["preview_sha1"] != row["preview_sha1"]:
        _invalidate(con, row["rel_path"])
    con.execute(_UPSERT, row)


def _state(con: sqlite3.Connection, rel: str, st: os.stat_result | None, fp: str | None,
           state: str, note: str = "") -> None:
    con.execute(
        """INSERT INTO dng_state (rel_path, raw_size, raw_mtime, fingerprint, state, note)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(rel_path) DO UPDATE SET raw_size=excluded.raw_size,
             raw_mtime=excluded.raw_mtime, fingerprint=excluded.fingerprint,
             state=excluded.state, note=excluded.note""",
        (rel, st.st_size if st else None, st.st_mtime if st else None, fp, state, note))


def run(
    shoot: Path,
    con: sqlite3.Connection,
    cfg: dict,
    progress: Callable[[int, int, str], None] | None = None,
    retry_failed: bool = False,
) -> tuple[int, list[Note]]:
    """Idempotent. Ein Raw, dessen Arbeitsbild im Cache liegt und das sich seit dem Wandeln
    nicht geaendert hat (Groesse, Zeit, Stand des Converters), wird uebersprungen; ein
    Raw, dessen Wandlung scheiterte, erst wieder, wenn sich eines davon aendert oder
    ``retry_failed`` gesetzt ist. Jeder fertige Aufruf des Converters wird sofort
    festgeschrieben: ein Abbruch bei 90 % kostet bei der Wiederholung nur die letzten 10 %.
    Ohne Converter reicht das vorhandene Bild; mit Converter werden Bilder, die nur aus dem
    eingebetteten Preview stammen, aufgewertet."""
    cache = cache_dir(shoot)
    cache.mkdir(parents=True, exist_ok=True)
    converter = dng.converter_path(cfg)
    fp = dng.fingerprint(cfg, converter) if converter else None

    known = {r["rel_path"]: r for r in con.execute(
        "SELECT rel_path, preview_sha1, orientation, preview_source, raw_mtime, raw_size FROM image")}
    dstate = {r["rel_path"]: r for r in con.execute("SELECT * FROM dng_state")}

    def same(rel: str, st) -> str | None:
        """Der vermerkte Stand dieses Raws, wenn er noch gilt. Ein fertiger Sidecar gilt, solange
        Raw, DNG-Version und Seitenlaenge gleich sind (auch nach einem Update des Converters);
        ein vermerkter Fehler nur, solange auch der Converter derselbe ist."""
        d = dstate.get(rel)
        if not d or st is None or d["raw_size"] != st.st_size or d["raw_mtime"] != st.st_mtime:
            return None
        if d["state"] == "ok":
            return "ok" if dng.params_of(d["fingerprint"]) == dng.params_of(fp) else None
        return d["state"] if d["fingerprint"] == fp else None

    todo: list[tuple[Path, str, os.stat_result | None]] = []
    for path in find_raws(shoot, cfg):
        rel = path.relative_to(shoot).as_posix()
        prev = known.get(rel)
        sha1 = prev["preview_sha1"] if prev else None
        st = _stat(path) if converter else None
        # Ohne orientation neu lesen: aeltere Indizes kennen die Spalte nicht und
        # wuerden Hochformate sonst fuer immer quer zeigen.
        if prev and sha1 and prev["orientation"] and (cache / f"{sha1}.jpg").exists():
            if converter is None:
                continue                  # schon da; ohne Converter gibt es nichts aufzuwerten
            stand = same(rel, st)
            if stand == "ok" and prev["preview_source"] == "adobe-dng":
                continue                  # schon gewandelt, das Raw ist unveraendert
            if stand == "failed" and not retry_failed:
                continue                  # der Versuch scheiterte, nichts hat sich geaendert
        todo.append((path, rel, st))

    notes: list[Note] = []
    if not todo:
        return 0, notes
    if converter is None:
        notes.append(Note("", "Adobe DNG Converter nicht gefunden: Arbeitsbilder aus den "
                              "eingebetteten Previews (Einstellungen › Lokale Modelle)"))
    by_rel = {rel: (path, st) for path, rel, st in todo}
    total, done = len(todo), 0
    threads = cfg["index"]["threads"]

    def finish(items: list[tuple[str, Path | None]], final: bool) -> list[str]:
        """Die Raws ``items`` (rel, Sidecar oder None) zu Zeilen machen und festschreiben.
        Gibt die rel_paths zurueck, deren Sidecar unbrauchbar war und noch einmal gewandelt
        werden soll (nur wenn nicht ``final``)."""
        nonlocal done
        retry: list[str] = []
        with ThreadPoolExecutor(max_workers=threads) as pool:
            futures = [(rel, pool.submit(_index_one, shoot, by_rel[rel][0], cfg, cache, sc,
                                         by_rel[rel][1], final or sc is None))
                       for rel, sc in items]
            for rel, fut in futures:
                row, row_notes, status = fut.result()
                st = by_rel[rel][1]
                if status == "bad" and not final:
                    sc = dng.sidecar_path(shoot, rel)
                    sc.unlink(missing_ok=True)       # abgeschnitten oder ohne Preview: weg damit
                    retry.append(rel)
                    continue
                notes.extend(row_notes)
                _write(con, known, row, row_notes, notes)
                if converter is not None:
                    if status == "ok":
                        _state(con, rel, st, fp, "ok")
                    elif status == "bad":            # auch der zweite Versuch scheiterte
                        _state(con, rel, st, fp, "failed", "Sidecar unbrauchbar")
                done += 1
                if progress and converter is None:
                    progress(done, total, row["filename"])
        con.commit()
        return retry

    if converter is None:
        finish([(rel, None) for _p, rel, _s in todo], True)
        return total, notes

    # Konvertieren, was keinen gueltigen Sidecar hat; jeden fertigen Aufruf sofort verarbeiten.
    need: list[tuple[str, Path]] = []
    reuse: list[tuple[str, Path | None]] = []
    skip: list[tuple[str, Path | None]] = []
    for path, rel, st in todo:
        sc = dng.sidecar_path(shoot, rel)
        stand = same(rel, st)
        if stand == "failed" and not retry_failed:
            skip.append((rel, None))                 # scheiterte, unveraendert: nur der Rueckfall
        elif stand == "ok" and sc.exists():
            reuse.append((rel, sc))
        else:
            sc.unlink(missing_ok=True)
            need.append((rel, path))
    again: list[str] = []
    if skip:
        finish(skip, True)
    if reuse:
        again += finish(reuse, False)

    def handle(got: dict, final: bool) -> list[str]:
        failed = {r: v for r, v in got.items() if isinstance(v, str)}
        aborted = [r for r, v in failed.items() if isinstance(v, dng.LaunchFailed)]
        if aborted:                                  # eine Anmerkung je Aufruf, nichts je Raw vermerkt
            notes.append(Note("", f"{failed[aborted[0]]}; {len(aborted)} Raws nur mit dem "
                                  "eingebetteten Preview, beim naechsten Lauf neu versucht"))
        for rel, why in failed.items():
            if not isinstance(why, dng.LaunchFailed):
                notes.append(Note(rel, f"DNG-Sidecar fehlgeschlagen ({why}); eingebetteter Preview"))
        redo = finish([(r, v) for r, v in got.items() if isinstance(v, Path)], final)
        finish([(rel, None) for rel in failed], True)
        for rel, why in failed.items():
            if not isinstance(why, dng.LaunchFailed):   # ein Startfehler ist kein Merkmal der Datei
                _state(con, rel, by_rel[rel][1], fp, "failed", str(why))
        con.commit()
        return redo

    if need:
        dng.convert(shoot, need, cfg, progress, lambda got: again.extend(handle(got, False)))
    if again:                                        # unbrauchbare Sidecars: einmal neu, dann Rueckfall
        dng.convert(shoot, [(rel, by_rel[rel][0]) for rel in again], cfg, progress,
                    lambda got: handle(got, True))
    return total, notes
