"""Stufe 4 - Auswahl.

Vollauswahl ist reine Rechnung im Code, nachvollziehbar. Nur die Highlights
gehen an ein Modell, weil Sortieren dort nicht reicht: die 30 hoechstbewerteten
Bilder sind mit hoher Wahrscheinlichkeit acht Varianten desselben Kussmoments.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from . import backends
from .db import cache_dir
from .score import finish_run, now, start_run

TIER_HIGHLIGHT, TIER_FULL, TIER_OUT = "highlight", "full", "out"


def candidates(con: sqlite3.Connection) -> list[dict]:
    rows = con.execute(
        """SELECT i.id, i.filename, i.phase, i.captured_at, i.preview_sha1,
                  s.emotion, s.moment, s.composition, s.tags, s.reason,
                  t.sharpness, t.face_quality, t.verdict,
                  d.tier AS human_tier, d.source AS decision_source, d.rank AS human_rank
           FROM cluster c
           JOIN image i ON i.id = c.representative
           LEFT JOIN score s ON s.image_id = i.id
           LEFT JOIN technical t ON t.image_id = i.id
           LEFT JOIN decision d ON d.image_id = i.id
           ORDER BY i.captured_at"""
    ).fetchall()
    return [dict(r) for r in rows]


def total_score(row: dict, cfg: dict, max_sharp: float) -> float:
    """Ein Bild ohne Bewertung zaehlt als 0 (Design, Abschnitt 11) - es
    verschwindet dadurch nicht, es steht nur hinten."""
    w = cfg["select"]
    technical = 0.0
    if row.get("sharpness"):
        technical = min(1.0, (row["sharpness"] or 0) / max_sharp)
    if row.get("face_quality"):
        technical = (technical + row["face_quality"]) / 2
    return (
        w["weight_emotion"] * (row.get("emotion") or 0) / 10
        + w["weight_moment"] * (row.get("moment") or 0) / 10
        + w["weight_composition"] * (row.get("composition") or 0) / 10
        + w["weight_technical"] * technical
    )


def rank_all(rows: list[dict], cfg: dict) -> list[dict]:
    max_sharp = max((r.get("sharpness") or 0.0) for r in rows) or 1.0
    for row in rows:
        row["total"] = total_score(row, cfg, max_sharp)
    return sorted(rows, key=lambda r: r["total"], reverse=True)


def full_selection(rows: list[dict], target: int, cfg: dict) -> list[int]:
    """Absteigend sortieren bis zur Zielgroesse, mit einer Nebenbedingung: pro
    Phase mindestens ihr halbierter Anteil am Gesamtbestand. Ohne das gewinnen
    die Portraits und die Galerie erzaehlt den Tag nicht mehr."""
    ranked = rank_all(rows, cfg)
    by_phase: dict[str | None, list[dict]] = defaultdict(list)
    for row in ranked:
        by_phase[row["phase"]].append(row)

    total = len(ranked)
    chosen: list[int] = []
    taken: set[int] = set()

    for phase, members in by_phase.items():
        if phase is None:
            continue      # ohne Phase: keine Quote, aber sonst gleichberechtigt
        floor = int(target * (len(members) / total) * cfg["select"]["phase_floor"])
        for row in members[:floor]:
            if row["id"] not in taken:
                taken.add(row["id"])
                chosen.append(row["id"])

    for row in ranked:
        if len(chosen) >= target:
            break
        if row["id"] not in taken:
            taken.add(row["id"])
            chosen.append(row["id"])
    return chosen[:target]


def _table(rows: list[dict]) -> str:
    lines = []
    for row in rows:
        tags = ", ".join(json.loads(row["tags"] or "[]"))
        lines.append(
            f"img-{row['id']} | {row['captured_at'] or '?'} | {row['phase'] or 'ohne Phase'} | "
            f"e{row.get('emotion') or 0} m{row.get('moment') or 0} k{row.get('composition') or 0} | "
            f"{tags} | {row.get('reason') or ''}"
        )
    return "\n".join(lines)


def write_decisions(con: sqlite3.Connection, full_ids: list[int],
                    highlights: list[tuple[int, str]], all_ids: list[int]) -> None:
    """Menschliche Entscheidungen bleiben unangetastet - ein erneuter Lauf der
    Stufen 3-4 fasst sie nicht an (Design, Abschnitt 5)."""
    stamp = now()
    human = {
        r["image_id"] for r in con.execute("SELECT image_id FROM decision WHERE source = 'human'")
    }
    highlight_ids = {i for i, _ in highlights}
    for image_id in all_ids:
        if image_id in human:
            continue
        if image_id in highlight_ids:
            tier, rank = TIER_HIGHLIGHT, [i for i, _ in highlights].index(image_id) + 1
        elif image_id in set(full_ids):
            tier, rank = TIER_FULL, None
        else:
            tier, rank = TIER_OUT, None
        con.execute(
            """INSERT INTO decision (image_id, tier, source, rank, decided_at)
               VALUES (?, ?, 'model', ?, ?)
               ON CONFLICT(image_id) DO UPDATE SET
                 tier=excluded.tier, source='model', rank=excluded.rank,
                 decided_at=excluded.decided_at
               WHERE decision.source != 'human'""",
            (image_id, tier, rank, stamp),
        )
    con.commit()


def run(shoot: Path, con: sqlite3.Connection, cfg: dict, highlights: int, full: int,
        backend_name: str | None = None) -> dict:
    rows = candidates(con)
    if not rows:
        raise ValueError("Keine Repraesentanten - erst `fotocull scan` laufen lassen")

    ranked = rank_all(rows, cfg)
    full_ids = full_selection(rows, full, cfg)

    fixed_rows = [r for r in rows if r.get("decision_source") == "human"
                  and r.get("human_tier") == TIER_HIGHLIGHT]
    remaining = highlights - len(fixed_rows)
    picks: list[tuple[int, str]] = [
        (r["id"], r.get("reason") or "von Hand gesetzt")
        for r in sorted(fixed_rows, key=lambda r: r.get("human_rank") or 0)
    ]
    stats = backends.RunStats(backend="none", model="-")

    if remaining > 0:
        pool = [r for r in ranked if r["id"] not in {p[0] for p in picks}][:cfg["select"]["candidates"]]
        backend = backends.make(cfg, "select", backend_name)
        fixed = ""
        if fixed_rows:
            ids = ", ".join(f"img-{r['id']}" for r in fixed_rows)
            fixed = (f"- diese Bilder sind bereits von Hand gesetzt und zaehlen mit, "
                     f"schlage ihre Szene nicht erneut vor: {ids}\n")
        images = []
        if cfg["select"]["with_images"] and getattr(backend, "name", "") != "claude-cli":
            cache = cache_dir(shoot)
            images = [
                backends.ScoreItem(custom_id=f"img-{r['id']}",
                                   image_path=cache / f"{r['preview_sha1']}.jpg",
                                   phase=r["phase"], filename=r["filename"])
                for r in pool if r["preview_sha1"]
            ]
        chosen, stats = backend.select(_table(pool), remaining, fixed, images)
        by_id = {f"img-{r['id']}": r for r in pool}
        for pick in chosen:
            row = by_id.get(str(pick.get("id")))
            if row is not None and row["id"] not in {p[0] for p in picks}:
                picks.append((row["id"], str(pick.get("reason") or "")))

    # Highlights gehoeren immer auch in die Galerie.
    for image_id, _ in picks:
        if image_id not in full_ids:
            full_ids.append(image_id)

    write_decisions(con, full_ids, picks[:highlights], [r["id"] for r in rows])
    run_id = start_run(con, "select", stats, len(rows), "laeuft")
    finish_run(con, run_id, stats, len(picks))
    return {"highlights": len(picks[:highlights]), "full": len(full_ids),
            "candidates": len(rows), "backend": stats.backend, "billed": stats.billed}
