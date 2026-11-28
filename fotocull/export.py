"""Stufe 6 - XMP-Sidecars neben die ARWs.

Der einzige wirklich teure Fehler, den dieses Werkzeug machen kann, ist das
Zerstoeren der Entwicklungseinstellungen eines Kunden. Deshalb: eine bestehende
Sidecar wird nie ueberschrieben, sondern ergaenzt, und laesst sie sich nicht
lesen, wird sie uebersprungen und am Ende gemeldet.
"""

from __future__ import annotations

import io
import contextlib
import json
import os
import shutil
import sqlite3
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from . import lock
from .pathutil import FileBusy, replace_file

NS = {
    "x": "adobe:ns:meta/",
    "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "xmp": "http://ns.adobe.com/xap/1.0/",
    "dc": "http://purl.org/dc/elements/1.1/",
}
for prefix, uri in NS.items():
    ET.register_namespace(prefix, uri)

RDF = NS["rdf"]
XMP = NS["xmp"]
DC = NS["dc"]

TIERS = {
    "highlight": {"rating": "5", "label": "Red", "subject": "fotocull:highlight"},
    "full": {"rating": "3", "label": "Yellow", "subject": "fotocull:full"},
}

EMPTY = (
    '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
    '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
    '<rdf:Description rdf:about=""/>'
    "</rdf:RDF></x:xmpmeta>"
)


@dataclass
class Result:
    written: list[str] = field(default_factory=list)
    merged: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    without_file: int = 0

    def as_dict(self) -> dict:
        return {
            "written": len(self.written), "merged": len(self.merged),
            "skipped": [{"file": f, "reason": r} for f, r in self.skipped],
            "without_file": self.without_file,
        }


def _descriptions(root: ET.Element) -> list[ET.Element]:
    """Alle rdf:Description des Pakets, in Dokumentreihenfolge.

    Lightroom und exiftool verteilen die Felder gern auf mehrere Bloecke - je
    Namensraum einen. Wer nur den ersten anfasst, hinterlaesst den alten Wert
    im zweiten und damit zwei widersprechende Ratings in derselben Datei.
    """
    rdf = root.find(f"{{{RDF}}}RDF")
    if rdf is None:
        rdf = ET.SubElement(root, f"{{{RDF}}}RDF")
    descs = rdf.findall(f"{{{RDF}}}Description")
    if not descs:
        desc = ET.SubElement(rdf, f"{{{RDF}}}Description")
        desc.set(f"{{{RDF}}}about", "")
        descs = [desc]
    return descs


def _set_field(descs: list[ET.Element], uri: str, name: str, value: str) -> None:
    """XMP kennt beide Schreibweisen. Beide werden ueberall entfernt und die
    Attributform einmal gesetzt, damit nicht zwei Werte dastehen."""
    for desc in descs:
        for child in list(desc.findall(f"{{{uri}}}{name}")):
            desc.remove(child)
        desc.attrib.pop(f"{{{uri}}}{name}", None)
    descs[0].set(f"{{{uri}}}{name}", value)


def _merge_subjects(descs: list[ET.Element], new: list[str]) -> None:
    """dc:subject ist ein Bag. Bestehende Stichwoerter bleiben stehen - auch
    wenn der Bag in einem anderen rdf:Description-Block liegt."""
    node = next(
        (n for desc in descs if (n := desc.find(f"{{{DC}}}subject")) is not None),
        None,
    )
    if node is None:
        node = ET.SubElement(descs[0], f"{{{DC}}}subject")
    bag = node.find(f"{{{RDF}}}Bag")
    if bag is None:
        bag = ET.SubElement(node, f"{{{RDF}}}Bag")
    have = {li.text for li in bag.findall(f"{{{RDF}}}li")}
    for value in new:
        if value not in have:
            ET.SubElement(bag, f"{{{RDF}}}li").text = value
            have.add(value)


def _keep_prefixes(body: str) -> None:
    """Die Praefixe des Dokuments uebernehmen, bevor serialisiert wird.

    Ohne das benennt ElementTree jeden unbekannten Namensraum in ``ns0``,
    ``ns1``, ... um. Der Inhalt bliebe gleich, aber die Datei des Kunden
    saehe danach ueberall anders aus - und Diffs, Backups und fremde Werkzeuge
    haben ein Recht darauf, dass sich nur aendert, was sich aendern soll.
    """
    for _event, (prefix, uri) in ET.iterparse(io.StringIO(body), events=["start-ns"]):
        if prefix:
            ET.register_namespace(prefix, uri)


