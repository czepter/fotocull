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

import numpy as np

from . import backends, measure, wertung
from .db import cache_dir
from .score import PICKED, finish_run, now, start_run

TIER_HIGHLIGHT, TIER_FULL, TIER_OUT = "highlight", "full", "out"

# Reihenfolge innerhalb einer Verortung: der Establisher eroeffnet, die
# Attribut-Klammer schliesst, dazwischen laeuft die Uhr weiter. Anker und
# Details bleiben so ineinander verschraenkt, wie sie fotografiert wurden.
SEQUENCE = {"establisher": 0, "anchor": 1, "detail": 1, "bracket": 2}


def role_of(row: dict) -> str:
    """Ein Shooting, das vor der Rollenachse bewertet wurde, hat keine Rolle.
    Es zaehlt dann als Anker, und die Auswahl rechnet wie frueher."""
    return row.get("role") or "anchor"


def shows_minors(row: dict) -> bool:
    """Sind Kinder oder Jugendliche im Bild?

    Das Modell beantwortet das seit der Filterachse direkt. Aeltere Bewertungen
    haben das Feld nicht; fuer die bleibt der Tag ``child`` - ungenauer, weil
    das Modell nur bis zu drei Tags vergibt und ein Kind im Gruppenbild dabei
    untergehen kann. Ein Shooting, dessen Bewertung von vorher stammt, sollte
    fuer den Filter neu bewertet werden.
    """
    if row.get("minors") is not None:
        return bool(row["minors"])
    try:
        return "child" in json.loads(row.get("tags") or "[]")
    except (TypeError, ValueError):
        return False


def candidates(con: sqlite3.Connection) -> list[dict]:
    rows = con.execute(
        f"""SELECT i.id, i.filename, i.phase, i.captured_at, i.preview_sha1,
                  s.emotion, s.moment, s.composition, s.role, s.tags, s.minors,
                  t.sharpness, t.face_quality, t.verdict,
                  me.score AS measure_score, me.main_eyes_closed,
                  (SELECT cluster_id FROM cluster_member WHERE image_id = i.id) AS cluster_id,
                  d.tier AS human_tier, d.source AS decision_source, d.rank AS human_rank
           FROM ({PICKED}) k
           JOIN image i ON i.id = k.image_id
           LEFT JOIN score s ON s.image_id = i.id
           LEFT JOIN technical t ON t.image_id = i.id
           LEFT JOIN measure me ON me.image_id = i.id
           LEFT JOIN decision d ON d.image_id = i.id
           ORDER BY i.captured_at"""
    ).fetchall()
    return [dict(r) for r in rows]


def total_score(row: dict, cfg: dict, max_sharp: float) -> float:
    """Ein Bild ohne Bewertung zaehlt als 0 (Design, Abschnitt 11) - es
    verschwindet dadurch nicht, es steht nur hinten.

    Mit Messung (``measure.score``, im Shooting gerankt):
    - Hochzeit: die Messung ersetzt ``technik_normalisiert`` als vierter Summand,
      ``0,35 emotion + 0,25 moment + 0,15 composition + 0,25 messung``.
    - Portrait und Landschaft: die Wertung der Arbeitsweise allein; Emotion und
      Moment liefern die Messmodelle nicht.
    Ohne Messung (aeltere Shootings, Paket fehlt) rechnet die alte Formel."""
    w = cfg["select"]
    genre = wertung.genre_of(cfg)
    measured = row.get("measure_score")
    if measured is not None and genre != "hochzeit":
        return float(measured)
    if measured is not None:
        g = cfg["genre"]["hochzeit"]["weights"]
        return (
            g["emotion"] * (row.get("emotion") or 0) / 10
            + g["moment"] * (row.get("moment") or 0) / 10
            + g["composition"] * (row.get("composition") or 0) / 10
            + g["messung"] * float(measured)
        )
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
    max_sharp = max((r.get("sharpness") or 0.0 for r in rows), default=0.0) or 1.0
    for row in rows:
        row["total"] = total_score(row, cfg, max_sharp)
    return sorted(rows, key=lambda r: r["total"], reverse=True)


