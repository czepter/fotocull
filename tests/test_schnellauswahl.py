"""Der Schnellweg fuer fertig sortierte Reportagen.

Zwei Dinge muessen halten: jedes Bild kommt ohne Serienbildung bis zur
Bewertung durch, und die Zielzahl je Unterordner wird eingehalten - auch
dann, wenn ein Unterordner rechnerisch mehr Plaetze bekaeme, als er Bilder
hat.
"""

from __future__ import annotations

import json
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