def sidecar_path(raw: Path) -> Path:
    """Basisname ohne Endung - so erwartet Lightroom es bei Raw-Dateien."""
    return raw.with_suffix(".xmp")


def merge_xmp(existing: str | None, tier: str, tags: list[str]) -> str:
    spec = TIERS[tier]
    source = existing if existing and existing.strip() else EMPTY
    start = source.find("<x:xmpmeta")
    if start == -1:
        start = source.find("<rdf:RDF")
    if start == -1:
        raise ValueError("kein XMP-Paket gefunden")
    end = source.rfind("</x:xmpmeta>")
    body = source[start:end + len("</x:xmpmeta>")] if end != -1 else source[start:]

    _keep_prefixes(body)
    root = ET.fromstring(body)
    descs = _descriptions(root)
    _set_field(descs, XMP, "Rating", spec["rating"])
    _set_field(descs, XMP, "Label", spec["label"])
    _merge_subjects(descs, [spec["subject"], *tags])

    xml = ET.tostring(root, encoding="unicode")
    return (
        '<?xpacket begin="﻿" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        f"{xml}\n"
        '<?xpacket end="w"?>\n'
    )


def selected(con: sqlite3.Connection) -> list[sqlite3.Row]:
    return con.execute(
        """SELECT i.rel_path, i.filename, d.tier, s.tags
           FROM decision d
           JOIN image i ON i.id = d.image_id
           LEFT JOIN score s ON s.image_id = i.id
           WHERE d.tier IN ('highlight', 'full')
           ORDER BY d.tier DESC, d.rank, i.captured_at"""
    ).fetchall()


def write_atomic(target: Path, content: str) -> None:
    """Ueber eine Temp-Datei im selben Ordner und ``os.replace``: ein Leser (Lightroom, ein
    zweiter Export) sieht nie eine halb oder gar nicht geschriebene Sidecar. ``write_text``
    schneidet die Datei erst ab und schreibt dann - dazwischen liest jemand eine leere."""
    tmp = target.with_name(f".{target.name}.fotocull-tmp")
    try:
        tmp.write_text(content, encoding="utf-8", newline="\n")      # unter Windows kein CRLF
        if target.exists():
            with contextlib.suppress(OSError):
                shutil.copymode(target, tmp)
        replace_file(tmp, target)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def run(shoot: Path, con: sqlite3.Connection, dry_run: bool = True) -> Result:
    """Beim Schreiben unter der Sperre des Shootings (``lock.Busy``, wenn dort etwas laeuft):
    lesen, ergaenzen und ersetzen darf nicht mit einem zweiten Export (anderer Prozess)
    ueberlappen. Ein Probelauf schreibt nichts und braucht keine Sperre."""
    if dry_run:
        return _run(shoot, con, True)
    with lock.shoot_lock(shoot):
        return _run(shoot, con, False)


def _run(shoot: Path, con: sqlite3.Connection, dry_run: bool) -> Result:
    result = Result()
    result.without_file = con.execute(
        "SELECT COUNT(*) FROM decision WHERE tier = 'out'"
    ).fetchone()[0]

    for row in selected(con):
        raw = shoot / row["rel_path"]
        target = sidecar_path(raw)
        tags = json.loads(row["tags"] or "[]")
        existing = None
        if target.exists():
            try:
                existing = target.read_text(encoding="utf-8", errors="strict")
            except (OSError, UnicodeDecodeError) as exc:
                result.skipped.append((target.name, f"nicht lesbar: {exc}"))
                continue
            if not existing.strip():
                # Eine leere Sidecar ist kein "neu anlegen": sie kann mitten im Schreiben eines
                # anderen Programms gelesen sein, und die Entwicklungseinstellungen fehlten dann.
                result.skipped.append((target.name, "nicht lesbar: Datei ist leer"))
                continue
        try:
            content = merge_xmp(existing, row["tier"], tags)
        except (ET.ParseError, ValueError) as exc:
            result.skipped.append((target.name, f"nicht lesbar: {exc}"))
            continue

        if not dry_run:
            try:
                write_atomic(target, content)
            except FileBusy as exc:             # Lightroom hat die Sidecar offen (Windows)
                result.skipped.append((target.name, f"nicht geschrieben: {exc}"))
                continue
        if existing is None:
            result.written.append(target.name)
        else:
            result.merged.append(target.name)
    return result


def name_list(con: sqlite3.Connection) -> str:
    """Fuer das Suchfeld in Lightroom: Text -> Dateiname -> "Enthaelt eines".
    Mit "Enthaelt" verknuepft Lightroom per UND und findet nichts."""
    names = [Path(r["filename"]).stem for r in selected(con)]
    return ", ".join(names)
