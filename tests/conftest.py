"""Synthetische ARWs. Ohne sie haengt jeder Test an einem NAS."""

from __future__ import annotations

import io
import os
import struct
import sys
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from fotocull import config, db


def make_exe(path: Path, python_source: str) -> Path:
    """Ein ausfuehrbares Programm aus Python-Quelltext. POSIX: ein Skript mit Shebang. Windows kennt
    keine Shebangs: ein ``.py`` daneben und ein ``.cmd``, das ``sys.executable`` damit aufruft.
    Gibt den Pfad zurueck, der sich starten laesst (unter Windows mit ``.cmd``)."""
    if sys.platform == "win32":
        script = path.with_name(path.name + ".py")
        script.write_text(python_source, encoding="utf-8")
        cmd = path.with_name(path.name + ".cmd")
        cmd.write_bytes(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n'.encode("utf-8"))
        return cmd
    path.write_text(f"#!{sys.executable}\n{python_source}", encoding="utf-8")
    path.chmod(0o755)
    return path


def pid_alive(pid: int) -> bool:
    """Lebt der Prozess? (``os.kill(pid, 0)`` gibt es unter Windows nicht: dort beendete es ihn.)"""
    if sys.platform == "win32":
        import ctypes

        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, pid)          # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(k32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:                                  # ein Zombie zaehlt als tot
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except OSError:
        return True


def make_jpeg(width: int = 1616, height: int = 1080, seed: int = 0,
              faces: int = 0) -> bytes:
    im = Image.new("RGB", (width, height), (120 + seed * 7 % 90, 110, 100))
    d = ImageDraw.Draw(im)
    for i in range(6 + seed % 4):
        x = (i * 137 + seed * 53) % max(1, width - 200)
        y = (i * 91 + seed * 29) % max(1, height - 200)
        d.rectangle((x, y, x + 160, y + 120), fill=(40 + i * 25, 90, 150 - i * 10))
    for f in range(faces):
        cx = 300 + f * 400
        d.ellipse((cx, 300, cx + 220, 560), fill=(238, 205, 180))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def build_arw(path: Path, preview: bytes, captured: str = "2026:07:12 14:22:07",
              serial: str = "06644679", thumb: bytes | None = None,
              orientation: int = 1) -> Path:
    """Ein kleines, echtes TIFF: IFD0 mit ExifIFD und SubIFD, im SubIFD der grosse
    Preview, in IFD1 ein kleiner Thumbnail. Genau die Struktur, an der sich der
    Parser bewaehren muss."""
    bo = "<"
    thumb = thumb if thumb is not None else make_jpeg(160, 120, 9)

    header = struct.pack(bo + "2sHI", b"II", 42, 8)
    blobs = bytearray()
    # Platzhalter-Layout: erst alle IFDs schreiben, dann die Daten dahinter.
    def ifd(entries: list[tuple[int, int, int, int]], next_off: int) -> bytes:
        out = struct.pack(bo + "H", len(entries))
        for tag, typ, count, value in sorted(entries):
            out += struct.pack(bo + "HHII", tag, typ, count, value)
        return out + struct.pack(bo + "I", next_off)

    # Groessen vorausberechnen
    n0, n_exif, n_sub, n1 = 5, 2, 2, 2
    off0 = 8
    off_exif = off0 + 2 + 12 * n0 + 4
    off_sub = off_exif + 2 + 12 * n_exif + 4
    off1 = off_sub + 2 + 12 * n_sub + 4
    data_start = off1 + 2 + 12 * n1 + 4

    date_bytes = captured.encode("ascii") + b"\x00"
    serial_bytes = serial.encode("ascii") + b"\x00"
    off_date = data_start
    off_serial = off_date + len(date_bytes)
    off_preview = off_serial + len(serial_bytes)
    off_thumb = off_preview + len(preview)

    ifd0 = ifd([
        (0x0110, 2, 6, 0),                     # Model, Wert egal
        (0x014A, 4, 1, off_sub),               # SubIFDs
        (0x8769, 4, 1, off_exif),              # ExifIFD
        (0x0201, 4, 1, off_thumb),             # kleiner Preview in IFD0
        (0x0112, 3, 1, orientation),           # Lage, SHORT im Feld selbst
    ], off1)
    exif = ifd([
        (0x9003, 2, len(date_bytes), off_date),
        (0xA431, 2, len(serial_bytes), off_serial),
    ], 0)
    sub = ifd([
        (0x0201, 4, 1, off_preview),           # der grosse Preview
        (0x0202, 4, 1, len(preview)),
    ], 0)
    ifd1 = ifd([
        (0x0201, 4, 1, off_thumb),
        (0x0202, 4, 1, len(thumb)),
    ], 0)

    blob = header + ifd0 + exif + sub + ifd1
    assert len(blob) == data_start, (len(blob), data_start)
    blob += date_bytes + serial_bytes + preview + thumb
    path.write_bytes(blob)
    return path


