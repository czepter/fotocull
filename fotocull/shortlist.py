"""Stufe 2.5 - Vorauswahl, lokal und in jeder Arbeitsweise.

Die Serien-Stufe kennt nur einen Repraesentanten je Serie. Hier waehlt die Burst-Regel
aus Facet (``processing/burst_score.py``) die Bilder, die weiterkommen: zuerst die mit
offenen Augen beim Hauptgesicht, dann nach Augenschaerfe, Gesichtsqualitaet und
Aesthetik. Bis zu ``max_picks`` Bilder, aber nur, solange sie sich unterscheiden: liegt
die Kosinus-Aehnlichkeit eines Kandidaten zu einem schon gewaehlten ueber
``distinct_cosine``, reicht eines von beiden. Kein Modellaufruf, kein Netz.

Was nicht weiterkommt, bleibt in der Datenbank und in der Durchsicht sichtbar; es wird
nur nicht mehr bewertet.
"""

from __future__ import annotations

import sqlite3
from typing import Callable

import numpy as np

from . import measure, wertung
from .cluster import pick_representative
from .score import record_run


def groups(con: sqlite3.Connection, cfg: dict) -> list[dict]:
    """Serien, die noch keine Vorauswahl haben, mit ihren Bildern und Messwerten.
    Serien mit einem Bild kommen nicht vor - dort gibt es nichts zu vergleichen."""
    offen = [
        r[0] for r in con.execute(
            """SELECT c.id FROM cluster c
               JOIN cluster_member m ON m.cluster_id = c.id
               GROUP BY c.id
               HAVING COUNT(*) > 1
                  AND SUM(CASE WHEN m.pick_rank IS NOT NULL THEN 1 ELSE 0 END) = 0
               ORDER BY c.id"""
        )
    ]
    out = []
    for cid in offen:
        rows = [dict(r) for r in con.execute(
            """SELECT i.id, i.filename, i.phase, i.preview_sha1,
                      t.sharpness, t.face_quality, t.face_count, t.clipping,
                      me.score, me.dynamic_range, me.main_eyes_closed, me.eye_sharpness,
                      me.face_iqa, me.aesthetic, me.focus_miss
               FROM cluster_member m
               JOIN image i ON i.id = m.image_id
               LEFT JOIN technical t ON t.image_id = i.id
               LEFT JOIN measure me ON me.image_id = i.id
               WHERE m.cluster_id = ? AND i.preview_sha1 IS NOT NULL
               ORDER BY i.captured_at, i.id""", (cid,))]
        if len(rows) < 2:
            continue                       # ohne Preview bleibt nichts zu zeigen
        out.append({"cluster_id": cid, "rows": rows})
    return out


def store(con: sqlite3.Connection, cluster_id: int, image_ids: list[int]) -> None:
    """Raenge setzen. Erst zuruecksetzen: ein zweiter Lauf ueber dieselbe Serie
    darf keine Auswahl aus dem vorigen stehen lassen."""
    con.execute("UPDATE cluster_member SET pick_rank = NULL WHERE cluster_id = ?",
                (cluster_id,))
    for rang, image_id in enumerate(image_ids, start=1):
        con.execute(
            "UPDATE cluster_member SET pick_rank = ? WHERE cluster_id = ? AND image_id = ?",
            (rang, cluster_id, image_id))


def burst_key(r: dict, genre: str) -> tuple:
    """Reihenfolge nach der Burst-Regel von Facet: offene Augen zuerst (nur wo es
    Gesichter gibt), dann Augenschaerfe, Gesichtsqualitaet, Aesthetik. Ohne diese Werte
    entscheidet die Wertung der Arbeitsweise, zuletzt die Technik."""
    closed = bool(r.get("main_eyes_closed")) and genre != "landschaft"
    # Motiv unscharf steht noch vor den Augen: so ein Bild kommt nie von selbst in die Auswahl,
    # ein Lidschlag schon.
    missed = bool(r.get("focus_miss")) and genre != "landschaft"
    f = lambda k: -(r.get(k) if r.get(k) is not None else -1.0)        # noqa: E731
    return (missed, closed, f("eye_sharpness"), f("face_iqa"), f("aesthetic"),
            f("score"), r["id"])


def local_order(rows: list[dict], cfg: dict) -> list[int]:
    """Die ganze Serie in der Reihenfolge der Burst-Regel. In der Landschaft gilt
    dieselbe Regel ohne Augen; nur der *Vertreter* der Serie folgt dem Dynamikumfang
    (``cluster.pick_representative``). Ohne jede Messung entscheidet die Technik."""
    genre = wertung.genre_of(cfg)
    if any(r.get(k) is not None for r in rows
           for k in ("score", "aesthetic", "eye_sharpness", "face_iqa")):
        return [r["id"] for r in sorted(rows, key=lambda r: burst_key(r, genre))]
    rest = [{**r, "dynamic_range": None, "score": None} for r in rows]
    out: list[int] = []
    while rest:
        best = pick_representative(rest, cfg)
        out.append(best)
        rest = [r for r in rest if r["id"] != best]
    return out


def distinct_picks(order: list[int], vectors: dict[int, np.ndarray], n: int,
                   max_cosine: float) -> list[int]:
    """Aus der Reihenfolge hoechstens ``n`` Bilder, die sich unterscheiden: ein Bild,
    dessen Kosinus zu einem schon gewaehlten ``max_cosine`` erreicht, ist dasselbe
    Motiv noch einmal. Das erste Bild zaehlt immer. Ohne Vektor gilt ein Bild als
    verschieden (es gibt nichts zu vergleichen)."""
    picks: list[int] = []
    for i in order:
        if len(picks) >= n:
            break
        v = vectors.get(i)
        if v is not None and any(
                vectors.get(j) is not None and float(v @ vectors[j]) >= max_cosine for j in picks):
            continue
        picks.append(i)
    return picks


def run(shoot, con: sqlite3.Connection, cfg: dict, backend_name: str | None = None,
        progress: Callable[[int, int, str], None] | None = None) -> dict:
    """Je Serie ohne Vorauswahl die sich unterscheidenden Bilder nach der Burst-Regel."""
    wertung.refresh(con, cfg)
    n = max(1, int(cfg["shortlist"]["max_picks"]))
    cos = float(cfg["shortlist"].get("distinct_cosine", 0.97))
    ids, matrix = measure.embeddings(con)
    vectors = dict(zip(ids, matrix)) if ids else {}
    offen = groups(con, cfg)
    for done, g in enumerate(offen, start=1):
        order = local_order(g["rows"], cfg)
        store(con, g["cluster_id"], distinct_picks(order, vectors, n, cos))
        if progress:
            progress(done, len(offen), g["rows"][0]["filename"])
    con.commit()
    record_run(con, "shortlist", "burst-regel", len(offen), len(offen),
               "nach der Burst-Regel, ohne Modellaufruf")
    return {"groups": len(offen), "picked": con.execute(
        "SELECT COUNT(*) FROM cluster_member WHERE pick_rank IS NOT NULL").fetchone()[0],
        "state": "fertig"}
