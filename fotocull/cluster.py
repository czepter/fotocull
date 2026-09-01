"""Stufe 2 - Serien.

Zwei Bilder gehoeren zusammen, wenn *beide* Bedingungen gelten: Aufnahmezeit
dicht beieinander UND aehnlicher pHash. Zeit allein wirft die zwei Bodies
zusammen, die gleichzeitig in verschiedene Richtungen fotografieren. Hash allein
wirft die Trauung mit dem Sektempfang zusammen, wenn beide vor derselben Wand
stattfinden.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from .technical import hamming


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


class _Union:
    def __init__(self) -> None:
        self.parent: dict[int, int] = {}

    def find(self, a: int) -> int:
        self.parent.setdefault(a, a)
        while self.parent[a] != a:
            self.parent[a] = self.parent[self.parent[a]]
            a = self.parent[a]
        return a

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def group(rows: list[dict], max_seconds: float, max_hamming: int) -> list[list[int]]:
    """Sortiert nach ``captured_at`` - nicht nach Dateiname: die zwei Bodies haben
    unabhaengige Zaehler, DSC04079 und DSC02311 koennen dieselbe Sekunde sein."""
    items = [r for r in rows if r.get("phash")]
    items.sort(key=lambda r: (_parse(r["captured_at"]) or datetime.min, r["id"]))

    union = _Union()
    for i, row in enumerate(items):
        union.find(row["id"])
        t_i = _parse(row["captured_at"])
        for other in reversed(items[:i]):
            t_o = _parse(other["captured_at"])
            if t_i and t_o and (t_i - t_o).total_seconds() > max_seconds:
                break                      # sortiert: alles davor ist noch aelter
            if t_i is None or t_o is None:
                continue
            if hamming(row["phash"], other["phash"]) < max_hamming:
                union.union(other["id"], row["id"])

    buckets: dict[int, list[int]] = {}
    for row in items:
        buckets.setdefault(union.find(row["id"]), []).append(row["id"])
    for row in rows:
        if not row.get("phash"):
            buckets[row["id"]] = [row["id"]]     # ohne Hash: eigener Cluster
    return list(buckets.values())


def pick_representative(members: list[dict], cfg: dict) -> int:
    """Gewichtet aus Gesichtsqualitaet, Schaerfe und Gesichtsanzahl. Der Rest
    bleibt in der Datenbank und ist in der UI aufklappbar."""
    c = cfg["cluster"]
    max_sharp = max((m["sharpness"] or 0.0) for m in members) or 1.0
    max_faces = max((m["face_count"] or 0) for m in members) or 1

    def score(m: dict) -> float:
        return (
            c["weight_face_quality"] * (m["face_quality"] or 0.0)
            + c["weight_sharpness"] * ((m["sharpness"] or 0.0) / max_sharp)
            + c["weight_face_count"] * ((m["face_count"] or 0) / max_faces)
        )

    return max(members, key=score)["id"]


def run(con: sqlite3.Connection, cfg: dict) -> tuple[int, int]:
    rows = [
        dict(r)
        for r in con.execute(
            """SELECT i.id, i.captured_at, t.phash, t.sharpness, t.face_quality, t.face_count
               FROM image i LEFT JOIN technical t ON t.image_id = i.id"""
        )
    ]
    by_id = {r["id"]: r for r in rows}
    groups = group(rows, cfg["cluster"]["max_seconds"], cfg["cluster"]["max_hamming"])

    con.execute("DELETE FROM cluster_member")
    con.execute("DELETE FROM cluster")
    for members in groups:
        rep = pick_representative([by_id[i] for i in members], cfg)
        cur = con.execute("INSERT INTO cluster (representative) VALUES (?)", (rep,))
        cid = cur.lastrowid
        con.executemany(
            "INSERT INTO cluster_member (cluster_id, image_id) VALUES (?, ?)",
            [(cid, i) for i in members],
        )
    con.commit()
    return len(rows), len(groups)


def singles(con: sqlite3.Connection) -> int:
    """Ein Cluster je Bild - der Schnellweg fuer fertig sortierte Reportagen.

    Wer aussortiert abliefert, hat die Doubletten schon weg; Serien zu suchen
    kostet dann nur Zeit. Die Stufen dahinter fragen aber nach Clustern
    (``score.PICKED``), also bekommt jedes Bild seinen eigenen. Damit bleiben
    Bewertung, Auswahl, Durchsicht und Export unveraendert.
    """
    ids = [r[0] for r in con.execute("SELECT id FROM image ORDER BY id")]
    con.execute("DELETE FROM cluster_member")
    con.execute("DELETE FROM cluster")
    for image_id in ids:
        cur = con.execute("INSERT INTO cluster (representative) VALUES (?)", (image_id,))
        con.execute("INSERT INTO cluster_member (cluster_id, image_id) VALUES (?, ?)",
                    (cur.lastrowid, image_id))
    con.commit()
    return len(ids)
