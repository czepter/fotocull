"""Synthetische ARWs. Ohne sie haengt jeder Test an einem NAS."""

from __future__ import annotations

import io
import struct
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from fotocull import db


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
    """Kein Test fasst ``~/.fotocull`` an. Ohne das legt jeder Lauf einen
    Index fuer sein tmp-Shooting im echten Heimatverzeichnis an."""
    monkeypatch.setattr(db, "STATE", tmp_path / "state")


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
