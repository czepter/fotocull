"""Liest aus einer Raw-Datei nur, was gebraucht wird: den eingebetteten Preview
und ein paar EXIF-Felder.

Die volle Datei wird nie dekodiert (Design, Abschnitt 3): rund 50 MB gegen
0,33 MB, Faktor 150. Es sind ein paar Zeilen ``struct.unpack`` statt einer
Systemabhaengigkeit auf exiftool oder libraw.

Vier Formate, zwei Container:

* ARW, CR2, DNG sind TIFF. Ein IFD-Parser reicht fuer alle drei; sie legen den
  Preview nur unterschiedlich ab (siehe ``_jpeg_pointers``).
* CR3 ist ISO-BMFF, derselbe Box-Container wie MP4. Dafuer laeuft ein zweiter,
  kurzer Parser, der genau vier Boxen sucht.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path

RAW_SUFFIXES = (".ARW", ".CR2", ".CR3", ".DNG")

TAG_COMPRESSION = 0x0103
TAG_PHOTOMETRIC = 0x0106
TAG_STRIP_OFFSETS = 0x0111
TAG_STRIP_BYTES = 0x0117
TAG_SUBIFD = 0x014A
TAG_EXIF_IFD = 0x8769
TAG_JPEG_START = 0x0201
TAG_JPEG_LENGTH = 0x0202
TAG_DATETIME_ORIGINAL = 0x9003
TAG_BODY_SERIAL = 0xA431
TAG_MODEL = 0x0110
TAG_ORIENTATION = 0x0112

# Photometric der Sensordaten: CFA und LinearRaw. Deren Streifen sind bei CR2
# und DNG ebenfalls JPEG (verlustfrei, SOF3) und um ein Vielfaches groesser als
# der Preview - ohne diese Sperre gewinnt das Raw-Bild und nichts zeigt es an.
PHOTOMETRIC_SENSOR = (32803, 34892)
# 6 = altes JPEG (CR2), 7 = JPEG (DNG). Alles andere ist kein Preview.
COMPRESSION_JPEG = (6, 7)

# TIFF-Typgroessen, indiziert mit dem Typcode aus dem Feld.
TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8}

# CR3: die vier Boxen, in denen Preview und EXIF stehen. THMB ist der Rueckfall,
# wenn PRVW fehlt (manche Kameras schreiben nur den kleinen).
CR3_BOXES = (b"CMT1", b"CMT2", b"PRVW", b"THMB")
CR3_MAX_BOX = 32 << 20        # groesser ist keine dieser Boxen, das waere mdat
# Ein IFD mit mehr Feldern ist kaputt; ohne Deckel liest ein Zufallswert Megabyte.
MAX_IFD_FELDER = 1024


class NotARawError(ValueError):
    """Datei ist kein lesbares Raw."""


@dataclass
class RawInfo:
    preview: bytes | None
    captured_at: str | None      # ISO 8601
    camera_serial: str | None
    model: str | None
    orientation: int | None      # EXIF 1..8, wie die Kamera das Bild gedreht sehen will


class _Quelle:
    """Bytes an beliebiger Stelle der Datei, mit einem Fenster als Puffer.

    Ein DNG legt seine SubIFDs hinter die Bilddaten - in einer 47-MB-Datei bei
    Byte 24 500 000. Ein fester Kopf von einem Megabyte trifft sie nicht, und
    die ganze Datei zu lesen ist genau das, was hier nie passieren soll. Also
    wird gesucht, was gebraucht wird; das Fenster faengt die Nachbarschaft mit,
    weil IFDs und ihre Werte beieinander liegen.
    """

    fenster = 1 << 16

    def __init__(self, fh, size: int) -> None:
        self.fh, self.size = fh, size
        self._von = self._bis = 0
        self._puffer = b""

    def at(self, offset: int, laenge: int) -> bytes:
        """``laenge`` Bytes ab ``offset``; ``b""``, wenn sie nicht da sind."""
        if offset < 0 or laenge <= 0 or offset + laenge > self.size:
            return b""
        if laenge > self.fenster:                 # Preview, am Puffer vorbei
            self.fh.seek(offset)
            daten = self.fh.read(laenge)
            return daten if len(daten) == laenge else b""
        if not (self._von <= offset and offset + laenge <= self._bis):
            self.fh.seek(offset)
            self._puffer = self.fh.read(min(self.fenster, self.size - offset))
            self._von, self._bis = offset, offset + len(self._puffer)
            if len(self._puffer) < laenge:
                return b""
        i = offset - self._von
        return self._puffer[i:i + laenge]


class _Block:
    """Dieselbe Schnittstelle fuer einen TIFF-Block, der schon im Speicher liegt
    (CMT1 und CMT2 einer CR3)."""

    def __init__(self, daten: bytes) -> None:
        self.daten, self.size = daten, len(daten)

    def at(self, offset: int, laenge: int) -> bytes:
        if offset < 0 or laenge <= 0 or offset + laenge > self.size:
            return b""
        return self.daten[offset:offset + laenge]


# Ein Feld ist (typ, anzahl, wert): der Wert sind entweder die vier Bytes aus
# dem Feld selbst oder der Offset, an dem er steht.
Feld = tuple[int, int, "bytes | int"]


def _read_ifd(q, offset: int, bo: str) -> tuple[dict[int, Feld], int]:
    """Ein IFD als {tag: Feld} plus Offset des naechsten."""
    kopf = q.at(offset, 2)
    if len(kopf) < 2:
        return {}, 0
    (count,) = struct.unpack(bo + "H", kopf)
    count = min(count, MAX_IFD_FELDER)
    roh = q.at(offset + 2, 12 * count)
    fields: dict[int, Feld] = {}
    for i in range(len(roh) // 12):
        tag, typ, num = struct.unpack_from(bo + "HHI", roh, 12 * i)
        wert = roh[12 * i + 8:12 * i + 12]
        if TYPE_SIZE.get(typ, 0) * num > 4:
            (wert,) = struct.unpack(bo + "I", wert)     # Offset statt Wert
        fields[tag] = (typ, num, wert)
    weiter = q.at(offset + 2 + 12 * count, 4)
    return fields, struct.unpack(bo + "I", weiter)[0] if len(weiter) == 4 else 0


def _wert(q, field: Feld, laenge: int) -> bytes:
    _typ, _num, wert = field
    if isinstance(wert, bytes):
        return wert[:laenge]
    return q.at(wert, laenge)


def _int(q, field: Feld, bo: str) -> int | None:
    typ, num, _ = field
    if num < 1:
        return None
    if typ == 3:
        daten = _wert(q, field, 2)
        return struct.unpack(bo + "H", daten)[0] if len(daten) == 2 else None
    if typ in (4, 9):
        daten = _wert(q, field, 4)
        return struct.unpack(bo + "I", daten)[0] if len(daten) == 4 else None
    return None


def _longs(q, field: Feld, bo: str, maximal: int = 8) -> list[int]:
    """Ein LONG-Array, etwa die SubIFD-Zeiger."""
    _typ, num, _ = field
    n = min(num, maximal)
    daten = _wert(q, field, 4 * n)
    return [struct.unpack_from(bo + "I", daten, 4 * i)[0] for i in range(len(daten) // 4)]


def _tag_int(q, fields: dict[int, Feld], tag: int, bo: str) -> int | None:
    return _int(q, fields[tag], bo) if tag in fields else None


def _ascii(q, field: Feld, bo: str) -> str | None:
    _typ, num, _ = field
    daten = _wert(q, field, num)
    if not daten:
        return None
    text = daten.split(b"\x00", 1)[0].decode("ascii", "replace").strip()
    return text or None


def _tag_ascii(q, fields: dict[int, Feld], tag: int, bo: str) -> str | None:
    return _ascii(q, fields[tag], bo) if tag in fields else None


def _exif_datetime(value: str | None) -> str | None:
    """``2026:07:12 14:22:07`` -> ``2026-07-12T14:22:07``."""
    if not value or len(value) < 19:
        return None
    date, _, time = value.partition(" ")
    return f"{date.replace(':', '-')}T{time}" if time else None


def _jpeg_pointers(q, fields: dict[int, Feld], bo: str) -> list[tuple[int, int]]:
    """Alle (laenge, offset) eines IFD, hinter denen ein anzeigbares JPEG liegt.

    Sony legt den Preview unter JPEGInterchangeFormat ab (0x0201/0x0202), Canon
    und Adobe als Bildstreifen des IFD (0x0111/0x0117). Bei den Streifen muss
    aussortiert werden: dieselben Tags zeigen im Raw-IFD auf die Sensordaten.
    """
    out: list[tuple[int, int]] = []
    start = _tag_int(q, fields, TAG_JPEG_START, bo)
    length = _tag_int(q, fields, TAG_JPEG_LENGTH, bo)
    if start and length:
        out.append((length, start))

    if TAG_STRIP_OFFSETS in fields and TAG_STRIP_BYTES in fields:
        einzeln = fields[TAG_STRIP_OFFSETS][1] == 1 and fields[TAG_STRIP_BYTES][1] == 1
        photometric = _tag_int(q, fields, TAG_PHOTOMETRIC, bo)
        compression = _tag_int(q, fields, TAG_COMPRESSION, bo)
        start = _tag_int(q, fields, TAG_STRIP_OFFSETS, bo)
        length = _tag_int(q, fields, TAG_STRIP_BYTES, bo)
        # Mehrere Streifen waeren ein Array von Offsets und kein zusammen-
        # haengendes JPEG; solche IFDs tragen nie den Preview.
        if (einzeln and start and length
                and compression in COMPRESSION_JPEG
                and photometric not in PHOTOMETRIC_SENSOR):
            out.append((length, start))
    return out


def _read_tiff(q, name: str) -> RawInfo:
    """ARW, CR2, DNG. Liest die IFDs und den Preview, sonst nichts.

    Wo der Preview liegt, ist nicht garantiert: IFD1, ein SubIFD oder IFD0.
    Gesammelt werden deshalb alle Kandidaten aus allen IFDs, und der laengste
    gewinnt - der kleine Thumbnail verliert damit gegen den grossen Preview.
    """
    kopf = q.at(0, 8)
    if kopf[:2] == b"II":
        bo = "<"
    elif kopf[:2] == b"MM":
        bo = ">"
    else:
        raise NotARawError(f"{name}: kein TIFF-Header")
    magic, first = struct.unpack_from(bo + "HI", kopf, 2)
    if magic != 42:
        raise NotARawError(f"{name}: TIFF-Magic {magic}, erwartet 42")

    ifd0, next_off = _read_ifd(q, first, bo)
    ifds = [ifd0]
    seen = {first}
    # IFD1..n und alle SubIFDs mitnehmen; dort liegt der grosse Preview.
    while next_off and next_off not in seen and len(ifds) < 8:
        seen.add(next_off)
        fields, next_off = _read_ifd(q, next_off, bo)
        ifds.append(fields)
    if TAG_SUBIFD in ifd0:
        for sub in _longs(q, ifd0[TAG_SUBIFD], bo):
            if sub and sub not in seen:
                seen.add(sub)
                fields, _ = _read_ifd(q, sub, bo)
                ifds.append(fields)

    kandidaten = sorted({p for fields in ifds for p in _jpeg_pointers(q, fields, bo)},
                        reverse=True)
    preview = None
    for length, start in kandidaten[:4]:
        data = q.at(start, length)
        if data[:2] == b"\xff\xd8":            # SOI, sonst ist es kein JPEG
            preview = data
            break

    captured_at = serial = None
    exif_ptr = _tag_int(q, ifd0, TAG_EXIF_IFD, bo)
    if exif_ptr:
        exif, _ = _read_ifd(q, exif_ptr, bo)
        captured_at = _exif_datetime(_tag_ascii(q, exif, TAG_DATETIME_ORIGINAL, bo))
        serial = _tag_ascii(q, exif, TAG_BODY_SERIAL, bo)
    model = _tag_ascii(q, ifd0, TAG_MODEL, bo)
    # Der eingebettete Preview traegt selbst kein EXIF. Die Lage steht nur hier
    # im IFD0 des Raws und muss mitgenommen werden, sonst liegen Hochformate in
    # der Oberflaeche quer.
    orientation = _tag_int(q, ifd0, TAG_ORIENTATION, bo)
    if orientation not in range(1, 9):
        orientation = None
    return RawInfo(preview=preview, captured_at=captured_at, camera_serial=serial,
                   model=model, orientation=orientation)


def _walk_boxes(fh, start: int, end: int, out: dict[bytes, bytes], depth: int = 0) -> None:
    """BMFF-Boxen absuchen und die aus ``CR3_BOXES`` einsammeln.

    Abgestiegen wird nur in ``moov`` und ``uuid``; ``mdat`` mit den Bilddaten
    wird uebersprungen, nicht gelesen - darum kostet ein CR3 so wenig wie ein
    ARW, obwohl der Preview am Dateiende steht.
    """
    pos = start
    while pos + 8 <= end and len(out) < len(CR3_BOXES):
        fh.seek(pos)
        header = fh.read(8)
        if len(header) < 8:
            return
        size = int.from_bytes(header[:4], "big")
        typ = header[4:8]
        body = pos + 8
        if size == 1:                       # 64-Bit-Groesse folgt dem Header
            gross = fh.read(8)
            if len(gross) < 8:
                return
            size = int.from_bytes(gross, "big")
            body += 8
        elif size == 0:                     # letzte Box, laeuft bis zum Ende
            size = end - pos
        if size < body - pos or pos + size > end:
            return                          # kaputte Groesse, hier ist Schluss
        stop = pos + size
        if typ in CR3_BOXES and typ not in out and stop - body <= CR3_MAX_BOX:
            out[typ] = fh.read(stop - body)
        elif typ == b"uuid" and depth < 3:
            _walk_boxes(fh, body + 16, stop, out, depth + 1)   # 16 Byte UUID davor
        elif typ == b"moov" and depth < 3:
            _walk_boxes(fh, body, stop, out, depth + 1)
        pos = stop


def _jpeg_in(blob: bytes | None) -> bytes | None:
    """Das JPEG aus einer Box schneiden. Die Boxen haben ein paar Byte Kopf vor
    dem SOI, dessen Laenge je nach Kameramodell abweicht - gesucht wird deshalb
    der Marker, nicht ein fester Offset."""
    if not blob:
        return None
    soi = blob.find(b"\xff\xd8\xff")
    if soi < 0:
        return None
    eoi = blob.rfind(b"\xff\xd9")
    return blob[soi:eoi + 2] if eoi > soi else blob[soi:]


def _cmt_ifd(blob: bytes | None) -> tuple[dict[int, Feld], str, _Block]:
    """CMT1/CMT2 sind eigenstaendige TIFF-Bloecke mit genau einem IFD."""
    leer: tuple[dict[int, Feld], str, _Block] = ({}, "<", _Block(b""))
    if not blob or len(blob) < 8:
        return leer
    if blob[:2] == b"II":
        bo = "<"
    elif blob[:2] == b"MM":
        bo = ">"
    else:
        return leer
    magic, first = struct.unpack_from(bo + "HI", blob, 2)
    if magic != 42:
        return leer
    q = _Block(blob)
    fields, _ = _read_ifd(q, first, bo)
    return fields, bo, q


def _read_bmff(fh, size: int) -> RawInfo:
    """CR3. Preview aus PRVW (Rueckfall THMB), EXIF aus CMT1 (IFD0) und CMT2
    (Exif-IFD)."""
    boxen: dict[bytes, bytes] = {}
    _walk_boxes(fh, 0, size, boxen)

    preview = _jpeg_in(boxen.get(b"PRVW")) or _jpeg_in(boxen.get(b"THMB"))

    ifd0, bo0, q0 = _cmt_ifd(boxen.get(b"CMT1"))
    exif, boe, qe = _cmt_ifd(boxen.get(b"CMT2"))
    orientation = _tag_int(q0, ifd0, TAG_ORIENTATION, bo0)
    if orientation not in range(1, 9):
        orientation = None
    return RawInfo(
        preview=preview,
        captured_at=_exif_datetime(_tag_ascii(qe, exif, TAG_DATETIME_ORIGINAL, boe)),
        camera_serial=_tag_ascii(qe, exif, TAG_BODY_SERIAL, boe),
        model=_tag_ascii(q0, ifd0, TAG_MODEL, bo0),
        orientation=orientation,
    )


def read(path: Path) -> RawInfo:
    """Preview und EXIF lesen, egal ob TIFF-Raw (ARW/CR2/DNG) oder CR3."""
    size = path.stat().st_size
    with path.open("rb") as fh:
        kopf = fh.read(8)
        if len(kopf) < 8:
            raise NotARawError(f"{path.name}: zu kurz")
        if kopf[4:8] == b"ftyp":
            return _read_bmff(fh, size)
        return _read_tiff(_Quelle(fh, size), path.name)


def serial_from_filename(name: str) -> str | None:
    """``ILCE-7M4_06644679_DSC04079.ARW`` -> ``06644679``.

    Rueckfall, wenn die Kamera keine Seriennummer ins EXIF schreibt. Die Trennung
    der zwei Bodies haengt daran (Design, Stufe 2).
    """
    parts = Path(name).stem.split("_")
    if len(parts) >= 3 and parts[1].isdigit():
        return parts[1]
    return None