@pytest.fixture(autouse=True)
def state_im_tmp(tmp_path: Path, monkeypatch) -> None:
    """Kein Test fasst ``~/.fotocull`` oder die echte Benutzerkonfiguration an. Ohne das legt jeder
    Lauf einen Index fuer sein tmp-Shooting im echten Heimatverzeichnis an. Heimatverzeichnis:
    HOME (POSIX) und USERPROFILE (Windows)."""
    monkeypatch.setattr(db, "STATE", tmp_path / "state")
    monkeypatch.setattr(config, "USER_CONFIG", tmp_path / "user-config" / "fotocull.toml")
    home = tmp_path / "iso-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))


@pytest.fixture
def shoot(tmp_path: Path) -> Path:
    root = tmp_path / "2026" / "08 Test Hochzeit"
    (root / "01 Trauung").mkdir(parents=True)
    (root / "02 Sektempfang").mkdir()
    (root / "Neuer Ordner").mkdir()
    (root / "Neuer Ordner" / "ILCE-7M4_06644679_DSC09999.ARW").write_bytes(b"kaputt")

    base = make_jpeg(seed=1, faces=1)
    # Serie: drei fast gleiche Bilder in derselben Sekunde, ein Body.
    for i in range(3):
        build_arw(root / "01 Trauung" / f"ILCE-7M4_06644679_DSC0407{i}.ARW",
                  make_jpeg(seed=1, faces=1), f"2026:07:12 14:22:0{7 + i}")
    # Zweiter Body, gleiche Sekunde, anderes Motiv.
    build_arw(root / "01 Trauung" / "ILCE-7M3_04918822_DSC02311.ARW",
              make_jpeg(seed=42, faces=2), "2026:07:12 14:22:07", serial="04918822")
    for i in range(2):
        build_arw(root / "02 Sektempfang" / f"ILCE-7M4_06644679_DSC0510{i}.ARW",
                  make_jpeg(seed=20 + i * 9), f"2026:07:12 15:1{i}:00")
    return root


# --- Canon und Adobe -------------------------------------------------------
# CR2 und DNG sind ebenfalls TIFF, legen den Preview aber als Bildstreifen ab.
# Beide Bauten enthalten deshalb absichtlich ein zweites, groesseres "JPEG" mit
# Photometric CFA: das sind die Sensordaten, und der Parser muss sie liegen
# lassen. Ohne diese Falle wuerde der Test einen kaputten Parser bestehen.

def _ifd(entries: list[tuple[int, int, int, int]], next_off: int, bo: str = "<") -> bytes:
    out = struct.pack(bo + "H", len(entries))
    for tag, typ, count, value in sorted(entries):
        out += struct.pack(bo + "HHII", tag, typ, count, value)
    return out + struct.pack(bo + "I", next_off)


def _ifd_size(n: int) -> int:
    return 2 + 12 * n + 4


def _sensor_blob(laenge: int) -> bytes:
    """Verlustfreies JPEG, wie es Canon und Adobe fuer die Sensordaten nutzen:
    faengt genau wie ein Preview mit SOI an, SOF3 statt SOF0."""
    return b"\xff\xd8\xff\xc3" + b"\x11" * (laenge - 4)


