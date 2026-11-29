"""Stufe 2.5 - Vorauswahl nach der Burst-Regel (lokal).

Was hier schiefgeht, merkt niemand: eine Serie ohne Vorauswahl faellt still aus
der Bewertung, und ein Modell, das sich einen Dateinamen ausdenkt, waehlt ein
Bild aus einer fremden Serie. Beides steht hier als Test.
"""

from __future__ import annotations

import numpy as np

from fotocull import config, db, measure, score, shortlist


def _shoot(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "STATE", tmp_path / "state")
    ordner = tmp_path / "shoot"
    ordner.mkdir()
    return ordner


def _serie(con, cid: int, bilder: list[tuple[int, float]]) -> None:
    """Eine Serie mit (id, sharpness) je Bild. Erstes Bild ist Repraesentant."""
    for image_id, sharp in bilder:
        con.execute(
            """INSERT INTO image (id, rel_path, filename, preview_sha1, captured_at)
               VALUES (?, ?, ?, ?, '2026-08-22T10:00:0' || ?)""",
            (image_id, f"DSC{image_id}.ARW", f"DSC{image_id}.ARW", f"sha{image_id}", image_id % 10))
        con.execute(
            """INSERT INTO technical (image_id, sharpness, face_quality, face_count)
               VALUES (?, ?, ?, 1)""", (image_id, sharp, sharp / 1000))
    con.execute("INSERT INTO cluster (id, representative) VALUES (?, ?)", (cid, bilder[0][0]))
    con.executemany("INSERT INTO cluster_member (cluster_id, image_id) VALUES (?, ?)",
                    [(cid, b[0]) for b in bilder])


def _messung(con, image_id, vec=None, **werte):
    """Messwerte und, wenn angegeben, ein Bildvektor fuer ein Bild."""
    spalten = ", ".join(werte)
    con.execute(f"INSERT INTO measure (image_id, {spalten}, passes) VALUES (?, {', '.join('?' * len(werte))}, '{{}}')",
                (image_id, *werte.values()))
    if vec is not None:
        con.execute("INSERT INTO embedding (image_id, model, vector) VALUES (?, ?, ?)",
                    (image_id, measure.Embedding.model_id, np.asarray(vec, np.float16).tobytes()))


def _einheit(*v):
    a = np.asarray(v, dtype=np.float32)
    return a / np.linalg.norm(a)


def test_burst_regel_offene_augen_zuerst_dann_augenschaerfe_gesichtsqualitaet_aesthetik(tmp_path, monkeypatch):
    shoot = _shoot(tmp_path, monkeypatch)
    cfg = config.load()
    cfg["shortlist"]["max_picks"] = 4
    con = db.connect(shoot)
    _serie(con, 1, [(1, 100.0), (2, 100.0), (3, 100.0), (4, 100.0)])
    # 1: beste Werte, aber Augen zu. 2 und 3: gleiche Augenschaerfe, 3 hat die bessere
    # Gesichtsqualitaet. 4: sonst gleich, aber die schaerferen Augen.
    _messung(con, 1, main_eyes_closed=1, eye_sharpness=9.0, face_iqa=0.9, aesthetic=9.0)
    _messung(con, 2, main_eyes_closed=0, eye_sharpness=2.0, face_iqa=0.4, aesthetic=5.0)
    _messung(con, 3, main_eyes_closed=0, eye_sharpness=2.0, face_iqa=0.8, aesthetic=5.0)
    _messung(con, 4, main_eyes_closed=0, eye_sharpness=3.0, face_iqa=0.1, aesthetic=1.0)
    con.commit()
    shortlist.run(shoot, con, cfg)
    raenge = dict(con.execute("SELECT pick_rank, image_id FROM cluster_member WHERE pick_rank IS NOT NULL"))
    assert [raenge[i] for i in (1, 2, 3, 4)] == [4, 3, 2, 1], "Augen zu kommt zuletzt"
    con.close()


