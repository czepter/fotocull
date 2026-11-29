"""Stufe 3: Zero-Shot ueber die Bildvektoren, ohne Modell (feste Textvektoren)."""

from __future__ import annotations

import numpy as np
import pytest

from fotocull import config, db, measure, prompts, score, zeroshot
from test_genres import add_image, cfg_for, con, one_series  # noqa: F401

SCALE, BIAS = 20.0, -10.0


def _gruppen() -> list[str]:
    return list(prompts.vocabulary())


def basis(label: str) -> np.ndarray:
    v = np.zeros(len(_gruppen()), dtype=np.float32)
    v[_gruppen().index(label)] = 1.0
    return v


def prompt_set() -> dict:
    """Ein Textraum, in dem jede Gruppe eine eigene Achse ist: ein Bild gleicht einem
    Label, wenn es auf dessen Achse liegt."""
    texts, labels = prompts.labelled(prompts.vocabulary())
    vecs = np.stack([basis(label) for label in labels])
    return {"vectors": vecs, "labels": labels, "scale": SCALE, "bias": BIAS}


def bild(*labels: str) -> np.ndarray:
    v = sum(basis(l) for l in labels)
    return v / np.linalg.norm(v)


def lege(con, i, vec, **kw):
    add_image(con, i, vec=vec, **kw)


def test_kalibrierung_ist_sigmoid_je_label_nicht_softmax():
    ps = prompt_set()
    m = bild("tag:kiss", "tag:hug")[None, :]
    _all, lab = zeroshot.logits(m, ps)
    p = zeroshot.sigmoid(lab["tag:kiss"])[0], zeroshot.sigmoid(lab["tag:hug"])[0]
    # Beide Labels passen zugleich: unabhaengige Wahrscheinlichkeiten, Summe ueber 1.
    assert p[0] > 0.9 and p[1] > 0.9 and p[0] + p[1] > 1.5
    assert zeroshot.sigmoid(np.array([0.0]))[0] == 0.5
    # und die Formel ist die von SigLIP: sigmoid(scale * cos + bias)
    cos = float(m[0] @ basis("tag:kiss"))
    assert p[0] == pytest.approx(1 / (1 + np.exp(-(SCALE * cos + BIAS))), rel=1e-5)


def test_emotion_ist_ein_kontrast_im_shooting_gerankt_und_ohne_gesicht_null(con, shoot):
    cfg = cfg_for(shoot, "hochzeit")
    lege(con, 1, bild("emotion+"), faces=1, face_ratio=0.1)
    lege(con, 2, bild("emotion-"), faces=1, face_ratio=0.1)
    lege(con, 3, bild("emotion+"), faces=0, face_ratio=0.0)       # emotional, aber ohne Gesicht
    lege(con, 4, bild("moment-"), faces=1, face_ratio=0.1)
    con.commit()
    out = zeroshot.analyse(con, cfg, prompt_set())
    assert out[1]["emotion"] >= 8 and out[2]["emotion"] < out[1]["emotion"]
    assert out[3]["emotion"] == 0, "kein Gesicht ist 0"
    assert all(0 <= o["emotion"] <= 10 and 0 <= o["moment"] <= 10 for o in out.values())


def test_moment_hebt_hochzeitsszenen_ueber_gestellte_portraits(con, shoot):
    cfg = cfg_for(shoot, "hochzeit")
    lege(con, 1, bild("moment+"), faces=2, face_ratio=0.1)
    lege(con, 2, bild("moment-"), faces=2, face_ratio=0.1)
    con.commit()
    out = zeroshot.analyse(con, cfg, prompt_set())
    assert out[1]["moment"] > out[2]["moment"]


def test_rolle_aus_zeroshot_und_messwerten(con, shoot):
    cfg = cfg_for(shoot, "hochzeit")
    lege(con, 1, bild("role:wide"), faces=0, face_ratio=0.0, subject_ratio=0.05)      # weit, kleines Motiv
    lege(con, 2, bild("role:detail"), faces=0, face_ratio=0.0, subject_ratio=0.7)     # Nahaufnahme
    lege(con, 3, bild("role:wide"), faces=0, face_ratio=0.0, subject_ratio=0.6)       # grosses Motiv: Detail
    lege(con, 4, bild("role:wide"), faces=3, face_ratio=0.1)                          # Gesicht: Anker
    lege(con, 5, bild("role:wide"), faces=2, face_ratio=0.001)                        # winziges Gesicht, weit
    con.commit()
    out = zeroshot.analyse(con, cfg, prompt_set())
    assert [out[i]["role"] for i in (1, 2, 3, 4, 5)] == [
        "establisher", "detail", "detail", "anchor", "establisher"]


def test_klammer_ist_dasselbe_motiv_in_verschiedenen_serien_einer_phase_ohne_gesicht(con, shoot):
    cfg = cfg_for(shoot, "hochzeit")
    blume = bild("role:detail", "tag:detail")
    for i in (1, 2, 3):                                   # drei verschiedene Serien, gleiches Motiv
        lege(con, i, blume, faces=0, face_ratio=0.0, subject_ratio=0.2, phase="01 Trauung")
        one_series(con, [i])
    for i in (4, 5, 6):                                   # dreimal dasselbe in EINER Serie: keine Klammer
        lege(con, i, bild("role:detail", "tag:cake"), faces=0, face_ratio=0.0, subject_ratio=0.2,
             phase="02 Feier")
    one_series(con, [4, 5, 6])
    lege(con, 7, blume, faces=0, face_ratio=0.0, subject_ratio=0.2, phase="02 Feier")   # andere Phase
    one_series(con, [7])
    con.commit()
    out = zeroshot.analyse(con, cfg, prompt_set())
    assert [out[i]["role"] for i in (1, 2, 3)] == ["bracket"] * 3
    assert all(out[i]["role"] != "bracket" for i in (4, 5, 6, 7))