def full_selection(rows: list[dict], target: int, cfg: dict) -> list[int]:
    """Absteigend sortieren bis zur Zielgroesse, mit einer Nebenbedingung: jede
    Rolle jeder Phase bekommt ihren Anteil am Gesamtbestand, gedaempft, aber
    mindestens ein Bild.

    Der Anteil statt einer festen Zahl, weil beides vorkommt: eine Phase, in der
    eine Stunde lang Deko und Location fotografiert wurde, und eine Verortung
    innerhalb der Stadt, fuer die zwei Totalen existieren. Eine feste Zahl waere
    fuer die erste zu klein und fuer die zweite zu gross.

    Ohne die Rolle in der Bedingung gewinnen die Anker: der Score rechnet zu 70
    Prozent aus emotion und moment, und beides ist bei Establishern und Details
    per Definition niedrig.
    """
    ranked = rank_all(rows, cfg)
    by_phase: dict[str | None, list[dict]] = defaultdict(list)
    for row in ranked:
        by_phase[row["phase"]].append(row)

    total = len(ranked)

    chosen: list[int] = []
    taken: set[int] = set()

    def take(row: dict) -> None:
        if row["id"] not in taken:
            taken.add(row["id"])
            chosen.append(row["id"])

    for phase, members in by_phase.items():
        if phase is None:
            continue      # ohne Phase: keine Quote, aber sonst gleichberechtigt
        by_role: dict[str, list[dict]] = defaultdict(list)
        for row in members:
            by_role[role_of(row)].append(row)
        for group in by_role.values():
            # Mindestens eines: abgerundet faellt eine Rolle mit drei Bildern in
            # einer Phase auf null, und genau das war der Fehler - die Quote
            # haette dann fuer kleine Gruppen gar nicht gegriffen.
            floor = max(1, round(target * (len(group) / total)
                                 * cfg["select"]["role_floor"]))
            for row in group[:floor]:
                take(row)

    for row in ranked:
        if len(chosen) >= target:
            break
        take(row)
    return chosen[:target]


def mmr(rows: list[dict], vectors: dict[int, np.ndarray], k: int, lam: float,
        fixed: list[int] | None = None) -> list[int]:
    """Highlights ohne Sprachmodell: Wertung gegen Vielfalt (Maximal Marginal
    Relevance). Jede Runde nimmt das Bild mit dem besten
    ``lam * Wertung - (1 - lam) * aehnlichstes_schon_gewaehltes``; die Aehnlichkeit
    ist der Kosinus der Embeddings. Sonst waeren die zehn besten Bilder zehn Mal
    dieselbe Pose. ``fixed`` sind von Hand gesetzte Highlights: sie zaehlen als
    schon gewaehlt, damit das Verfahren ihre Szene nicht noch einmal vorschlaegt.
    Ein Bild ohne Vektor hat keine Aehnlichkeit zu irgendwem."""
    by_id = {r["id"]: r for r in rows}
    chosen: list[int] = []
    anchors = [i for i in (fixed or []) if i in vectors]
    left = [r["id"] for r in sorted(rows, key=lambda r: r["total"], reverse=True)]
    while left and len(chosen) < k:
        have = [vectors[i] for i in [*anchors, *chosen] if i in vectors]

        def value(i: int) -> float:
            sim = max((float(vectors[i] @ v) for v in have), default=0.0) if i in vectors else 0.0
            return lam * by_id[i]["total"] - (1 - lam) * sim

        best = max(left, key=value)          # Gleichstand: das hoeher gewertete, die Liste ist sortiert
        chosen.append(best)
        left.remove(best)
    return chosen


