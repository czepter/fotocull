"""Stufe 2 - Serien.

Zwei Bilder gehoeren zusammen, wenn *beide* Bedingungen gelten: Aufnahmezeit
dicht beieinander UND aehnlicher pHash. Zeit allein wirft die zwei Bodies
zusammen, die gleichzeitig in verschiedene Richtungen fotografieren. Hash allein
wirft die Trauung mit dem Sektempfang zusammen, wenn beide vor derselben Wand
stattfinden.

Mit Embeddings (Stufe 1b) kommt eine zweite Regel dazu: Aufnahmezeit unter
``scene_seconds`` UND Kosinus-Aehnlichkeit ab ``min_cosine``. Sie faengt, was
pHash nicht sieht - dieselbe Szene aus der zweiten Kamera, eine Belichtungsreihe,
den Kuss mit anderem Ausschnitt. Beide Regeln gelten nebeneinander (Vereinigung);
ohne Embeddings rechnet die Stufe wie bisher.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

import numpy as np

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


def group(rows: list[dict], max_seconds: float, max_hamming: int,
          vectors: dict[int, np.ndarray] | None = None,
          scene_seconds: float = 0.0, min_cosine: float = 1.0) -> list[list[int]]:
    """Sortiert nach ``captured_at`` - nicht nach Dateiname: die zwei Bodies haben
    unabhaengige Zaehler, DSC04079 und DSC02311 koennen dieselbe Sekunde sein.

    ``vectors`` sind L2-normierte Embeddings je Bild-ID; ohne sie (oder fuer ein
    Bild ohne Vektor) gilt nur die Regel aus Zeit und Hash."""
    vectors = vectors or {}
    window = max(max_seconds, scene_seconds) if vectors else max_seconds
    items = [r for r in rows if r.get("phash")]
    items.sort(key=lambda r: (_parse(r["captured_at"]) or datetime.min, r["id"]))

    union = _Union()
    for i, row in enumerate(items):
        union.find(row["id"])
        t_i = _parse(row["captured_at"])
        for other in reversed(items[:i]):
            t_o = _parse(other["captured_at"])
            if t_i and t_o and (t_i - t_o).total_seconds() > window:
                break                      # sortiert: alles davor ist noch aelter
            if t_i is None or t_o is None:
                continue
            dt = (t_i - t_o).total_seconds()
            if dt <= max_seconds and hamming(row["phash"], other["phash"]) < max_hamming:
                union.union(other["id"], row["id"])
            elif dt < scene_seconds and row["id"] in vectors and other["id"] in vectors \
                    and float(vectors[row["id"]] @ vectors[other["id"]]) >= min_cosine:
                union.union(other["id"], row["id"])

    buckets: dict[int, list[int]] = {}
    for row in items:
        buckets.setdefault(union.find(row["id"]), []).append(row["id"])
    for row in rows:
        if not row.get("phash"):
            buckets[row["id"]] = [row["id"]]     # ohne Hash: eigener Cluster
    return list(buckets.values())


def pick_representative(members: list[dict], cfg: dict) -> int:
    """Mit Messung: das Bild mit der besten Wertung der Arbeitsweise. In der
    Landschaft das mit dem groessten Dynamikumfang, das nicht ausfrisst - bei
    einer Belichtungsreihe ist das der Rahmen, der am meisten Zeichnung traegt.
    Ohne Messung gewichtet aus Gesichtsqualitaet, Schaerfe und Gesichtsanzahl.
    Der Rest bleibt in der Datenbank und ist in der UI aufklappbar."""
    genre = (cfg.get("shoot") or {}).get("genre")
    if genre == "landschaft":
        ranged = [m for m in members if m.get("dynamic_range") is not None]
        if ranged:
            clip_max = cfg["technical"]["clipping_max"]
            clean = [m for m in ranged if (m.get("clipping") or 0.0) <= clip_max]
            # Frisst jeder Rahmen aus, gewinnt der, der am wenigsten ausfrisst.
            if clean:
                return max(clean, key=lambda m: (m["dynamic_range"], m.get("score") or 0.0))["id"]
            return min(ranged, key=lambda m: (m.get("clipping") or 0.0, -m["dynamic_range"]))["id"]
    if any(m.get("score") is not None for m in members):
        # Ein Bild mit unscharfem Motiv (Fokus daneben) ist nur Vertreter, wenn die Serie kein
        # anderes hat: die Auswahl nimmt es nie von selbst, die Serie stuende sonst ohne Vertreter da.
        return max(members, key=lambda m: (not m.get("focus_miss"),
                                           m.get("score") if m.get("score") is not None else -1.0))["id"]

    c = cfg["cluster"]
    max_sharp = max((m["sharpness"] or 0.0 for m in members)) or 1.0
    max_faces = max((m["face_count"] or 0) for m in members) or 1

    def score(m: dict) -> float:
        return (
            c["weight_face_quality"] * (m["face_quality"] or 0.0)
            + c["weight_sharpness"] * ((m["sharpness"] or 0.0) / max_sharp)
            + c["weight_face_count"] * ((m["face_count"] or 0) / max_faces)
        )

    return max(members, key=score)["id"]


def run(con: sqlite3.Connection, cfg: dict) -> tuple[int, int]:
    from . import measure, wertung

    wertung.refresh(con, cfg)          # Rang und Ampel passend zur Arbeitsweise
    rows = [
        dict(r)
        for r in con.execute(
            """SELECT i.id, i.captured_at, t.phash, t.sharpness, t.face_quality, t.face_count,
                      t.clipping, m.score, m.dynamic_range, m.focus_miss
               FROM image i LEFT JOIN technical t ON t.image_id = i.id
               LEFT JOIN measure m ON m.image_id = i.id"""
        )
    ]
    by_id = {r["id"]: r for r in rows}
    c = cfg["cluster"]
    ids, matrix = measure.embeddings(con)
    vectors = dict(zip(ids, matrix)) if ids else None
    groups = group(rows, c["max_seconds"], c["max_hamming"], vectors,
                   c.get("scene_seconds", 0.0), c.get("min_cosine", 1.0))

    # Die Vorauswahl (Stufe 2.5) kostet Geld oder Zeit. Eine Serie, deren Bilder
    # sich nicht geaendert haben, behaelt ihre Raenge; nur neu gebildete Serien
    # gehen wieder an die Vorauswahl. Ohne das wirft jedes erneute Gruppieren (auch
    # das nach einer Messung, die Embeddings nachliefert) alle Auswahlen weg.
    alt: dict[frozenset[int], dict[int, int]] = {}
    for cid, image_id, rang in con.execute(
            "SELECT cluster_id, image_id, pick_rank FROM cluster_member").fetchall():
        alt.setdefault(cid, {})[image_id] = rang
    behalten = {frozenset(m): m for m in alt.values()
                if any(r is not None for r in m.values())}

    con.execute("DELETE FROM cluster_member")
    con.execute("DELETE FROM cluster")
    for members in groups:
        rep = pick_representative([by_id[i] for i in members], cfg)
        cur = con.execute("INSERT INTO cluster (representative) VALUES (?)", (rep,))
        cid = cur.lastrowid
        raenge = behalten.get(frozenset(members), {})
        con.executemany(
            "INSERT INTO cluster_member (cluster_id, image_id, pick_rank) VALUES (?, ?, ?)",
            [(cid, i, raenge.get(i)) for i in members],
        )
    con.commit()
    return len(rows), len(groups)


def rebuild(con: sqlite3.Connection, cfg: dict) -> tuple[int, int] | None:
    """Serien neu bilden, aber nur wo es schon welche gibt (nach einer Messung, die
    Embeddings nachliefert). ``None``, wenn noch nie gruppiert wurde."""
    if con.execute("SELECT 1 FROM cluster LIMIT 1").fetchone() is None:
        return None
    return run(con, cfg)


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
