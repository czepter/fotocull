"""Stufe 4 - Auswahl, lokal.

Vollauswahl und Highlights sind reine Rechnung im Code, nachvollziehbar. Die Highlights
der Hochzeit folgen Facets Szenen: Szenen aus den Aufnahmezeiten, eine Quote je Phase,
je Phase zuerst ein Establisher, dann MMR ueber die Vektoren mit hoechstens einem Bild
je Szene. Ein Sprachmodell gibt es nicht mehr.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import numpy as np

from . import measure, wertung
from .score import PICKED, now, record_run

TIER_HIGHLIGHT, TIER_FULL, TIER_OUT = "highlight", "full", "out"

# Reihenfolge innerhalb einer Verortung: der Establisher eroeffnet, die
# Attribut-Klammer schliesst, dazwischen laeuft die Uhr weiter. Anker und
# Details bleiben so ineinander verschraenkt, wie sie fotografiert wurden.
SEQUENCE = {"establisher": 0, "anchor": 1, "detail": 1, "bracket": 2}


def role_of(row: dict) -> str:
    """Ein Shooting, das vor der Rollenachse bewertet wurde, hat keine Rolle.
    Es zaehlt dann als Anker, und die Auswahl rechnet wie frueher."""
    return row.get("role") or "anchor"


def minors_known(row: dict) -> bool:
    """Weiss die Auswahl etwas ueber Kinder in diesem Bild? Nur, wenn der Zero-Shot gelaufen ist
    und geantwortet hat (``score.minors``). Eine Gesichtsmessung allein zaehlt nicht: das
    Altersmodell hat an Hochzeitsbildern alle beschrifteten Kinder uebersehen (juengstes
    Gesicht 22 bis 37 Jahre), 'Gesicht gemessen, kein Kind erkannt' ist also keine Antwort."""
    return row.get("minors") is not None


def shows_minors(row: dict, cfg: dict | None = None) -> bool:
    """Sind Kinder oder Jugendliche im Bild - die eine Stelle, an der das entschieden wird.

    ``minors = score.minors ODER measure.min_age < 18``. Das Alter kommt aus dem Modell
    ``genderage`` (Stufe 1b), ``score.minors`` aus dem Zero-Shot (Stufe 3), der das Alter und
    einen Kind-Prompt verbindet. Ein Bild ohne ``score.minors`` (der Zero-Shot ist nicht
    gelaufen) gilt als *unbekannt* und damit als wahr, auch mit gemessenem Alter: ein Bild zu viel aus der Auswahl kostet wenig, ein Kind in einer Auswahl, die
    keins zeigen soll, viel (die alte Kostenasymmetrie)."""
    limit = int(((cfg or {}).get("zeroshot") or {}).get("min_age", 18))
    if row.get("minors"):
        return True
    age = row.get("min_age")
    if age is not None and age < limit:
        return True
    return not minors_known(row)


def focus_missed(row: dict) -> bool:
    """Motiv unscharf (Fokus daneben): die eine Stelle, an der die Auswahl das fragt. Das Urteil
    steht in ``measure.focus_miss`` (``wertung.apply_focus``); ein Bild ohne Urteil (NULL, nicht
    beurteilbar) bleibt in der Wahl."""
    return bool(row.get("focus_miss"))


def candidates(con: sqlite3.Connection) -> list[dict]:
    rows = con.execute(
        f"""SELECT i.id, i.filename, i.phase, i.captured_at, i.preview_sha1,
                  s.emotion, s.moment, s.composition, s.role, s.tags, s.minors,
                  t.sharpness, t.face_quality, t.verdict,
                  me.score AS measure_score, me.main_eyes_closed, me.min_age, me.faces,
                  me.focus_miss, me.focus_signal,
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
    # Ein Bild, das aus der Vorauswahl gefallen ist (Neuaufnahme, andere Serien), behielte
    # sonst sein altes Modell-Highlight. Entscheidungen von Hand bleiben immer.
    keep = set(all_ids)
    for (image_id,) in con.execute(
            "SELECT image_id FROM decision WHERE source != 'human'").fetchall():
        if image_id not in keep:
            con.execute("DELETE FROM decision WHERE image_id = ? AND source != 'human'", (image_id,))
    con.commit()


