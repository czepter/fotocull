"""Stufe 2.5 - Vorauswahl.

Die Serien-Stufe kennt nur einen Repraesentanten je Serie, und den waehlt sie
aus Schaerfe, Gesichtszahl und Gesichtsqualitaet. Das reicht fuer "welches ist
technisch das beste", nicht fuer "welche zwei erzaehlen etwas Verschiedenes":
in acht Aufnahmen desselben Lachens steckt manchmal ein zweiter Ausdruck, den
kein Laplacian sieht.

Also sieht hier ein Modell die ganze Serie nebeneinander und waehlt bis zu drei
Bilder. Was es waehlt, geht in die Bewertung; der Rest der Serie bleibt in der
Datenbank und in der Durchsicht sichtbar, wird aber nicht mehr bewertet.

Grosse Serien werden vorher technisch beschnitten (``max_candidates``): 40
Rueckenaufnahmen aus einer Sekunde kosten sonst 40 Bilder im Aufruf, ohne dass
die letzten 32 noch etwas beitragen.
"""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from . import backends
from .cluster import pick_representative
from .db import cache_dir
from .score import finish_run, start_run, summarise

def groups(con: sqlite3.Connection, cfg: dict) -> list[list[dict]]:
    """Serien, die noch keine Vorauswahl haben, technisch vorsortiert und auf
    ``max_candidates`` beschnitten. Serien mit einem Bild kommen nicht vor -
    dort gibt es nichts zu vergleichen."""
    limit = max(2, int(cfg["shortlist"]["max_candidates"]))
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
                      me.score, me.dynamic_range, me.main_eyes_closed
               FROM cluster_member m
               JOIN image i ON i.id = m.image_id
               LEFT JOIN technical t ON t.image_id = i.id
               LEFT JOIN measure me ON me.image_id = i.id
               WHERE m.cluster_id = ? AND i.preview_sha1 IS NOT NULL
               ORDER BY i.captured_at, i.id""", (cid,))]
        if len(rows) < 2:
            continue                       # ohne Preview bleibt nichts zu zeigen
        out.append({"cluster_id": cid, "rows": _besten(rows, cfg, limit)})
    return out


def _besten(rows: list[dict], cfg: dict, limit: int) -> list[dict]:
    """Technische Reihenfolge, wie sie schon den Repraesentanten waehlt - nur
    eben nicht nur den ersten. Die Zeitfolge bleibt innerhalb der Auswahl
    erhalten, damit das Modell die Serie so sieht, wie sie entstanden ist."""
    if len(rows) <= limit:
        return rows
    reihe = []
    rest = list(rows)
    while rest and len(reihe) < limit:
        bester = pick_representative(rest, cfg)
        reihe.append(bester)
        rest = [r for r in rest if r["id"] != bester]
    behalten = set(reihe)
    return [r for r in rows if r["id"] in behalten]


def items_for(shoot: Path, rows: list[dict]) -> list[backends.ScoreItem]:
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


def store(con: sqlite3.Connection, cluster_id: int, image_ids: list[int]) -> None:
    """Raenge setzen. Erst zuruecksetzen: ein zweiter Lauf ueber dieselbe Serie
    darf keine Auswahl aus dem vorigen stehen lassen."""
    con.execute("UPDATE cluster_member SET pick_rank = NULL WHERE cluster_id = ?",
                (cluster_id,))
    for rang, image_id in enumerate(image_ids, start=1):
        con.execute(
            "UPDATE cluster_member SET pick_rank = ? WHERE cluster_id = ? AND image_id = ?",
            (rang, cluster_id, image_id))


def local_order(rows: list[dict], cfg: dict) -> list[int]:
    """Reihenfolge einer Serie nach Wertung der Arbeitsweise, ohne Modellaufruf.

    Nur der *Vertreter* einer Landschaftsserie folgt dem Dynamikumfang
    (``cluster.pick_representative``); welche Bilder der Serie weiterkommen,
    entscheidet die Wertung. Beim Portrait kommen geschlossene Augen beim
    Hauptgesicht hinter jedes offene Bild. Ohne Messung entscheidet wie sonst die
    Technik - dann ohne den Dynamikumfang, den der Vertreter-Zweig liest."""
    genre = (cfg.get("shoot") or {}).get("genre")
    if any(r.get("score") is not None for r in rows):
        def key(r: dict):
            closed = bool(r.get("main_eyes_closed")) and genre == "portrait"
            return (closed, -(r["score"] if r.get("score") is not None else -1.0), r["id"])
        return [r["id"] for r in sorted(rows, key=key)]
    rest = [{**r, "dynamic_range": None, "score": None} for r in rows]
    out: list[int] = []
    while rest:
        offen = ([r for r in rest if not r.get("main_eyes_closed")] or rest
                 ) if genre == "portrait" else rest
        best = pick_representative(offen, cfg)
        out.append(best)
        rest = [r for r in rest if r["id"] != best]
    return out


def run_local(con: sqlite3.Connection, cfg: dict,
              progress: Callable[[int, int, str], None] | None = None) -> dict:
    """Portrait und Landschaft: je Serie die ``max_picks`` besten nach Wertung.
    Kein Backend, kein Netz, keine Kosten."""
    n = max(1, int(cfg["shortlist"]["max_picks"]))
    offen = groups(con, cfg)
    for done, g in enumerate(offen, start=1):
        store(con, g["cluster_id"], local_order(g["rows"], cfg)[:n])
        if progress:
            progress(done, len(offen), g["rows"][0]["filename"])
    stats = backends.RunStats(backend="lokal", model="wertung", billed=False,
                              note="nach Wertung der Arbeitsweise, ohne Modellaufruf")
    run_id = start_run(con, "shortlist", stats, len(offen), "läuft")
    finish_run(con, run_id, stats, len(offen))
    return {"groups": len(offen), "picked": sum(min(n, len(g["rows"])) for g in offen),
            "computed": len(offen), "state": "fertig", "backend": "lokal", "billed": False}


def run(shoot: Path, con: sqlite3.Connection, cfg: dict, backend_name: str | None = None,
        progress: Callable[[int, int, str], None] | None = None) -> dict:
    """Ein Aufruf je Serie, mehrere davon nebeneinander.

    Faellt eine Serie aus - kein ``pick`` im Backend, Zeitueberschreitung,
    Schema-Verstoss - dann bekommt sie die technische Reihenfolge und ihr bester
    Kandidat den Rang 1. Ein Shooting bleibt so immer vollstaendig; was gerechnet
    statt gesehen wurde, steht in den Notizen des Laufs.
    """
    from . import wertung

    wertung.refresh(con, cfg)
    if wertung.genre_of(cfg) != "hochzeit":
        return run_local(con, cfg, progress)
    alle = groups(con, cfg)
    n = max(1, int(cfg["shortlist"]["max_picks"]))
    klein = max(2, int(cfg["shortlist"].get("min_group", 2)))
    # Kleine Serien kosten einen Aufruf und bringen wenig: bei zwei fast gleichen
    # Bildern entscheidet die Technik so gut wie das Modell. Wo die Grenze liegt,
    # steht in den Einstellungen.
    gerechnet = [g for g in alle if len(g["rows"]) < klein]
    offen = [g for g in alle if len(g["rows"]) >= klein]
    for gruppe in gerechnet:
        store(con, gruppe["cluster_id"], [pick_representative(gruppe["rows"], cfg)])
    con.commit()
    if not offen:
        return {"groups": 0, "picked": len(gerechnet), "computed": len(gerechnet),
                "state": "fertig"}

    backend = backends.make(cfg, "shortlist", backend_name)
    waehlt = getattr(backend, "pick", None)
    stats = backends.RunStats(backend=getattr(backend, "name", "?"),
                              model=getattr(backend, "model", "?"))
    if waehlt is None:
        stats.note = "Backend kann keine Serien vergleichen, technisch entschieden"
    errors: list[str] = []

    def eine(gruppe: dict) -> tuple[dict, list[int], backends.RunStats | None, str | None]:
        rows = gruppe["rows"]
        if waehlt is None:
            return gruppe, [pick_representative(rows, cfg)], None, None
        try:
            ids, teil = waehlt(items_for(shoot, rows), n)
        except (backends.BackendError, OSError, ValueError) as exc:
            return gruppe, [pick_representative(rows, cfg)], None, str(exc)
        gewaehlt = [int(k.removeprefix("img-")) for k in ids][:n]
        return gruppe, gewaehlt, teil, None

    picked = 0
    done = 0
    workers = max(1, int(cfg["shortlist"].get("workers", 3)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for gruppe, ids, teil, fehler in pool.map(eine, offen):
            if teil:
                stats.input_tokens += teil.input_tokens
                stats.output_tokens += teil.output_tokens
                stats.cost_usd += teil.cost_usd
                stats.backend, stats.model, stats.billed = teil.backend, teil.model, teil.billed
            if fehler:
                errors.append(f"Serie {gruppe['cluster_id']}: {fehler}")
            store(con, gruppe["cluster_id"], ids)
            picked += len(ids)
            done += 1
            if progress:
                progress(done, len(offen), gruppe["rows"][0]["filename"])
    con.commit()

    run_id = start_run(con, "shortlist", stats, len(offen), "läuft")
    if errors:
        stats.note = (f"{stats.note}; " if stats.note else "") + \
            f"{len(errors)} Serien technisch entschieden: {summarise(errors)}"
    finish_run(con, run_id, stats, done)
    return {"groups": len(offen), "picked": picked + len(gerechnet),
            "computed": len(gerechnet), "errors": errors, "state": "fertig",
            "backend": stats.backend, "billed": stats.billed, "cost_usd": stats.cost_usd}
