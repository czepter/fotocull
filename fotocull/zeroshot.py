"""Stufe 3 - Bewertung durch Zero-Shot ueber die SigLIP-2-Vektoren.

Kein weiterer Bilddurchlauf: die Bildvektoren liegen seit Stufe 1b in der Datenbank. Hier
werden Texte (``prompts.py``) einmal mit dem Textturm eingebettet, auf der Platte
zwischengespeichert (Modell und Hash der Prompts als Schluessel) und gegen die Bildvektoren
gehalten. Das Muster ist Facets (``models/prompt_scorer.py``, ``tagger.py``,
``moment_classifier.py``): max-Pooling je Label.

Kalibriert wird, wie SigLIP selbst es lernt: Sigmoid statt Softmax,
``p = sigmoid(exp(logit_scale) * cosinus + logit_bias)``. Die zwei Zahlen stammen aus dem
Modell und liegen mit den Textvektoren im Cache. Emotion und Moment sind Kontraste in
Logits (bester positiver gegen bester negativer Prompt) und werden im Shooting auf 0..10
gerankt: die Skala des Modells ist beliebig, die Reihenfolge nicht.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Callable

import numpy as np

from . import db, measure, prompts, wertung
from .measure import weights
from .score import bases, store

MIN_ADULT = 18


def _cache_file(model: str) -> Path:
    return db.STATE / "prompts" / f"{model}-{prompts.prompt_hash()}.npz"


def prompt_set(cfg: dict) -> dict:
    """Die Textvektoren aller Prompts mit der Kalibrierung. Aus dem Cache, sonst einmal
    mit dem Textmodell gerechnet (das muss dann installiert sein) und abgelegt."""
    model = measure.Embedding.model_id
    path = _cache_file(model)
    if path.is_file():
        with np.load(path, allow_pickle=False) as z:
            return {"vectors": z["vectors"], "labels": [str(x) for x in z["labels"]],
                    "scale": float(z["scale"]), "bias": float(z["bias"])}
    texts, labels = prompts.labelled(prompts.vocabulary())
    vecs, scale, bias = measure.embedding.encode_prompts(
        texts, weights.models_dir(cfg), offline=bool(cfg.get("offline")))
    vecs = vecs / np.maximum(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-9)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp.npz")
    np.savez(tmp, vectors=vecs.astype(np.float32), labels=np.array(labels), scale=scale, bias=bias)
    tmp.replace(path)
    return {"vectors": vecs.astype(np.float32), "labels": labels, "scale": scale, "bias": bias}


def logits(matrix: np.ndarray, ps: dict) -> tuple[np.ndarray, dict[str, np.ndarray]]:
    """Logits je Bild und Prompt, und je Label der beste Prompt (max-Pooling).
    Gibt (alle, {Label: (n,)}) zurueck."""
    all_ = ps["scale"] * (matrix @ ps["vectors"].T) + ps["bias"]
    pooled: dict[str, np.ndarray] = {}
    labels = np.array(ps["labels"])
    for label in dict.fromkeys(ps["labels"]):
        pooled[label] = all_[:, labels == label].max(axis=1)
    return all_, pooled


def sigmoid(x: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-x))


def _ranks(values: np.ndarray) -> np.ndarray:
    """Perzentilrang 0..1 (``wertung.percentile_ranks``) als Array."""
    r = wertung.percentile_ranks({i: float(v) for i, v in enumerate(values)})
    return np.array([r[i] for i in range(len(values))])


def role_of(has_face: bool | None, face_ratio: float, subject_ratio: float | None,
            wide_minus_detail: float, cfg: dict) -> str:
    """Rolle aus Zero-Shot und Messwerten (Stufe 3, Abschnitt 'Rolle'). ``wide_minus_detail``
    ist der Abstand der Logits der Prompts 'weit' und 'Detail' - ein Kontrast statt einer
    absoluten Schwelle, denn die Wahrscheinlichkeit eines Prompts haengt stark vom Bild ab,
    der Abstand zweier Prompts am selben Bild kaum:

    - ohne Gesicht und mit grossem Motiv (``subject_ratio`` >= 0,35): ``detail``, was immer
      der Prompt sagt;
    - ohne Gesicht, kleines Motiv: ``establisher``, wenn 'weit' um ``role_margin`` Logits
      vorn liegt, ``detail``, wenn 'Detail' so weit vorn liegt, sonst ``anchor``;
    - mit Gesicht ``anchor``, ausser das Gesicht ist winzig (< 0,5 % des Bildes) und 'weit'
      liegt vorn: ``establisher``.
    ``bracket`` kommt erst danach (``brackets``)."""
    margin = float(cfg["zeroshot"].get("role_margin", 1.0))
    if has_face:
        return "establisher" if face_ratio < 0.005 and wide_minus_detail >= margin else "anchor"
    if subject_ratio is not None and subject_ratio >= 0.35:
        return "detail"
    if wide_minus_detail >= margin:
        return "establisher"
    if wide_minus_detail <= -margin:
        return "detail"
    return "anchor"


def brackets(ids: list[int], matrix: np.ndarray, phase: dict[int, str | None],
             faceless: dict[int, bool], cluster: dict[int, int | None], cfg: dict) -> set[int]:
    """Klammer: dasselbe Motiv kehrt in einer Phase ohne Gesicht wieder, in mindestens
    ``bracket_min`` (3) Bildern aus verschiedenen Serien (eigenes Bild mitgezaehlt). Das
    hat nichts mit Serien zu tun, die ein Moment kurz hintereinander bilden: gezaehlt werden
    verschiedene Serien."""
    z = cfg["zeroshot"]
    need, cos = int(z["bracket_min"]), float(z["bracket_cosine"])
    out: set[int] = set()
    by_phase: dict[str | None, list[int]] = {}
    for k, i in enumerate(ids):
        if faceless.get(i):
            by_phase.setdefault(phase.get(i), []).append(k)
    for members in by_phase.values():
        if len(members) < need:
            continue
        sub = matrix[members]
        sim = sub @ sub.T
        for a, ka in enumerate(members):
            near = {cluster.get(ids[members[b]], -ids[members[b]])
                    for b in range(len(members)) if sim[a, b] >= cos}
            near.add(cluster.get(ids[ka], -ids[ka]))
            if len(near) >= need:
                out.add(ids[ka])
    return out


def minors_of(min_age: int | None, p_child: float, z: dict) -> bool:
    """Minderjaehrige, im Zweifel wahr (ein falsches 'ja' kostet ein Bild, ein falsches
    'nein' zeigt ein Kind in einer Auswahl, die keins zeigen soll). Zwei Signale, ODER:

    - das juengste erkannte Gesicht ist unter ``min_age`` (18), nach dem Modell ``genderage``;
    - der Prompt 'Kind' erreicht ``child_threshold`` (0,0002, bewusst niedrig). Er gilt immer,
      auch wenn Gesichter erkannt wurden und alle erwachsen wirken: ein Kind, dessen Gesicht
      zu klein fuer den Detektor ist, darf ein erwachsenes Gesicht daneben nicht
      uebertoenen. Es gibt keine zweite, hoehere Schwelle und kein Sperrtor."""
    if min_age is not None and min_age < z["min_age"]:
        return True
    return p_child >= z["child_threshold"]


def vlm_of(row: dict | None) -> dict | None:
    """Die Antwort des optionalen Durchgangs ``vlm_tags`` zu einem Bild, oder ``None``, wenn er
    dieses Bild nicht gemessen hat. Felder, die das Modell nicht gueltig beantwortet hat, sind
    ``None``."""
    if not row or "vlm_tags" not in (row.get("passes") or {}):
        return None
    raw = row.get("vlm_tags")
    try:
        tags = None if raw is None else [t for t in json.loads(raw) if t in prompts.TAGS]
    except ValueError:
        tags = None
    minors = row.get("vlm_minors")
    return {"tags": tags, "role": row.get("vlm_role"),
            "minors": None if minors is None else bool(minors)}


def analyse(con: sqlite3.Connection, cfg: dict, ps: dict) -> dict[int, dict]:
    """Alle Bilder mit Vektor: emotion, moment, role, tags, minors (``score``-Felder).
    Rangen ueber das ganze Shooting, nicht nur die Bilder dieses Laufs."""
    ids, matrix = measure.embeddings(con)
    if not ids:
        return {}
    z = cfg["zeroshot"]
    _all, lab = logits(matrix, ps)
    m = measure.measures(con)

    def get(i: int, key: str):
        return (m.get(i) or {}).get(key)

    emo_raw = lab["emotion+"] - lab["emotion-"]
    mom_raw = lab["moment+"] - lab["moment-"]
    emo = 10 * _ranks(emo_raw)
    mom = 10 * _ranks(mom_raw)
    wide_minus_detail = lab["role:wide"] - lab["role:detail"]
    # Kind: die absolute SigLIP-Wahrscheinlichkeit des besten Kind-Prompts. Die Prompts
    # "nur Erwachsene / keine Menschen" (child-) gehen nicht mehr ein: gewannen sie, setzte
    # das alte Sperrtor die Wahrscheinlichkeit auf 0 und ueberstimmte ein Kind im Bild.
    p_child = sigmoid(lab["child+"])
    tag_names = [t[4:] for t in lab if t.startswith("tag:")]
    p_tag = {t: sigmoid(lab[f"tag:{t}"]) for t in tag_names}

    info = {r["id"]: r for r in con.execute(
        "SELECT i.id, i.phase, (SELECT cluster_id FROM cluster_member WHERE image_id = i.id) AS cl "
        "FROM image i")}
    phase = {i: (info[i]["phase"] if i in info else None) for i in ids}
    cluster = {i: info[i]["cl"] for i in ids if i in info and info[i]["cl"] is not None}
    faceless = {i: get(i, "faces") == 0 for i in ids}
    br = brackets(ids, matrix, phase, faceless, cluster, cfg)

    out: dict[int, dict] = {}
    for k, i in enumerate(ids):
        faces = get(i, "faces")
        has_face = None if faces is None else faces > 0
        e = float(emo[k])
        if faces == 0:
            e = 0.0                          # "kein Gesicht ist 0" (wie der alte Prompt)
        role = role_of(has_face, get(i, "face_ratio") or 0.0, get(i, "subject_ratio"),
                       float(wide_minus_detail[k]), cfg)
        if i in br and role != "establisher":
            role = "bracket"
        thr = {t: prompts.TAG_THRESHOLD.get(t, z["tag_threshold"]) for t in tag_names}
        hits = sorted(((float(p_tag[t][k]), t) for t in tag_names if p_tag[t][k] >= thr[t]),
                      reverse=True)
        tags = [t for _p, t in hits[:3]]
        minors = minors_of(get(i, "min_age"), float(p_child[k]), z)
        v = vlm_of(m.get(i))
        if v:
            # Der optionale Durchgang vlm_tags: seine Tags und seine Rolle gehen vor, was er
            # nicht beantwortet hat, bleibt beim Zero-Shot. Minderjaehrige: ODER, im Zweifel wahr.
            if v["tags"] is not None:
                tags = v["tags"]
            # Die Klammer bleibt Entscheidung der Regel; ein 'bracket' aus dem Modell gilt nie.
            if v["role"] in ("establisher", "anchor", "detail") and role != "bracket":
                role = v["role"]
            minors = minors or v["minors"] is True
        out[i] = {
            "emotion": int(round(e)), "moment": int(round(float(mom[k]))), "role": role,
            "tags": tags, "minors": minors,
        }
    return out


def run(con: sqlite3.Connection, cfg: dict, rows: list[sqlite3.Row],
        progress: Callable[[int, int, str], None] | None = None, replace: bool = False) -> dict:
    """Die ``rows`` (noch unbewertete Bilder) bewerten. ``composition`` ist der Bildaufbau
    aus SAMP-Net, als Rang im Shooting auf 0..10."""
    model = f"siglip2-zeroshot@{prompts.prompt_hash()}"
    # Ohne Bildvektoren gibt es nichts zu halten: das Textmodell wird gar nicht erst geladen.
    result = analyse(con, cfg, prompt_set(cfg)) if measure.embeddings(con)[0] else {}
    comp = wertung.parts_of(wertung.load_rows(con), cfg)
    basis = bases(con, cfg)
    # Alles in einer Transaktion: erst nach dem letzten Bild festgeschrieben. Bricht ein Aufruf
    # des Fortschritts (Abbruch) oder ein Fehler ab, bleiben die alten Bewertungen.
    try:
        scored, errors = _store_all(con, rows, result, comp, basis, model, progress, replace)
    except BaseException:
        con.rollback()
        raise
    con.commit()
    return {"scored": scored, "errors": errors, "model": model,
            "note": f"{len(rows) - scored} ohne Vektor" if errors else ""}


def _store_all(con, rows, result, comp, basis, model, progress, replace):
    scored, errors = 0, []
    for done, r in enumerate(rows, start=1):
        data = result.get(r["id"])
        if data is None:
            errors.append(f"img-{r['id']}: kein Vektor (erst messen)")
        else:
            c = (comp.get(r["id"]) or {}).get("composition")
            data = {**data, "composition": None if c is None else int(round(10 * c))}
            store(con, r["id"], data, model, basis.get(r["id"]))
            scored += 1
        if progress:
            progress(done, len(rows), r["filename"])
    if replace and scored:            # Neu bewerten (nie alles loeschen, wenn nichts gerechnet wurde): was nicht neu gerechnet wurde, fliegt raus
        keep = [r["id"] for r in rows if r["id"] in result]
        con.execute(f"DELETE FROM score WHERE image_id NOT IN ({','.join('?' * len(keep))})", keep)
    return scored, errors