def without_closed_eyes(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """Portrait: Augen zu beim Hauptgesicht. Gibt (behalten, gestrichen) zurueck.
    Gestrichen wird nur, wo die Serie ein anderes Bild mit offenen Augen hat -
    sonst haette sie keinen Vertreter mehr, und ein Portrait mit einem
    Lidschlag ist besser als gar keines."""
    open_by_series: dict[int | None, int] = defaultdict(int)
    for r in rows:
        if not r.get("main_eyes_closed"):
            open_by_series[r.get("cluster_id")] += 1
    keep, drop = [], []
    for r in rows:
        closed = bool(r.get("main_eyes_closed"))
        (drop if closed and open_by_series.get(r.get("cluster_id"), 0) > 0 else keep).append(r)
    return keep, drop


def per_phase_selection(rows: list[dict], targets: dict[str, int],
                        cfg: dict) -> list[int]:
    """Eine Zielzahl je Unterordner statt einer fuer das ganze Shooting.

    Der Schnellweg fragt den Fotografen nach einer Gesamtzahl und verteilt sie
    vorher sichtbar auf die Unterordner. Jede Phase waehlt danach fuer sich -
    mit derselben Rollenquote wie sonst, nur eben innerhalb ihres Kontingents.
    """
    by_phase: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_phase[row["phase"] or "Hauptordner"].append(row)

    chosen: list[int] = []
    for phase, members in by_phase.items():
        chosen += full_selection(members, int(targets.get(phase, 0)), cfg)
    return chosen


def sequence(rows: list[dict], chosen: list[int]) -> list[int]:
    """Bringt die Auswahl in Reportage-Reihenfolge: Phasen in ihrer zeitlichen
    Folge, innerhalb einer Phase Establisher zuerst und Klammer zuletzt.

    Die Phasen werden nach ihrer fruehesten Aufnahme sortiert, nicht nach dem
    Ordnernamen - ein Ordner heisst auch mal `Getting Ready` statt `01 ...`.
    """
    first: dict[str | None, str] = {}
    for row in sorted(rows, key=lambda r: r.get("captured_at") or ""):
        first.setdefault(row["phase"], row.get("captured_at") or "")

    picked = [r for r in rows if r["id"] in set(chosen)]
    picked.sort(key=lambda r: (first.get(r["phase"], ""),
                               SEQUENCE.get(role_of(r), 1),
                               r.get("captured_at") or ""))
    return [r["id"] for r in picked]


def _table(rows: list[dict]) -> str:
    lines = []
    for row in rows:
        tags = ", ".join(json.loads(row["tags"] or "[]"))
        lines.append(
            f"img-{row['id']} | {row['captured_at'] or '?'} | {row['phase'] or 'ohne Phase'} | "
            f"{role_of(row)} | "
            f"e{row.get('emotion') or 0} m{row.get('moment') or 0} k{row.get('composition') or 0} | "
            f"{tags}"
        )
    return "\n".join(lines)


def write_decisions(con: sqlite3.Connection, full_ids: list[int],
                    highlights: list[int], all_ids: list[int]) -> None:
    """Menschliche Entscheidungen bleiben unangetastet - ein erneuter Lauf der
    Stufen 3-4 fasst sie nicht an (Design, Abschnitt 5)."""
    stamp = now()
    full_rank = {image_id: n for n, image_id in enumerate(full_ids, start=1)}
    human = {
        r["image_id"] for r in con.execute("SELECT image_id FROM decision WHERE source = 'human'")
    }
    highlight_ids = set(highlights)
    for image_id in all_ids:
        if image_id in human:
            continue
        if image_id in highlight_ids:
            tier, rank = TIER_HIGHLIGHT, highlights.index(image_id) + 1
        elif image_id in full_rank:
            tier, rank = TIER_FULL, full_rank[image_id]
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
        backend_name: str | None = None,
        targets: dict[str, int] | None = None,
        exclude_minors: bool = False) -> dict:
    wertung.refresh(con, cfg)          # die Wertung folgt der Arbeitsweise von jetzt
    rows = candidates(con)
    if not rows:
        raise ValueError("Keine Repraesentanten - erst `fotocull scan` laufen lassen")
    genre = wertung.genre_of(cfg)

    # Ausgeschlossene Bilder fallen nur aus der Wahl, nicht aus dem Shooting:
    # sie bleiben in ``rows`` und bekommen unten die Stufe 'out'. In der
    # Durchsicht sind sie damit weiter sichtbar, im Export nicht.
    pool = [r for r in rows if not (exclude_minors and shows_minors(r))]
    never_highlight: set[int] = set()
    if genre == "portrait":
        # Harte Regel: Augen zu beim Hauptgesicht ist nie ein Highlight und kommt
        # in die Vollauswahl nur, wenn die Serie nichts anderes hat. Von Hand
        # gesetzte Entscheidungen gehen vor (write_decisions fasst sie nicht an).
        never_highlight = {r["id"] for r in pool if r.get("main_eyes_closed")}
        humans = {r["id"] for r in pool if r.get("decision_source") == "human"}
        keep, _drop = without_closed_eyes(pool)
        pool = keep + [r for r in _drop if r["id"] in humans]
    ranked = rank_all(pool, cfg)
    full_ids = (per_phase_selection(pool, targets, cfg) if targets
                else full_selection(pool, full, cfg))

    fixed_rows = [r for r in pool if r.get("decision_source") == "human"
                  and r.get("human_tier") == TIER_HIGHLIGHT]
    remaining = highlights - len(fixed_rows)
    picks: list[int] = [
        r["id"] for r in sorted(fixed_rows, key=lambda r: r.get("human_rank") or 0)
    ]
    stats = backends.RunStats(backend="none", model="-")

    if remaining > 0 and genre != "hochzeit":
        # Portrait und Landschaft: Wertung mit Vielfalt, ohne Sprachmodell.
        ids, matrix = measure.embeddings(con)
        vectors = dict(zip(ids, matrix))
        cand = [r for r in ranked if r["id"] not in set(picks)
                and r["id"] not in never_highlight][:cfg["select"]["candidates"]]
        picks += mmr(cand, vectors, remaining, float(cfg["select"]["mmr_lambda"]),
                     fixed=list(picks))
        stats = backends.RunStats(backend="lokal", model="mmr", billed=False,
                                  note="Wertung mit Vielfalt, ohne Sprachmodell")
    elif remaining > 0:
        pool = [r for r in ranked if r["id"] not in set(picks)][:cfg["select"]["candidates"]]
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
            if row is not None and row["id"] not in picks:
                picks.append(row["id"])

    # Highlights gehoeren immer auch in die Galerie.
    for image_id in picks:
        if image_id not in full_ids:
            full_ids.append(image_id)
    full_ids = sequence(rows, full_ids)

    write_decisions(con, full_ids, picks[:highlights], [r["id"] for r in rows])
    run_id = start_run(con, "select", stats, len(rows), "läuft")
    finish_run(con, run_id, stats, len(picks))
    return {"highlights": len(picks[:highlights]), "full": len(full_ids),
            "candidates": len(rows), "excluded": len(rows) - len(pool),
            "backend": stats.backend, "billed": stats.billed}