def _parse(ts: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(ts) if ts else None
    except ValueError:
        return None


def scenes(rows: list[dict], cfg: dict) -> dict[int, int]:
    """Szenen aus den Aufnahmezeiten, nach Facet (``api/routers/scenes.py``).

    Eine Luecke ueber ``gap_minutes`` beginnt eine neue Szene; mit ``adaptive`` wird die
    Luecke auf das ``adaptive_k``-fache des Medians der Abstaende geweitet (ein
    durchgehend fotografierter Tag behaelt die enge Grenze, ein spaerlicher lockert).
    Eine zu grosse Szene wird an ihrer groessten inneren Luecke geteilt, damit nie ein
    ganzer Tag eine Szene ist. Bilder ohne Zeit bilden je eine eigene.
    Gibt ``{image_id: scene_id}`` zurueck."""
    c = cfg["scenes"]
    timed = sorted(((r["id"], _parse(r.get("captured_at"))) for r in rows
                    if _parse(r.get("captured_at"))), key=lambda t: (t[1], t[0]))
    out: dict[int, int] = {}
    nxt = 0
    if timed:
        gap = c["gap_minutes"] * 60.0
        if c.get("adaptive", True):
            deltas = sorted(d for d in ((b[1] - a[1]).total_seconds()
                                        for a, b in zip(timed, timed[1:])) if d > 0)
            if deltas:
                gap = max(gap, c["adaptive_k"] * deltas[len(deltas) // 2])
        runs, cur = [], [timed[0]]
        for prev, item in zip(timed, timed[1:]):
            if (item[1] - prev[1]).total_seconds() > gap:
                runs.append(cur)
                cur = []
            cur.append(item)
        runs.append(cur)

        def split(run: list) -> list[list]:
            if len(run) <= c["max_scene_size"]:
                return [run]
            gaps = [((run[i][1] - run[i - 1][1]).total_seconds(), i) for i in range(1, len(run))]
            top = max(g for g, _ in gaps)
            mid = len(run) / 2
            at = min((i for g, i in gaps if g >= top - 1e-6), key=lambda i: abs(i - mid))
            return split(run[:at]) + split(run[at:])

        for run in runs:
            for chunk in split(run):
                for image_id, _ in chunk:
                    out[image_id] = nxt
                nxt += 1
    for r in rows:
        if r["id"] not in out:
            out[r["id"]] = nxt
            nxt += 1
    return out


def phase_quotas(rows: list[dict], total: int) -> dict[str, int]:
    """Highlights je Phase im Verhaeltnis ihres Anteils an den Kandidaten, mindestens
    eines je Phase (groesster Rest, damit die Summe stimmt). Gibt es mehr Phasen als
    Highlights, behalten die groessten Phasen ihr eines."""
    count: dict[str, int] = defaultdict(int)
    for r in rows:
        count[r["phase"] or "Hauptordner"] += 1
    if total <= 0 or not count:
        return {}
    if total <= len(count):
        return {p: 1 for p, _ in sorted(count.items(), key=lambda kv: -kv[1])[:total]}
    n = sum(count.values())
    quota = {p: max(1, int(total * c / n)) for p, c in count.items()}
    rest = sorted(count, key=lambda p: -((total * count[p] / n) - int(total * count[p] / n)))
    while sum(quota.values()) < total:
        for p in rest:
            quota[p] += 1
            if sum(quota.values()) >= total:
                break
    while sum(quota.values()) > total:                     # die Mindestwerte haben zu viel gegeben
        p = max((p for p in quota if quota[p] > 1), key=lambda p: quota[p], default=None)
        if p is None:
            break
        quota[p] -= 1
    return quota


def human_highlights(con: sqlite3.Connection) -> list[dict]:
    """Alle Highlights von Hand im ganzen Shooting, auch solche, die gerade nicht zu den
    Kandidaten gehoeren (ausgeschlossen, aus der Vorauswahl gefallen): jedes zaehlt gegen N."""
    return [dict(r) for r in con.execute(
        """SELECT d.image_id AS id, i.phase, i.captured_at, d.rank AS human_rank
           FROM decision d JOIN image i ON i.id = d.image_id
           WHERE d.source = 'human' AND d.tier = 'highlight' ORDER BY d.rank, i.captured_at""")]


def model_quota(rows: list[dict], humans: list[dict], total: int, budget: int) -> dict[str, int]:
    """Wie viele Highlights das *Modell* je Phase noch waehlt. Die Quote je Phase gilt fuer
    alle ``total`` Highlights; die Bilder von Hand zaehlen zur Quote ihrer Phase. Was ein
    Phase an Hand-Bildern ueber die Quote hinaus hat, ist verbraucht: das Modell bekommt
    insgesamt nur ``budget`` (= N minus alle Hand-Highlights), und was eine Phase nicht
    fuellen kann (zu wenig Bilder), faellt auf die anderen."""
    phase = lambda r: r.get("phase") or "Hauptordner"                 # noqa: E731
    quota = phase_quotas([{"phase": phase(r)} for r in rows]
                         + [{"phase": phase(h)} for h in humans if h["id"] not in {r["id"] for r in rows}],
                         total)
    avail: dict[str, int] = defaultdict(int)
    for r in rows:
        avail[phase(r)] += 1
    have: dict[str, int] = defaultdict(int)
    for h in humans:
        have[phase(h)] += 1
    rem = {p: min(max(0, q - have[p]), avail[p]) for p, q in quota.items()}
    while sum(rem.values()) > budget:
        biggest = max((p for p in rem if rem[p] > 0), key=lambda p: rem[p])
        rem[biggest] -= 1
    # Fehlt etwas (eine Phase hat zu wenig Bilder, oder die Hand-Bilder haben eine Phase
    # ueber ihre Quote gefuellt): die anderen nehmen es, die groessten zuerst.
    order = sorted(avail, key=lambda p: -avail[p])
    while sum(rem.values()) < budget:
        grew = False
        for p in order:
            if rem.get(p, 0) < avail[p] and sum(rem.values()) < budget:
                rem[p] = rem.get(p, 0) + 1
                grew = True
        if not grew:
            break
    return rem


def wedding_highlights(rows: list[dict], vectors: dict[int, np.ndarray], total: int,
                       cfg: dict, humans: list[dict], scene_rows: list[dict] | None = None
                       ) -> list[int]:
    """Die Highlights der Hochzeit, ohne Sprachmodell. ``total`` ist N; ``humans`` alle
    Highlights von Hand (sie stehen fest und zaehlen gegen N, in jeder Phase). Gibt nur die
    Bilder zurueck, die das Modell dazuwaehlt: genau ``N - len(humans)``, soweit es genug
    Kandidaten gibt.

    1. Quote je Phase (``model_quota``), um die Hand-Bilder der Phase gekuerzt.
    2. Jede Phase beginnt mit ihrem besten Establisher, wenn es einen gibt.
    3. Die Rollenquote (``role_floor``) hebt Details und Klammern in die Auswahl, im
       Verhaeltnis ihres Anteils an der Phase, mindestens eines, wo es Material gibt.
    4. Den Rest holt MMR ueber die Vektoren, hoechstens ein Bild je Szene; erzwingt die
       Quote mehr, kommen weitere Bilder aus schon belegten Szenen.
    Die Szenen entstehen aus den Aufnahmezeiten *aller* Kandidaten (``scene_rows``), nicht
    nur der besten, sonst wuerde die Luecke zwischen den Zeiten der Auswahl bestimmt.
    Die Reihenfolge stellt ``sequence`` her."""
    scene = scenes((scene_rows if scene_rows is not None else rows)
                   + [h for h in humans if "captured_at" in h], cfg)
    lam = float(cfg["select"]["mmr_lambda"])
    floor = float(cfg["select"]["role_floor"])
    budget = max(0, total - len(humans))
    quota = model_quota(rows, humans, total, budget)
    by_phase: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_phase[r["phase"] or "Hauptordner"].append(r)

    human_ids = [h["id"] for h in humans]
    picks: list[int] = []
    used = {scene.get(i) for i in human_ids}

    def take(row: dict) -> None:
        picks.append(row["id"])
        used.add(scene.get(row["id"]))

    for phase, left in quota.items():
        members = [r for r in by_phase.get(phase, []) if r["id"] not in picks]
        if left <= 0 or not members:
            continue
        members.sort(key=lambda r: r["total"], reverse=True)
        chosen: list[dict] = []

        def free(pool: list[dict], strict: bool = True) -> list[dict]:
            return [r for r in pool if r not in chosen
                    and (not strict or scene.get(r["id"]) not in used)]

        # 2. Establisher zuerst
        est = free([r for r in members if role_of(r) == "establisher"], strict=False)
        if est:
            take(est[0]); chosen.append(est[0]); left -= 1
        # 3. Rollenquote fuer Details und Klammern
        for role in ("detail", "bracket"):
            pool = [r for r in members if role_of(r) == role]
            if not pool or left <= 0:
                continue
            n_floor = max(1, round(left * len(pool) / len(by_phase[phase]) * floor))
            for r in free(pool)[:min(n_floor, left)]:
                take(r); chosen.append(r); left -= 1
        # 4. MMR, eine Szene hoechstens einmal
        for strict in (True, False):
            while left > 0:
                cand = free(members, strict)
                if not cand:
                    break
                got = mmr(cand, vectors, 1, lam, fixed=human_ids + picks)
                row = next(r for r in cand if r["id"] == got[0])
                take(row); chosen.append(row); left -= 1
    return picks


def run(shoot: Path, con: sqlite3.Connection, cfg: dict, highlights: int, full: int,
        targets: dict[str, int] | None = None,
        exclude_minors: bool = False) -> dict:
    wertung.refresh(con, cfg)          # die Wertung folgt der Arbeitsweise von jetzt
    rows = candidates(con)
    if not rows:
        raise ValueError("Keine Repraesentanten - erst `fotocull scan` laufen lassen")
    genre = wertung.genre_of(cfg)
    if exclude_minors and not any(minors_known(r) for r in rows):
        # Sonst schloesse der Lauf stumm alles aus (alles "unbekannt") oder nichts.
        raise ValueError("Kinder ausschließen braucht die Modelle: noch kein Bild ist "
                         "bewertet (Einstellungen › Lokale Modelle, dann messen und bewerten).")

    # Ausgeschlossene Bilder fallen nur aus der Wahl, nicht aus dem Shooting:
    # sie bleiben in ``rows`` und bekommen unten die Stufe 'out'. In der
    # Durchsicht sind sie damit weiter sichtbar, im Export nicht.
    # Motiv unscharf (Fokus daneben) kommt nie von selbst in die Auswahl, auch als einziges Bild
    # ohne Serie nicht. Eine Entscheidung von Hand geht vor: ``write_decisions`` fasst sie nicht an,
    # und ``human_highlights`` zaehlt sie unabhaengig vom Pool.
    pool = [r for r in rows if not (exclude_minors and shows_minors(r, cfg))
            and not focus_missed(r)]
    never_highlight: set[int] = set()
    if genre == "portrait":
        # Harte Regel: Augen zu beim Hauptgesicht ist nie ein Highlight und kommt
        # in die Vollauswahl nur, wenn die Serie nichts anderes hat. Von Hand
        # gesetzte Entscheidungen gehen vor (write_decisions fasst sie nicht an).
        never_highlight = {r["id"] for r in pool if r.get("main_eyes_closed")}
        hand = {r["id"] for r in pool if r.get("decision_source") == "human"}
        keep, _drop = without_closed_eyes(pool)
        pool = keep + [r for r in _drop if r["id"] in hand]
    ranked = rank_all(pool, cfg)
    full_ids = (per_phase_selection(pool, targets, cfg) if targets
                else full_selection(pool, full, cfg))

    # Highlights von Hand zaehlen alle gegen N, auch die ausserhalb des Pools.
    humans = human_highlights(con)
    human_ids = {h["id"] for h in humans}
    budget = max(0, highlights - len(humans))
    ids, matrix = measure.embeddings(con)
    vectors = dict(zip(ids, matrix)) if ids else {}
    cand = [r for r in ranked if r["id"] not in human_ids
            and r["id"] not in never_highlight][:max(int(cfg["select"]["candidates"]), highlights)]
    if budget == 0:
        model_picks: list[int] = []
    elif genre == "hochzeit":
        model_picks = wedding_highlights(cand, vectors, highlights, cfg, humans, rows)
    else:
        # Portrait und Landschaft: Wertung mit Vielfalt.
        model_picks = mmr(cand, vectors, budget, float(cfg["select"]["mmr_lambda"]),
                          fixed=sorted(human_ids))
    in_pool_humans = [h["id"] for h in humans if h["id"] in {r["id"] for r in rows}]
    picks = in_pool_humans + model_picks

    # Highlights gehoeren immer auch in die Galerie.
    for image_id in picks:
        if image_id not in full_ids:
            full_ids.append(image_id)
    full_ids = sequence(rows, full_ids)
    if genre == "hochzeit":
        # Die Folge der Highlights ist die Reportage-Reihenfolge, nicht die Wahlreihenfolge.
        picks = sequence(rows, picks)

    write_decisions(con, full_ids, picks, [r["id"] for r in rows])
    n_high = con.execute("SELECT COUNT(*) FROM decision WHERE tier = 'highlight'").fetchone()[0]
    record_run(con, "select", "mmr", len(rows), n_high, "lokal, ohne Sprachmodell")
    return {"highlights": n_high, "full": len(full_ids),
            "candidates": len(rows),
            "excluded": sum(1 for r in rows if exclude_minors and shows_minors(r, cfg)),
            "focus_missed": sum(1 for r in rows if focus_missed(r))}