def build_cr2(path: Path, preview: bytes, captured: str = "2026:07:12 14:22:07",
              serial: str = "042021000123", orientation: int = 1,
              model: str = "Canon EOS 5D Mark IV") -> Path:
    """IFD0 traegt den grossen Preview als Streifen, IFD1 den Thumbnail,
    IFD3 die Sensordaten. Genau der Aufbau einer echten CR2."""
    bo = "<"
    thumb = make_jpeg(160, 120, 9)
    sensor = _sensor_blob(len(preview) * 2)

    off0 = 8
    off1 = off0 + _ifd_size(7)
    off3 = off1 + _ifd_size(2)
    off_exif = off3 + _ifd_size(4)
    data = off_exif + _ifd_size(2)

    model_b = model.encode("ascii") + b"\x00"
    date_b = captured.encode("ascii") + b"\x00"
    serial_b = serial.encode("ascii") + b"\x00"
    off_model = data
    off_date = off_model + len(model_b)
    off_serial = off_date + len(date_b)
    off_preview = off_serial + len(serial_b)
    off_thumb = off_preview + len(preview)
    off_sensor = off_thumb + len(thumb)

    blob = struct.pack(bo + "2sHI", b"II", 42, 8)
    blob += _ifd([
        (0x0110, 2, len(model_b), off_model),
        (0x0112, 3, 1, orientation),
        (0x0103, 3, 1, 6),                     # Compression: altes JPEG
        (0x0106, 3, 1, 6),                     # Photometric: YCbCr
        (0x0111, 4, 1, off_preview),           # StripOffsets
        (0x0117, 4, 1, len(preview)),          # StripByteCounts
        (0x8769, 4, 1, off_exif),
    ], off1, bo)
    blob += _ifd([
        (0x0201, 4, 1, off_thumb),
        (0x0202, 4, 1, len(thumb)),
    ], off3, bo)
    blob += _ifd([
        (0x0103, 3, 1, 6),
        (0x0106, 3, 1, 32803),                 # Photometric: CFA, also Sensor
        (0x0111, 4, 1, off_sensor),
        (0x0117, 4, 1, len(sensor)),
    ], 0, bo)
    blob += _ifd([
        (0x9003, 2, len(date_b), off_date),
        (0xA431, 2, len(serial_b), off_serial),
    ], 0, bo)
    assert len(blob) == data, (len(blob), data)
    blob += model_b + date_b + serial_b + preview + thumb + sensor
    path.write_bytes(blob)
    return path


def build_dng(path: Path, preview: bytes, captured: str = "2026:07:12 14:22:07",
              serial: str = "A72K01234", orientation: int = 1,
              model: str = "ILCE-7M4") -> Path:
    """IFD0 verweist auf zwei SubIFDs: Sensordaten und Preview, in dieser
    Reihenfolge - wie Adobe sie schreibt."""
    bo = "<"
    sensor = _sensor_blob(len(preview) * 2)

    off0 = 8
    off_sensor_ifd = off0 + _ifd_size(4)
    off_prev_ifd = off_sensor_ifd + _ifd_size(4)
    off_exif = off_prev_ifd + _ifd_size(4)
    data = off_exif + _ifd_size(2)

    off_subptr = data
    model_b = model.encode("ascii") + b"\x00"
    off_model = off_subptr + 8
    date_b = captured.encode("ascii") + b"\x00"
    off_date = off_model + len(model_b)
    serial_b = serial.encode("ascii") + b"\x00"
    off_serial = off_date + len(date_b)
    off_preview = off_serial + len(serial_b)
    off_sensor = off_preview + len(preview)

    blob = struct.pack(bo + "2sHI", b"II", 42, 8)
    blob += _ifd([
        (0x0110, 2, len(model_b), off_model),
        (0x0112, 3, 1, orientation),
        (0x014A, 4, 2, off_subptr),            # SubIFDs
        (0x8769, 4, 1, off_exif),
    ], 0, bo)
    blob += _ifd([
        (0x0103, 3, 1, 7),                     # Compression: JPEG
        (0x0106, 3, 1, 32803),                 # Photometric: CFA
        (0x0111, 4, 1, off_sensor),
        (0x0117, 4, 1, len(sensor)),
    ], 0, bo)
    blob += _ifd([
        (0x0103, 3, 1, 7),
        (0x0106, 3, 1, 6),                     # Photometric: YCbCr, der Preview
        (0x0111, 4, 1, off_preview),
        (0x0117, 4, 1, len(preview)),
    ], 0, bo)
    blob += _ifd([
        (0x9003, 2, len(date_b), off_date),
        (0xA431, 2, len(serial_b), off_serial),
    ], 0, bo)
    assert len(blob) == data, (len(blob), data)
    blob += struct.pack(bo + "II", off_sensor_ifd, off_prev_ifd)
    blob += model_b + date_b + serial_b + preview + sensor
    path.write_bytes(blob)
    return path