def test_tags_hoechstens_drei_mit_schwelle(con, shoot):
    cfg = cfg_for(shoot, "hochzeit")
    lege(con, 1, bild("tag:kiss", "tag:couple", "tag:ring", "tag:cake"), faces=2)
    lege(con, 2, bild("emotion-"), faces=0)
    con.commit()
    out = zeroshot.analyse(con, cfg, prompt_set())
    assert len(out[1]["tags"]) == 3 and set(out[1]["tags"]) <= {"kiss", "couple", "ring", "cake"}
    assert out[2]["tags"] == []


def test_minderjaehrige_im_zweifel_wahr(con, shoot):
    z = config.load()["zeroshot"]
    assert zeroshot.minors_of(12, 0.0, z) is True                  # Gesicht unter 18
    assert zeroshot.minors_of(17, 0.0, z) is True
    assert zeroshot.minors_of(35, 0.0001, z) is False               # Erwachsene, nichts verdaechtig
    # Eine einzige, niedrige Schwelle, mit und ohne erkannte Gesichter: ein Kind mit zu
    # kleinem Gesicht wird neben einem erwachsenen Gesicht nicht uebertoent.
    assert zeroshot.minors_of(35, z["child_threshold"], z) is True
    t = z["child_threshold"]
    assert zeroshot.minors_of(35, t * 1.1, z) is True and zeroshot.minors_of(35, t * 0.9, z) is False
    assert zeroshot.minors_of(None, t * 2, z) is True              # kein Gesicht
    assert zeroshot.minors_of(None, t * 0.1, z) is False
    cfg = cfg_for(shoot, "hochzeit")
    lege(con, 1, bild("emotion-"), faces=1, face_ratio=0.1, min_age=9)
    lege(con, 2, bild("child+"), faces=0, face_ratio=0.0)          # Kind von hinten
    lege(con, 3, bild("child-"), faces=1, face_ratio=0.1, min_age=40)
    # Kind im Bild (Prompt), aber nur ein erwachsenes Gesicht erkannt UND die Gegenprompts
    # liegen vorn: frueher setzte ein Sperrtor p auf 0, jetzt zaehlt der Kind-Prompt.
    lege(con, 4, bild("child+", "child-"), faces=1, face_ratio=0.1, min_age=40)
    con.commit()
    out = zeroshot.analyse(con, cfg, prompt_set())
    assert out[1]["minors"] and out[2]["minors"] and not out[3]["minors"] and out[4]["minors"]


def test_textvektoren_werden_nach_modell_und_prompt_hash_zwischengespeichert(shoot, monkeypatch):
    cfg = config.load(shoot)
    n = []

    def fake(texts, models_dir=None, offline=False):
        n.append((len(texts), offline))
        return np.stack([np.ones(4, np.float32) * (i + 1) for i in range(len(texts))]), 12.5, -9.5

    monkeypatch.setattr(measure.embedding, "encode_prompts", fake)
    cfg["offline"] = True                       # offline heisst: nur der Download ist gesperrt, kein Fehler
    ps = zeroshot.prompt_set(cfg)
    assert len(n) == 1 and n[0][1] is True and ps["scale"] == 12.5 and ps["bias"] == -9.5
    assert np.allclose(np.linalg.norm(ps["vectors"], axis=1), 1.0, atol=1e-5)
    again = zeroshot.prompt_set(cfg)                # aus dem Cache: kein zweiter Aufruf
    assert len(n) == 1 and again["labels"] == ps["labels"] and again["scale"] == 12.5
    assert zeroshot._cache_file(measure.Embedding.model_id).parent == db.STATE / "prompts"
    # Anderer Wortlaut -> anderer Hash -> neu eingebettet.
    monkeypatch.setattr(prompts, "EMOTION_POS", prompts.EMOTION_POS + ["a person dancing wildly"])
    zeroshot.prompt_set(cfg)
    assert len(n) == 2


def test_score_run_schreibt_die_tabelle_mit_modell_und_ohne_netz(con, shoot, monkeypatch):
    cfg = cfg_for(shoot, "hochzeit")
    cfg["offline"] = True
    lege(con, 1, bild("emotion+", "moment+"), faces=2, face_ratio=0.1, aesthetic=6.0, composition=4.0)
    lege(con, 2, bild("emotion-"), faces=1, face_ratio=0.1, aesthetic=5.0, composition=2.0)
    for i in (1, 2):
        one_series(con, [i])
    con.commit()
    monkeypatch.setattr(zeroshot, "prompt_set", lambda cfg: prompt_set())
    out = score.run(shoot, con, cfg)
    assert out["scored"] == 2 and out["model"] == f"siglip2-zeroshot@{prompts.prompt_hash()}"
    rows = {r["image_id"]: dict(r) for r in con.execute("SELECT * FROM score")}
    assert rows[1]["model"].startswith("siglip2-zeroshot@") and rows[1]["role"] == "anchor"
    assert rows[1]["emotion"] > rows[2]["emotion"] and rows[1]["composition"] == 10
    assert rows[1]["minors"] == 0
    assert con.execute("SELECT backend, cost_usd, input_tokens FROM run WHERE stage='score'").fetchone()[:] == ("lokal", 0, 0)
    assert score.run(shoot, con, cfg)["pending"] == 0               # idempotent
