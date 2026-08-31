"""Liest aus einer ARW nur, was gebraucht wird: den eingebetteten Preview und
ein paar EXIF-Felder.

Die volle Datei wird nie dekodiert (Design, Abschnitt 3): rund 50 MB gegen
0,33 MB, Faktor 150. Es sind ein paar Zeilen ``struct.unpack`` statt einer
Systemabhaengigkeit auf exiftool oder libraw.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path

TAG_SUBIFD = 0x014A
TAG_EXIF_IFD = 0x8769
TAG_JPEG_START = 0x0201
TAG_JPEG_LENGTH = 0x0202
TAG_DATETIME_ORIGINAL = 0x9003
TAG_BODY_SERIAL = 0xA431
TAG_MODEL = 0x0110
TAG_ORIENTATION = 0x0112

# TIFF-Typgroessen, indiziert mit dem Typcode aus dem Feld.
TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}


class NotARawError(ValueError):
    """Datei ist kein lesbares TIFF/ARW."""


@dataclass
class RawInfo:
    preview: bytes | None
    captured_at: str | None      # ISO 8601
    camera_serial: str | None
    model: str | None
    orientation: int | None      # EXIF 1..8, wie die Kamera das Bild gedreht sehen will


def _read_ifd(buf: bytes, offset: int, bo: str) -> tuple[dict[int, tuple[int, int, int]], int]:
    """Ein IFD als {tag: (typ, anzahl, wert_oder_offset)} plus Offset des naechsten."""
    if offset <= 0 or offset + 2 > len(buf):
        return {}, 0
    (count,) = struct.unpack_from(bo + "H", buf, offset)
    fields: dict[int, tuple[int, int, int]] = {}
    pos = offset + 2
    for _ in range(count):
        if pos + 12 > len(buf):
            break
        tag, typ, num = struct.unpack_from(bo + "HHI", buf, pos)
        size = TYPE_SIZE.get(typ, 0) * num
        if size <= 4:
            value = pos + 8               # Wert steht im Feld selbst
            fields[tag] = (typ, num, value)
        else:
            (ptr,) = struct.unpack_from(bo + "I", buf, pos + 8)
            fields[tag] = (typ, num, ptr)
        pos += 12
    next_off = 0
    if pos + 4 <= len(buf):
        (next_off,) = struct.unpack_from(bo + "I", buf, pos)
    return fields, next_off


def _int(buf: bytes, field: tuple[int, int, int], bo: str) -> int | None:
    typ, num, at = field
    if num < 1 or at + 4 > len(buf):
        return None
    if typ == 3:
        return struct.unpack_from(bo + "H", buf, at)[0]
    if typ in (4, 9):
        return struct.unpack_from(bo + "I", buf, at)[0]
    return None


def _ascii(buf: bytes, field: tuple[int, int, int], bo: str) -> str | None:
    _typ, num, at = field
    if at + num > len(buf):
        return None
    raw = buf[at:at + num].split(b"\x00", 1)[0]
    text = raw.decode("ascii", "replace").strip()
    return text or None


def _exif_datetime(value: str | None) -> str | None:
    """``2026:07:12 14:22:07`` -> ``2026-07-12T14:22:07``."""
    if not value or len(value) < 19:
        return None
    date, _, time = value.partition(" ")
    return f"{date.replace(':', '-')}T{time}" if time else None


def read(path: Path, header_bytes: int = 1 << 20) -> RawInfo:
    """Preview und EXIF lesen. Liest den Kopf der Datei plus den Preview selbst.

    Der Preview liegt bei Sony in IFD1 oder einem SubIFD; welches, ist nicht
    garantiert. Gesammelt werden deshalb alle 0x0201/0x0202-Paare und das
    laengste gewinnt — der kleine Thumbnail verliert damit gegen den grossen.
    """
    with path.open("rb") as fh:
        head = fh.read(header_bytes)
        if len(head) < 8:
            raise NotARawError(f"{path.name}: zu kurz")
        if head[:2] == b"II":
            bo = "<"
        elif head[:2] == b"MM":
            bo = ">"
        else:
            raise NotARawError(f"{path.name}: kein TIFF-Header")
        magic, first = struct.unpack_from(bo + "HI", head, 2)
        if magic != 42:
            raise NotARawError(f"{path.name}: TIFF-Magic {magic}, erwartet 42")

        ifd0, next_off = _read_ifd(head, first, bo)
        ifds = [ifd0]
        seen = {first}
        # IFD1 und alle SubIFDs mitnehmen; dort liegt der grosse Preview.
        while next_off and next_off not in seen and len(ifds) < 8:
            seen.add(next_off)
            fields, next_off = _read_ifd(head, next_off, bo)
            ifds.append(fields)
        if TAG_SUBIFD in ifd0:
            typ, num, at = ifd0[TAG_SUBIFD]
            for i in range(min(num, 8)):
                if at + 4 * i + 4 > len(head):
                    break
                (sub,) = struct.unpack_from(bo + "I", head, at + 4 * i)
                if sub and sub not in seen:
                    seen.add(sub)
                    fields, _ = _read_ifd(head, sub, bo)
                    ifds.append(fields)

        best: tuple[int, int] = (0, 0)   # (laenge, offset)
        for fields in ifds:
            if TAG_JPEG_START in fields and TAG_JPEG_LENGTH in fields:
                start = _int(head, fields[TAG_JPEG_START], bo)
                length = _int(head, fields[TAG_JPEG_LENGTH], bo)
                if start and length and length > best[0]:
                    best = (length, start)

        preview = None
        if best[0]:
            fh.seek(best[1])
            data = fh.read(best[0])
            if data[:2] == b"\xff\xd8":       # SOI, sonst ist es kein JPEG
                preview = data

        captured_at = serial = model = None
        exif_ptr = _int(head, ifd0[TAG_EXIF_IFD], bo) if TAG_EXIF_IFD in ifd0 else None
        if exif_ptr:
            exif, _ = _read_ifd(head, exif_ptr, bo)
            if TAG_DATETIME_ORIGINAL in exif:
                captured_at = _exif_datetime(_ascii(head, exif[TAG_DATETIME_ORIGINAL], bo))
            if TAG_BODY_SERIAL in exif:
                serial = _ascii(head, exif[TAG_BODY_SERIAL], bo)
        if TAG_MODEL in ifd0:
            model = _ascii(head, ifd0[TAG_MODEL], bo)
        # Der eingebettete Preview traegt selbst kein EXIF. Die Lage steht nur
        # hier im IFD0 der ARW und muss mitgenommen werden, sonst liegen
        # Hochformate in der Oberflaeche quer.
        orientation = _int(head, ifd0[TAG_ORIENTATION], bo) if TAG_ORIENTATION in ifd0 else None
        if orientation not in range(1, 9):
            orientation = None

    return RawInfo(preview=preview, captured_at=captured_at, camera_serial=serial,
                   model=model, orientation=orientation)


def serial_from_filename(name: str) -> str | None:
    """``ILCE-7M4_06644679_DSC04079.ARW`` -> ``06644679``.

    Rueckfall, wenn die Kamera keine Seriennummer ins EXIF schreibt. Die Trennung
    der zwei Bodies haengt daran (Design, Stufe 2).
    """
    parts = Path(name).stem.split("_")
    if len(parts) >= 3 and parts[1].isdigit():
        return parts[1]
    return None
