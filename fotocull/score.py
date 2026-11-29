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

from . import config, measure, prompts, wertung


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


def _config_part(cfg: dict | None) -> list:
    """Was an den Schwellen und Prompts haengt: Prompt-Hash, die Zahlen von ``zeroshot`` und die
    Schwellen einzelner Tags. Ohne ``cfg`` gelten die Vorgaben. Aendert sich eines, ist die
    Bewertung veraltet."""
    z = (cfg or config.load()).get("zeroshot") or {}
    return [prompts.prompt_hash(), sorted((k, v) for k, v in z.items()),
            sorted(prompts.TAG_THRESHOLD.items())]


def bases(con: sqlite3.Connection, cfg: dict | None = None) -> dict[int, str]:
    """Woraus die Bewertung je Bild entsteht. Aendert sich eines davon, ist sie veraltet:

    - Gesichtsmessung (Modell, Anzahl, juengstes Alter, Anteil) und Bildvektor (Modell, Anfang
      der Zahlen);
    - was die Rolle bestimmt: Motivanteil, Bildaufbau, Gesichtsanteil;
    - was die Klammer bestimmt: die Serie des Bildes, seine Phase und, wer in dieser Phase
      noch ohne Gesicht ist (die Klammer vergleicht gegen die anderen Bilder der Phase);
    - Schwellen und Prompts (``_config_part``);
    - mit dem Zusatz ``vlm_tags`` seine Antwort.

    Alles Eingaben, nie Ausgaben der Bewertung: ein zweiter Lauf ohne Aenderung findet nichts."""
    vec = {r["image_id"]: (r["model"], r["vector"][:32]) for r in con.execute(
        "SELECT image_id, model, vector FROM embedding")}
    # Die Serie als Schluessel aus ihren Mitgliedern, nicht aus der Nummer: die Nummern wechseln
    # bei jedem Neu-Gruppieren, auch wenn dieselben Bilder zusammenliegen.
    members: dict[int, list[int]] = {}
    for r in con.execute("SELECT cluster_id, image_id FROM cluster_member"):
        members.setdefault(r["cluster_id"], []).append(r["image_id"])
    key = {cid: hashlib.sha1(json.dumps(sorted(ids)).encode()).hexdigest()[:8]
           for cid, ids in members.items()}
    rows = [dict(r) for r in con.execute(
        """SELECT m.image_id, m.passes, m.faces, m.min_age, m.face_ratio, m.subject_ratio,
                  m.composition, m.vlm_tags, m.vlm_role, m.vlm_minors, i.phase,
                  (SELECT cluster_id FROM cluster_member WHERE image_id = m.image_id) AS cl
           FROM measure m JOIN image i ON i.id = m.image_id""")]
    for r in rows:
        r["cl"] = key.get(r["cl"])
    faceless: dict = {}
    for r in rows:
        if r["faces"] == 0:
            faceless.setdefault(r["phase"], []).append((r["image_id"], r["cl"]))
    digest = {ph: hashlib.sha1(json.dumps(sorted(members), default=str).encode()).hexdigest()[:8]
              for ph, members in faceless.items()}
    conf = _config_part(cfg)
    out: dict[int, str] = {}
    for r in rows:
        try:
            passes = json.loads(r["passes"] or "{}")
        except ValueError:
            passes = {}
        v = vec.get(r["image_id"], (None, b""))
        parts = [passes.get("faces"), passes.get("embedding"), r["faces"], r["min_age"],
                 v[0], v[1].hex(),
                 r["face_ratio"], r["subject_ratio"], r["composition"],
                 r["cl"], r["phase"], digest.get(r["phase"]) if r["faces"] == 0 else None, conf]
        if "vlm_tags" in passes:             # nur mit dem Zusatz: sonst bleibt die Grundlage wie sie war
            parts += [passes["vlm_tags"], r["vlm_tags"], r["vlm_role"], r["vlm_minors"]]
        blob = json.dumps(parts, default=str)
        out[r["image_id"]] = hashlib.sha1(blob.encode()).hexdigest()[:12]
    return out