def _tiff_block(entries: list[tuple[int, int, object]], bo: str = "<") -> bytes:
    """Kleines TIFF mit genau einem IFD - das Format der CR3-Boxen CMT1/CMT2."""
    data = 8 + _ifd_size(len(entries))
    felder, blobs = [], b""
    for tag, typ, value in entries:
        if isinstance(value, bytes):
            felder.append((tag, typ, len(value), data + len(blobs)))
            blobs += value
        else:
            felder.append((tag, typ, 1, value))
    return struct.pack(bo + "2sHI", b"II", 42, 8) + _ifd(felder, 0, bo) + blobs


def build_cr3(path: Path, preview: bytes, captured: str = "2026:07:12 14:22:07",
              serial: str = "042021000123", orientation: int = 1,
              model: str = "Canon EOS R5") -> Path:
    """ISO-BMFF: ftyp, moov mit der Canon-uuid (CMT1/CMT2/THMB), dann mdat und
    ganz am Ende die uuid mit PRVW. Der grosse Preview steht also hinter den
    Bilddaten - der Parser darf mdat trotzdem nicht lesen."""
    def box(typ: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload) + 8) + typ + payload

    thumb = make_jpeg(160, 120, 9)
    cmt1 = _tiff_block([(0x0110, 2, model.encode("ascii") + b"\x00"),
                        (0x0112, 3, orientation)])
    cmt2 = _tiff_block([(0x9003, 2, captured.encode("ascii") + b"\x00"),
                        (0xA431, 2, serial.encode("ascii") + b"\x00")])
    canon = box(b"uuid", b"\x85\xc0\xb6\x87\x82\x0f\x11\xe0\x81\x11\xf4\xceF+jH"
                + box(b"CNCV", b"CanonCR3_001/00.09.00")
                + box(b"CMT1", cmt1) + box(b"CMT2", cmt2)
                + box(b"THMB", b"\x00" * 12 + thumb))
    vorschau = box(b"uuid", b"\xea\xf4+^\x1c\x98K\x88\xb9\xfb\xb7\xdc@nM\x16"
                   + box(b"PRVW", b"\x00" * 16 + preview))
    path.write_bytes(box(b"ftyp", b"crx isom")
                     + box(b"moov", box(b"mvhd", b"\x00" * 100) + canon)
                     + box(b"mdat", b"\x00" * 4096)
                     + vorschau)
    return path


# --- Messung (Stufe 1b) ----------------------------------------------------

def make_scene(width: int = 1616, height: int = 1080, seed: int = 0) -> Image.Image:
    """Ein Bild mit Struktur: Verlauf, Flaechen, Rauschen. Reine Farbflaechen
    geben jedem Modell dieselbe Zahl und pruefen nichts."""
    import numpy as np

    rng = np.random.default_rng(seed)
    y, x = np.mgrid[0:height, 0:width]
    base = np.stack([x / width * 200, y / height * 180, (x + y) / (width + height) * 220], -1)
    im = Image.fromarray(np.clip(base + rng.normal(0, 6, base.shape), 0, 255).astype("uint8"))
    d = ImageDraw.Draw(im)
    for i in range(5):
        cx, cy = (seed * 97 + i * 331) % (width - 300) + 100, (seed * 53 + i * 197) % (height - 300) + 100
        d.ellipse((cx, cy, cx + 220, cy + 180), fill=(230 - i * 30, 90 + i * 25, 60))
    return im


@pytest.fixture
def previews(tmp_path: Path, shoot: Path):
    """Ein indiziertes Shooting mit echten Previews im Cache (ohne Raws), damit
    Stufe 1b ohne Index-Lauf getestet werden kann. Gibt (shoot, con, ids) zurueck."""
    import hashlib

    con = db.connect(shoot)
    ids = []
    cache = db.cache_dir(shoot)
    cache.mkdir(parents=True, exist_ok=True)
    for i in range(4):
        im = make_scene(640, 432, seed=i)
        sha = hashlib.sha1(f"p{i}".encode()).hexdigest()
        im.save(cache / f"{sha}.jpg", quality=90)
        cur = con.execute(
            "INSERT INTO image (rel_path, filename, preview_sha1, width, height) VALUES (?, ?, ?, 640, 432)",
            (f"01 Trauung/IMG_{i}.ARW", f"IMG_{i}.ARW", sha))
        ids.append(cur.lastrowid)
    con.commit()
    yield shoot, con, ids
    con.close()
