"""Stufe 3 - Bewertung der Serienbilder, lokal.

Die Bewertung rechnet aus der Messung (Stufe 1b) und den Vektoren, ohne Netz und
ohne Modellaufruf: der Zero-Shot (``zeroshot.py``) haelt vorab eingebettete Texte
gegen die gespeicherten Bildvektoren. Hier stehen die Auswahl der Bilder, das
Schreiben in die Tabelle ``score`` und das Protokoll des Laufs.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import prompts, wertung


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# Was aus einer Serie weiterkommt: die Bilder der Vorauswahl (Stufe 2.5), und
# wo es keine gibt, der Repraesentant. Damit rechnen Stufe 3 und 4 gleich, egal
# ob die Vorauswahl gelaufen ist - ein Shooting von vorgestern bleibt gueltig.
PICKED = """SELECT COALESCE(m.image_id, c.representative) AS image_id
            FROM cluster c
            LEFT JOIN cluster_member m
              ON m.cluster_id = c.id AND m.pick_rank IS NOT NULL"""


def current_model() -> str:
    """Die Kennung der Bewertung von heute: Zero-Shot ueber SigLIP 2, mit dem Hash der Prompts."""
    return f"siglip2-zeroshot@{prompts.prompt_hash()}"


def bases(con: sqlite3.Connection) -> dict[int, str]:
    """Woraus die Bewertung je Bild entsteht: Gesichtsmessung (Modell, Anzahl, juengstes
    Alter) und Bildvektor (Modell, Anfang der Zahlen). Aendert sich eines davon - ein
    neues Arbeitsbild, ein anderes Modell, eine Nachmessung - ist die Bewertung veraltet."""
    vec = {r["image_id"]: (r["model"], r["vector"][:32]) for r in con.execute(
        "SELECT image_id, model, vector FROM embedding")}
    out: dict[int, str] = {}
    for r in con.execute("SELECT image_id, passes, faces, min_age, vlm_tags, vlm_role, vlm_minors "
                         "FROM measure"):
        try:
            passes = json.loads(r["passes"] or "{}")
        except ValueError:
            passes = {}
        v = vec.get(r["image_id"], (None, b""))
        parts = [passes.get("faces"), passes.get("embedding"), r["faces"], r["min_age"],
                 v[0], v[1].hex()]
        if "vlm_tags" in passes:             # nur mit dem Zusatz: sonst bleibt die Grundlage wie sie war
            parts += [passes["vlm_tags"], r["vlm_tags"], r["vlm_role"], r["vlm_minors"]]
        blob = json.dumps(parts)
        out[r["image_id"]] = hashlib.sha1(blob.encode()).hexdigest()[:12]
    return out


def pending(con: sqlite3.Connection) -> list[sqlite3.Row]:
    """Bilder der Vorauswahl, die (neu) bewertet werden muessen: ohne Bewertung, mit einer
    Bewertung eines anderen Modells (auch die alten von Claude: ein Shooting soll nicht auf
    zwei Skalen stehen) oder mit einer, deren Grundlage sich seitdem geaendert hat.
    Entscheidungen von Hand bleiben aussen vor - wer 200 Bilder durchgeklickt hat,
    verliert das nicht (sie stehen in ``decision``, nicht in ``score``)."""
    rows = con.execute(
        f"""SELECT i.id, i.filename, i.phase, i.preview_sha1, s.model AS score_model,
                  s.basis AS score_basis, s.image_id AS scored
           FROM ({PICKED}) k
           JOIN image i ON i.id = k.image_id
           LEFT JOIN score s ON s.image_id = i.id
           WHERE i.preview_sha1 IS NOT NULL
           ORDER BY i.captured_at"""
    ).fetchall()
    model, base = current_model(), bases(con)
    return [r for r in rows
            if r["scored"] is None or r["score_model"] != model or r["score_basis"] != base.get(r["id"])]


def clear(con: sqlite3.Connection) -> int:
    """Alle Bewertungen des Modells loeschen ("Neu bewerten"). Entscheidungen von Hand und
    die Auswahl selbst bleiben; die naechste Auswahl rechnet mit den neuen Werten."""
    n = con.execute("SELECT COUNT(*) FROM score").fetchone()[0]
    con.execute("DELETE FROM score")
    con.commit()
    return n


def store(con: sqlite3.Connection, image_id: int, data: dict, model: str,
          basis: str | None = None) -> None:
    """Eine Bewertung schreiben. ``data``: emotion, moment, composition, role, tags,
    minors (Felder duerfen ``None`` sein: das Messmodell weiss es nicht)."""
    minors = data.get("minors")
    con.execute(
        """INSERT INTO score (image_id, model, emotion, moment, composition, role,
                              tags, minors, scored_at, basis)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(image_id) DO UPDATE SET
             model=excluded.model, emotion=excluded.emotion, moment=excluded.moment,
             composition=excluded.composition, role=excluded.role, tags=excluded.tags,
             minors=excluded.minors, scored_at=excluded.scored_at, basis=excluded.basis""",
        (image_id, model, data.get("emotion"), data.get("moment"), data.get("composition"),
         data.get("role"), json.dumps(data.get("tags") or [], ensure_ascii=False),
         None if minors is None else int(minors), now(), basis),
    )


def record_run(con: sqlite3.Connection, stage: str, model: str, items: int, done: int,
               note: str = "") -> int:
    """Eine Zeile im Protokoll (fuer ``status``). Keine Kosten: alles laeuft lokal."""
    stamp = now()
    cur = con.execute(
        """INSERT INTO run (stage, backend, model, state, items, done, note, started_at, ended_at)
           VALUES (?, 'lokal', ?, 'fertig', ?, ?, ?, ?, ?)""",
        (stage, model, items, done, note, stamp, stamp))
    con.commit()
    return int(cur.lastrowid)


def run(shoot: Path, con: sqlite3.Connection, cfg: dict,
        progress: Callable[[int, int, str], None] | None = None, rescore: bool = False) -> dict:
    """Die noch unbewerteten Bilder der Vorauswahl bewerten. Siehe ``zeroshot.run``."""
    from . import zeroshot

    wertung.refresh(con, cfg)
    if rescore:
        clear(con)
    rows = pending(con)
    if not rows:
        return {"pending": 0, "scored": 0, "state": "fertig"}
    result = zeroshot.run(con, cfg, rows, progress)
    record_run(con, "score", result["model"], len(rows), result["scored"], result.get("note", ""))
    return {"pending": len(rows), "scored": result["scored"], "errors": result.get("errors", []),
            "state": "fertig", "model": result["model"]}
