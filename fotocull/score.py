"""Stufe 3 - Bewertung der Cluster-Repraesentanten."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import backends
from .db import cache_dir


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# Was aus einer Serie weiterkommt: die Bilder der Vorauswahl (Stufe 2.5), und
# wo es keine gibt, der Repraesentant. Damit rechnen Stufe 3 und 4 gleich, egal
# ob die Vorauswahl gelaufen ist - ein Shooting von vorgestern bleibt gueltig.
PICKED = """SELECT COALESCE(m.image_id, c.representative) AS image_id
            FROM cluster c
            LEFT JOIN cluster_member m
              ON m.cluster_id = c.id AND m.pick_rank IS NOT NULL"""


def pending(con: sqlite3.Connection) -> list[sqlite3.Row]:
    """Bilder der Vorauswahl ohne Bewertung. Menschliche Entscheidungen bleiben
    aussen vor - wer 200 Bilder durchgeklickt hat, verliert das nicht."""
    return con.execute(
        f"""SELECT i.id, i.filename, i.phase, i.preview_sha1
           FROM ({PICKED}) k
           JOIN image i ON i.id = k.image_id
           LEFT JOIN score s ON s.image_id = i.id
           WHERE s.image_id IS NULL AND i.preview_sha1 IS NOT NULL
           ORDER BY i.captured_at"""
    ).fetchall()


def items_for(shoot: Path, rows) -> list[backends.ScoreItem]:
    cache = cache_dir(shoot)
    return [
        backends.ScoreItem(
            custom_id=f"img-{r['id']}",
            image_path=cache / f"{r['preview_sha1']}.jpg",
            phase=r["phase"],
            filename=r["filename"],
        )
        for r in rows
    ]


def store(con: sqlite3.Connection, reply: backends.Reply, model: str) -> bool:
    image_id = int(reply.custom_id.removeprefix("img-"))
    if not reply.data:
        return False
    minors = reply.data.get("minors")
    con.execute(
        """INSERT INTO score (image_id, model, emotion, moment, composition, role,
                              tags, minors, scored_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(image_id) DO UPDATE SET
             model=excluded.model, emotion=excluded.emotion, moment=excluded.moment,
             composition=excluded.composition, role=excluded.role, tags=excluded.tags,
             minors=excluded.minors, scored_at=excluded.scored_at""",
        (image_id, model, reply.data["emotion"], reply.data["moment"],
         reply.data["composition"], reply.data.get("role"),
         json.dumps(reply.data["tags"], ensure_ascii=False),
         None if minors is None else int(minors),
         now()),
    )
    return True


def summarise(errors: list[str]) -> str:
    """Gruende zaehlen statt aufzaehlen. 12 Zeilen "keine Antwort im Ergebnis"
    sagen weniger als "12x keine Antwort im Ergebnis"."""
    counts = Counter(e.split(": ", 1)[-1] for e in errors)
    return ", ".join(f"{n}x {reason}" for reason, n in counts.most_common())


def start_run(con: sqlite3.Connection, stage: str, stats: backends.RunStats,
              items: int, state: str) -> int:
    cur = con.execute(
        """INSERT INTO run (stage, backend, model, external_id, state, items, note, started_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (stage, stats.backend, stats.model, stats.external_id, state, items,
         stats.note, now()),
    )
    con.commit()
    return int(cur.lastrowid)


def finish_run(con: sqlite3.Connection, run_id: int, stats: backends.RunStats,
               done: int, state: str = "fertig") -> None:
    con.execute(
        """UPDATE run SET state=?, done=?, input_tokens=?, output_tokens=?, cost_usd=?,
                          note=?, ended_at=? WHERE id=?""",
        (state, done, stats.input_tokens, stats.output_tokens, stats.cost_usd,
         stats.note, now(), run_id),
    )
    con.commit()


def run(shoot: Path, con: sqlite3.Connection, cfg: dict, backend_name: str | None = None,
        progress: Callable[[int, int, str], None] | None = None) -> dict:
    rows = pending(con)
    if not rows:
        return {"pending": 0, "scored": 0, "state": "fertig"}

    measured = con.execute("SELECT 1 FROM measure LIMIT 1").fetchone() is not None
    backend = backends.make(cfg, "score", backend_name, measured)
    if hasattr(backend, "attach"):
        backend.attach(con)            # `lokal` liest die Messung aus derselben Datenbank
    items = items_for(shoot, rows)
    errors: list[str] = []
    scored = 0

    def on_reply(reply: backends.Reply) -> None:
        nonlocal scored
        if store(con, reply, getattr(backend, "model", "?")):
            scored += 1
        else:
            errors.append(f"{reply.custom_id}: {reply.error}")

    stats = backend.score(items, on_reply, progress)
    con.commit()

    if stats.external_id:      # Batch laeuft weiter, wird spaeter eingesammelt
        run_id = start_run(con, "score", stats, len(items), "eingereicht")
        return {"pending": len(items), "scored": 0, "state": "eingereicht",
                "batch_id": stats.external_id, "run_id": run_id}

    run_id = start_run(con, "score", stats, len(items), "läuft")
    if errors:      # sonst steht spaeter nur 473/485 da und niemand weiss warum
        stats.note = f"{stats.note}; {len(errors)} ohne Bewertung: {summarise(errors)}"
    finish_run(con, run_id, stats, scored)
    return {"pending": len(items), "scored": scored, "errors": errors,
            "state": "fertig", "backend": stats.backend, "billed": stats.billed,
            "cost_usd": stats.cost_usd}


def collect_batch(shoot: Path, con: sqlite3.Connection, cfg: dict, run_id: int) -> dict:
    """Einen eingereichten Batch einsammeln. Ueberlebt einen Neustart der App:
    die Batch-ID steht in der Datenbank, nicht im Speicher."""
    row = con.execute("SELECT * FROM run WHERE id = ?", (run_id,)).fetchone()
    if row is None or not row["external_id"]:
        raise ValueError(f"Kein Batch-Lauf mit id {run_id}")
    backend = backends.make(cfg, "score", "api-batch")
    scored = 0
    errors: list[str] = []

    def on_reply(reply: backends.Reply) -> None:
        nonlocal scored
        if store(con, reply, row["model"]):
            scored += 1
        else:
            errors.append(f"{reply.custom_id}: {reply.error}")

    state, stats = backend.poll(row["external_id"], on_reply)
    con.commit()
    if state != "ended":
        con.execute("UPDATE run SET state=? WHERE id=?", ("in Arbeit", run_id))
        con.commit()
        return {"state": state, "scored": 0}
    if errors:
        stats.note = f"{stats.note}; {len(errors)} ohne Bewertung: {summarise(errors)}"
    finish_run(con, run_id, stats, scored)
    return {"state": "fertig", "scored": scored, "errors": errors}
