"""Der Schnellweg fuer fertig sortierte Reportagen.

Zwei Dinge muessen halten: jedes Bild kommt ohne Serienbildung bis zur
Bewertung durch, und die Zielzahl je Unterordner wird eingehalten - auch
dann, wenn ein Unterordner rechnerisch mehr Plaetze bekaeme, als er Bilder
hat.
"""

from __future__ import annotations

import json

import pytest
from pathlib import Path

from fotocull import cluster, config, db, index, select


def bild(image_id: int, phase: str, emotion: int) -> dict:
    return {
        "id": image_id, "phase": phase, "role": "anchor",
        "captured_at": "2026-07-12T14:00:00",
        "emotion": emotion, "moment": emotion, "composition": 5,
        "sharpness": 100.0, "face_quality": None, "tags": "[]",
    }


def test_zielzahl_je_unterordner_wird_eingehalten():
    cfg = config.load()
    rows = ([bild(i, "01 Trauung", 9) for i in range(1, 41)]
            + [bild(100 + i, "02 Feier", 4) for i in range(30)]
            + [bild(200 + i, "03 Portraits", 2) for i in range(10)])

    chosen = set(select.per_phase_selection(
        rows, {"01 Trauung": 12, "02 Feier": 8, "03 Portraits": 4}, cfg))

    assert len([i for i in chosen if i < 100]) == 12
    assert len([i for i in chosen if 100 <= i < 200]) == 8
    assert len([i for i in chosen if i >= 200]) == 4


def test_ein_unterordner_kann_nur_geben_was_er_hat():
    """Ohne diese Grenze zoege eine zu grosse Quote Bilder aus dem Nichts -
    oder schlimmer, aus dem Nachbarordner."""
    cfg = config.load()
    rows = ([bild(i, "01 Trauung", 9) for i in range(1, 6)]
            + [bild(100 + i, "02 Feier", 4) for i in range(20)])

    chosen = select.per_phase_selection(rows, {"01 Trauung": 30, "02 Feier": 5}, cfg)

    assert len([i for i in chosen if i < 100]) == 5
    assert len([i for i in chosen if i >= 100]) == 5


def test_ohne_serien_kommt_jedes_bild_zur_bewertung(shoot: Path, monkeypatch, tmp_path):
    monkeypatch.setattr(db, "cache_dir", lambda s: tmp_path / "cache")
    monkeypatch.setattr(index, "cache_dir", lambda s: tmp_path / "cache")
    cfg = config.load(shoot)
    con = db.connect(shoot)
    index.run(shoot, con, cfg)

    assert cluster.singles(con) == 6
    # Stufe 3 fragt ueber PICKED nach Clustern. Mit einem Cluster je Bild
    # stehen alle sechs zur Bewertung an, nicht nur vier Repraesentanten.
    from fotocull.score import PICKED
    assert con.execute(f"SELECT COUNT(*) FROM ({PICKED})").fetchone()[0] == 6

    for n, row in enumerate(con.execute("SELECT id FROM image ORDER BY id")):
        con.execute(
            """INSERT INTO score (image_id, model, emotion, moment, composition, tags, scored_at)
               VALUES (?, 'test', ?, ?, 7, ?, '2026-09-01')""",
            (row[0], 9 - n, 8 - n, json.dumps([])))
    con.commit()

    ergebnis = select.run(shoot, con, cfg, highlights=0, full=0,
                          targets={"01 Trauung": 2, "02 Sektempfang": 1})
    assert ergebnis["full"] == 3
    gewaehlt = dict(con.execute(
        """SELECT i.phase, COUNT(*) FROM image i JOIN decision d ON d.image_id = i.id
           WHERE d.tier = 'full' GROUP BY i.phase""").fetchall())
    assert gewaehlt == {"01 Trauung": 2, "02 Sektempfang": 1}
    con.close()


def _bewerte(con, minors: set[int] = frozenset(), kind_tag: set[int] = frozenset()) -> list[int]:
    """Jedes Bild bewerten, absteigend: das erste Bild ist das beste. Damit ist
    ein Ausschluss sichtbar - was gefiltert wird, waere sonst vorn dabei."""
    ids = [r[0] for r in con.execute("SELECT id FROM image ORDER BY id")]
    for n, image_id in enumerate(ids):
        con.execute(
            """INSERT INTO score (image_id, model, emotion, moment, composition,
                                  tags, minors, scored_at)
               VALUES (?, 'test', ?, ?, 7, ?, ?, '2026-09-01')""",
            (image_id, 9 - n, 8 - n,
             json.dumps(["child"] if image_id in kind_tag else []),
             1 if image_id in minors else 0))
    con.commit()
    return ids


def _shoot_mit_bewertung(shoot: Path, monkeypatch, tmp_path):
    monkeypatch.setattr(db, "cache_dir", lambda s: tmp_path / "cache")
    monkeypatch.setattr(index, "cache_dir", lambda s: tmp_path / "cache")
    cfg = config.load(shoot)
    con = db.connect(shoot)
    index.run(shoot, con, cfg)
    cluster.singles(con)
    return cfg, con


def _gewaehlt(con) -> set[int]:
    return {r[0] for r in con.execute(
        "SELECT image_id FROM decision WHERE tier != 'out'")}