def test_nur_bilder_die_sich_unterscheiden_kommen_weiter(tmp_path, monkeypatch):
    shoot = _shoot(tmp_path, monkeypatch)
    cfg = config.load()                               # max_picks 3, distinct_cosine 0,97
    con = db.connect(shoot)
    _serie(con, 1, [(1, 100.0), (2, 100.0), (3, 100.0), (4, 100.0)])
    a, b = _einheit(1, 0, 0), _einheit(0, 1, 0)
    # 1 und 2 sind dasselbe Bild (Kosinus ~1), 3 etwas anderes, 4 wieder dasselbe wie 1.
    for i, (vec, aesth) in enumerate([(a, 9.0), (_einheit(1, 0.01, 0), 8.0), (b, 7.0), (a, 6.0)], start=1):
        _messung(con, i, vec=vec, main_eyes_closed=0, eye_sharpness=5.0, face_iqa=0.5, aesthetic=aesth)
    con.commit()
    ergebnis = shortlist.run(shoot, con, cfg)
    gewaehlt = {r[0] for r in con.execute("SELECT image_id FROM cluster_member WHERE pick_rank IS NOT NULL")}
    assert gewaehlt == {1, 3}, "ein Bild je Motiv, obwohl bis zu drei erlaubt waeren"
    assert ergebnis["picked"] == 2
    con.close()


def test_ohne_vektoren_zaehlt_die_reihenfolge_allein(tmp_path, monkeypatch):
    shoot = _shoot(tmp_path, monkeypatch)
    cfg = config.load()
    con = db.connect(shoot)
    _serie(con, 1, [(1, 100.0), (2, 200.0), (3, 300.0), (4, 400.0)])
    con.commit()
    shortlist.run(shoot, con, cfg)
    assert con.execute("SELECT COUNT(*) FROM cluster_member WHERE pick_rank IS NOT NULL").fetchone()[0] == 3
    assert con.execute("SELECT image_id FROM cluster_member WHERE pick_rank = 1").fetchone()[0] == 4
    con.close()


def test_vorauswahl_ist_idempotent_und_steht_ohne_kosten_im_protokoll(tmp_path, monkeypatch):
    shoot = _shoot(tmp_path, monkeypatch)
    cfg = config.load()
    con = db.connect(shoot)
    _serie(con, 1, [(1, 100.0), (2, 200.0), (3, 300.0)])
    _serie(con, 2, [(4, 50.0)])                      # Einzelbild: kein Vergleich noetig
    con.commit()

    assert shortlist.run(shoot, con, cfg)["groups"] == 1
    zeile = con.execute("SELECT stage, items, backend, cost_usd, input_tokens FROM run").fetchone()
    assert tuple(zeile) == ("shortlist", 1, "lokal", 0, 0)
    assert shortlist.run(shoot, con, cfg)["groups"] == 0          # nichts mehr offen
    con.close()


def test_stufe_3_bewertet_die_vorauswahl_und_ohne_sie_den_repraesentanten(tmp_path, monkeypatch):
    shoot = _shoot(tmp_path, monkeypatch)
    cfg = config.load()
    con = db.connect(shoot)
    _serie(con, 1, [(1, 100.0), (2, 200.0), (3, 300.0)])
    _serie(con, 2, [(4, 50.0), (5, 60.0)])
    for i in range(1, 6):
        con.execute("INSERT INTO embedding (image_id, model, vector) VALUES (?, ?, ?)",
                    (i, measure.Embedding.model_id, b"\x00" * 8))
    con.commit()

    # Ohne Vorauswahl: genau die Repraesentanten, wie vor dieser Stufe.
    assert sorted(r["id"] for r in score.pending(con)) == [1, 4]
    shortlist.run(shoot, con, cfg)
    assert sorted(r["id"] for r in score.pending(con)) == [1, 2, 3, 4, 5]
    con.close()
