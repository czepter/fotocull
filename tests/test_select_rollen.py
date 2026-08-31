"""Stufe 4 - Rollen und Sequenz.

Der Score allein waehlt nur Anker aus: der Prompt gibt einem Bild ohne Gesicht
emotion 0 und einem Detail moment 2, zusammen 70 Prozent der Rechnung. Diese
Tests halten fest, dass Establisher und Details trotzdem durchkommen - anteilig
am Material, nicht als feste Zahl.
"""

from __future__ import annotations

from fotocull import config, select


def bild(image_id: int, phase: str, role: str, emotion: int,
         captured: str = "2026-07-12T14:00:00") -> dict:
    return {
        "id": image_id, "phase": phase, "role": role, "captured_at": captured,
        "emotion": emotion, "moment": emotion, "composition": 5,
        "sharpness": 100.0, "face_quality": None, "tags": "[]",
    }


def test_details_kommen_anteilig_durch_establisher_immer():
    """40 Kuesse, 6 Details, 2 Establisher - der Score wuerde alles ausser den
    Kuessen wegschneiden."""
    cfg = config.load()
    rows = (
        [bild(i, "01 Trauung", "anchor", 9) for i in range(1, 41)]
        + [bild(100 + i, "01 Trauung", "detail", 2) for i in range(6)]
        + [bild(200 + i, "01 Trauung", "establisher", 0) for i in range(2)]
    )
    chosen = set(select.full_selection(rows, 20, cfg))

    details = [i for i in chosen if 100 <= i < 200]
    establisher = [i for i in chosen if i >= 200]
    assert details, "Details duerfen nicht komplett rausfallen"
    assert establisher, "ohne Establisher ist der Ortswechsel nicht lesbar"


def test_rollenboden_waechst_mit_dem_material():
    """Deko-lastige Phase bekommt viele Details, karge Phase wenige. Kein
    fester Wert, sondern der Anteil am Bestand."""
    cfg = config.load()
    viel = ([bild(i, "01 Trauung", "anchor", 9) for i in range(1, 21)]
            + [bild(100 + i, "01 Trauung", "detail", 2) for i in range(30)])
    wenig = ([bild(i, "01 Trauung", "anchor", 9) for i in range(1, 21)]
             + [bild(100 + i, "01 Trauung", "detail", 2) for i in range(3)])

    def details(rows: list[dict]) -> int:
        return len([i for i in select.full_selection(rows, 20, cfg) if i >= 100])

    assert details(viel) > details(wenig)


def test_jede_rolle_der_phase_kommt_mindestens_einmal_vor():
    """Der Anteil allein rundet kleine Gruppen auf null: drei Klammern in einer
    Phase von 34 Bildern ergeben rechnerisch 0,8. Genau die Rollen, die selten
    fotografiert werden, wuerden so wieder verschwinden."""
    cfg = config.load()
    rows = ([bild(i, "01 Trauung", "anchor", 9) for i in range(1, 31)]
            + [bild(100 + i, "01 Trauung", "bracket", 4) for i in range(3)])
    chosen = select.full_selection(rows, 18, cfg)
    assert [i for i in chosen if i >= 100], "die Klammer haelt die Szene zusammen"


def test_ein_establisher_reicht_wenn_es_nur_einen_gibt():
    """Verortung in der Stadt: eine Totale, mehr gibt das Material nicht her."""
    cfg = config.load()
    rows = ([bild(i, "01 Trauung", "anchor", 9) for i in range(1, 31)]
            + [bild(200, "01 Trauung", "establisher", 0)])
    assert 200 in select.full_selection(rows, 10, cfg)


def test_sequenz_oeffnet_mit_establisher_und_schliesst_mit_klammer():
    """Innerhalb einer Phase: Establisher zuerst, Klammer zuletzt, dazwischen
    die Uhrzeit. Die Phasen selbst stehen in ihrer eigenen Reihenfolge."""
    rows = [
        bild(1, "01 Trauung", "anchor", 9, "2026-07-12T14:10:00"),
        bild(2, "01 Trauung", "bracket", 4, "2026-07-12T14:05:00"),
        bild(3, "01 Trauung", "establisher", 0, "2026-07-12T14:20:00"),
        bild(4, "01 Trauung", "detail", 2, "2026-07-12T14:15:00"),
        bild(5, "02 Sektempfang", "anchor", 9, "2026-07-12T15:10:00"),
        bild(6, "02 Sektempfang", "establisher", 0, "2026-07-12T15:30:00"),
    ]
    assert select.sequence(rows, [1, 2, 3, 4, 5, 6]) == [3, 1, 4, 2, 6, 5]


def test_ohne_rolle_bleibt_die_alte_rechnung():
    """Ein Shooting, das vor der Rollenachse bewertet wurde, faellt nicht um:
    alles zaehlt als Anker."""
    cfg = config.load()
    rows = [dict(bild(i, "01 Trauung", "anchor", 9), role=None) for i in range(1, 21)]
    chosen = select.full_selection(rows, 5, cfg)
    assert len(chosen) == 5
    assert select.sequence(rows, chosen) == sorted(chosen)


def test_rolle_und_rang_landen_in_der_datenbank():
    """Rundlauf durch echtes SQLite: Stufe 3 schreibt die Rolle, Stufe 4 den
    Rang der Vollauswahl - der Export liest genau diese Reihenfolge."""
    import sqlite3

    from fotocull import backends, db, score

    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript(db.SCHEMA)
    for image_id in (1, 2, 3):
        con.execute("INSERT INTO image (id, rel_path, filename) VALUES (?, ?, ?)",
                    (image_id, f"{image_id}.ARW", f"{image_id}.ARW"))

    reply = backends.Reply(custom_id="img-1", data=backends.normalise(
        {"emotion": 0, "moment": 2, "composition": 8,
         "role": "establisher", "tags": ["venue"]}))
    assert score.store(con, reply, "test")
    assert con.execute("SELECT role FROM score WHERE image_id = 1").fetchone()[0] \
        == "establisher"

    select.write_decisions(con, full_ids=[3, 1, 2], highlights=[], all_ids=[1, 2, 3])
    rows = con.execute(
        "SELECT image_id FROM decision WHERE tier = 'full' ORDER BY rank").fetchall()
    assert [r[0] for r in rows] == [3, 1, 2], "der Rang haelt die Sequenz fest"
    con.close()