def test_kinder_bleiben_aus_der_auswahl(shoot: Path, monkeypatch, tmp_path):
    cfg, con = _shoot_mit_bewertung(shoot, monkeypatch, tmp_path)
    ids = _bewerte(con, minors={1, 2})

    # Ohne Filter sind die beiden bestbewerteten Bilder selbstverstaendlich dabei.
    select.run(shoot, con, cfg, highlights=0, full=4)
    assert {1, 2} <= _gewaehlt(con)

    ergebnis = select.run(shoot, con, cfg, highlights=0, full=4, exclude_minors=True)
    assert ergebnis["excluded"] == 2
    assert not _gewaehlt(con) & {1, 2}
    # Die Zielzahl wird trotzdem voll: sie kommt aus dem Rest.
    assert ergebnis["full"] == 4
    # Ausgeschlossen heisst nicht verschwunden - in der Durchsicht bleiben sie.
    assert con.execute("SELECT COUNT(*) FROM decision").fetchone()[0] == len(ids)
    con.close()


def test_ohne_jede_messung_verweigert_der_filter_den_lauf(shoot: Path, monkeypatch, tmp_path):
    """Nichts bewertet, nichts gemessen: alles waere 'unbekannt'. Der Lauf schlosse stumm alles
    aus oder (bei einem anderen Fehler) nichts - er sagt es stattdessen."""
    cfg, con = _shoot_mit_bewertung(shoot, monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="Kinder ausschließen braucht die Modelle"):
        select.run(shoot, con, cfg, highlights=0, full=4, exclude_minors=True)
    con.close()


def test_gesichtsmessung_allein_ist_keine_antwort_der_filter_bleibt_zu(shoot: Path, monkeypatch, tmp_path):
    cfg, con = _shoot_mit_bewertung(shoot, monkeypatch, tmp_path)
    ids = [r[0] for r in con.execute("SELECT id FROM image ORDER BY id")]
    for i in ids:                       # nur Gesichtsmessung (Alter 40), keine Bewertung
        con.execute("INSERT INTO measure (image_id, faces, min_age, passes) VALUES (?, 3, ?, '{}')",
                    (i, 9 if i == ids[0] else 40))
    con.commit()
    # Das Altersmodell uebersieht Kinder: ohne Zero-Shot-Antwort weiss man nichts. Die
    # Verweigerung benutzt denselben Begriff wie der Filter.
    with pytest.raises(ValueError, match="bewertet"):
        select.run(shoot, con, cfg, highlights=0, full=4, exclude_minors=True)
    assert not select.minors_known({"minors": None, "faces": 3, "min_age": 22})
    # Ist ein Bild bewertet (minors gesetzt), bleibt es; die unbewerteten fallen aus.
    con.execute("INSERT INTO score (image_id, emotion, moment, composition, role, tags, minors, model) "
                "VALUES (?, 5, 5, 5, 'anchor', '[]', 0, 'x')", (ids[1],))
    con.commit()
    select.run(shoot, con, cfg, highlights=0, full=4, exclude_minors=True)
    assert _gewaehlt(con) == {ids[1]}
    con.close()


def test_unbekannt_zaehlt_als_kind_und_ein_alter_unter_18_schlaegt_eine_verneinende_bewertung(
        shoot: Path, monkeypatch, tmp_path):
    cfg, con = _shoot_mit_bewertung(shoot, monkeypatch, tmp_path)
    ids = [r[0] for r in con.execute("SELECT id FROM image ORDER BY id")]
    # ids[0]: Bewertung sagt 'kein Kind', das Alter widerspricht -> Kind (ODER).
    # ids[1]: Bewertung 'kein Kind', Erwachsener -> bleibt.
    # ids[2]: weder Bewertung noch Messung -> unbekannt -> ausgeschlossen.
    for i, minors in ((ids[0], 0), (ids[1], 0)):
        con.execute("INSERT INTO score (image_id, model, emotion, moment, composition, tags, minors, scored_at) "
                    "VALUES (?, 't', 5, 5, 5, '[]', ?, 'x')", (i, minors))
    con.execute("INSERT INTO measure (image_id, faces, min_age, passes) VALUES (?, 1, 12, '{}')", (ids[0],))
    con.execute("INSERT INTO measure (image_id, faces, min_age, passes) VALUES (?, 1, 41, '{}')", (ids[1],))
    con.commit()
    select.run(shoot, con, cfg, highlights=0, full=6, exclude_minors=True)
    gewaehlt = _gewaehlt(con)
    assert ids[1] in gewaehlt and ids[0] not in gewaehlt and ids[2] not in gewaehlt
    assert select.shows_minors({"minors": 0, "min_age": 17}) and not select.shows_minors({"minors": 0, "min_age": 18})
    assert select.shows_minors({}) and select.shows_minors({"faces": 0})
    # Das Alter allein genuegt nicht: ohne Zero-Shot-Antwort bleibt das Bild ausgeschlossen.
    assert select.shows_minors({"minors": None, "faces": 3, "min_age": 22})
    assert not select.shows_minors({"minors": 0, "faces": 3, "min_age": 22})
    con.close()


def test_ohne_filter_aendert_sich_nichts(shoot: Path, monkeypatch, tmp_path):
    cfg, con = _shoot_mit_bewertung(shoot, monkeypatch, tmp_path)
    _bewerte(con, minors={1, 2}, kind_tag={3})

    ergebnis = select.run(shoot, con, cfg, highlights=0, full=4)
    assert ergebnis["excluded"] == 0
    assert {1, 2} <= _gewaehlt(con)
    con.close()