def _eligible(con: sqlite3.Connection) -> list[sqlite3.Row]:
    return con.execute(
        f"""SELECT i.id, i.filename, i.phase, i.preview_sha1, s.model AS score_model,
                  s.basis AS score_basis, s.image_id AS scored
           FROM ({PICKED}) k
           JOIN image i ON i.id = k.image_id
           LEFT JOIN score s ON s.image_id = i.id
           WHERE i.preview_sha1 IS NOT NULL
           ORDER BY i.captured_at"""
    ).fetchall()


def _with_vector(con: sqlite3.Connection) -> set[int]:
    return {r[0] for r in con.execute("SELECT image_id FROM embedding WHERE model = ?",
                                      (measure.Embedding.model_id,))}


def pending(con: sqlite3.Connection, cfg: dict | None = None) -> list[sqlite3.Row]:
    """Bilder der Vorauswahl, die (neu) bewertet werden muessen: ohne Bewertung, mit einer
    Bewertung eines anderen Modells (auch die alten von Claude: ein Shooting soll nicht auf
    zwei Skalen stehen) oder mit einer, deren Grundlage sich seitdem geaendert hat.
    Bilder ohne Bildvektor warten nicht: es gibt nichts zu halten (``without_vector``).
    Entscheidungen von Hand bleiben aussen vor - wer 200 Bilder durchgeklickt hat,
    verliert das nicht (sie stehen in ``decision``, nicht in ``score``)."""
    have = _with_vector(con)
    model, base = current_model(), bases(con, cfg)
    return [r for r in _eligible(con)
            if r["id"] in have and (r["scored"] is None or r["score_model"] != model
                                    or r["score_basis"] != base.get(r["id"]))]


def without_vector(con: sqlite3.Connection) -> list[sqlite3.Row]:
    """Bilder der Vorauswahl ohne Bildvektor des aktuellen Modells: sie koennen nicht bewertet
    werden, bevor ``embedding`` gemessen hat."""
    have = _with_vector(con)
    return [r for r in _eligible(con) if r["id"] not in have]


def counts(con: sqlite3.Connection, cfg: dict | None = None) -> dict:
    """Zahlen fuer die Karte 'Bewerten': ``scorable`` (mit Vektor), ``pending`` (davon zu
    bewerten) und ``no_embedding`` (ohne Vektor, mit dem Grund)."""
    eligible = _eligible(con)
    have = _with_vector(con)
    return {"scorable": sum(1 for r in eligible if r["id"] in have),
            "pending": len(pending(con, cfg)),
            "no_embedding": sum(1 for r in eligible if r["id"] not in have)}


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
    """Die noch unbewerteten Bilder der Vorauswahl bewerten, mit ``rescore`` alle neu. Neu
    bewerten rechnet erst und ersetzt dann in einer Transaktion: ein Abbruch oder Fehler
    laesst die alten Bewertungen stehen. Siehe ``zeroshot.run``."""
    from . import zeroshot

    wertung.refresh(con, cfg)
    if rescore:
        have = _with_vector(con)
        rows = [r for r in _eligible(con) if r["id"] in have]
    else:
        rows = pending(con, cfg)
    if not rows:
        out = {"pending": 0, "scored": 0, "state": "fertig"}
        if rescore:
            # Nichts ist zu rechnen: die alten Bewertungen bleiben, statt zu verschwinden.
            out["note"] = "keine aktuellen Embeddings, erst messen"
        return out
    result = zeroshot.run(con, cfg, rows, progress, replace=rescore)
    record_run(con, "score", result["model"], len(rows), result["scored"], result.get("note", ""))
    return {"pending": len(rows), "scored": result["scored"], "errors": result.get("errors", []),
            "state": "fertig", "model": result["model"]}
