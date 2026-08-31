"""Stufe 2.5 - Vorauswahl.

Was hier schiefgeht, merkt niemand: eine Serie ohne Vorauswahl faellt still aus
der Bewertung, und ein Modell, das sich einen Dateinamen ausdenkt, waehlt ein
Bild aus einer fremden Serie. Beides steht hier als Test.
"""

from __future__ import annotations

import pytest

from fotocull import backends, config, db, score, shortlist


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


class FakeBackend:
    """Nimmt immer die zwei letzten Bilder der Serie - und meldet, was es sah."""

    name, model = "fake", "fake-1"

    def __init__(self) -> None:
        self.gesehen: list[list[str]] = []

    def pick(self, items, n):
        self.gesehen.append([i.custom_id for i in items])
        ids = [i.custom_id for i in items][-2:]
        return ids, backends.RunStats(backend=self.name, model=self.model, input_tokens=10)


def test_vorauswahl_setzt_raenge_und_bleibt_beim_zweiten_lauf_stehen(tmp_path, monkeypatch):
    shoot = _shoot(tmp_path, monkeypatch)
    cfg = config.load()
    con = db.connect(shoot)
    _serie(con, 1, [(1, 100.0), (2, 200.0), (3, 300.0)])
    _serie(con, 2, [(4, 50.0)])                      # Einzelbild: kein Vergleich noetig
    con.commit()

    fake = FakeBackend()
    monkeypatch.setattr(backends, "make", lambda *a, **k: fake)
    ergebnis = shortlist.run(shoot, con, cfg)

    assert ergebnis["groups"] == 1, "die Serie mit einem Bild geht nicht ans Modell"
    assert ergebnis["picked"] == 2
    assert fake.gesehen == [["img-1", "img-2", "img-3"]]
    raenge = dict(con.execute(
        "SELECT image_id, pick_rank FROM cluster_member WHERE cluster_id = 1").fetchall())
    assert raenge == {1: None, 2: 1, 3: 2}

    # Der Lauf steht in der Kostenliste, mit seiner Stufe.
    assert con.execute("SELECT stage, items FROM run").fetchone()[:] == ("shortlist", 1)

    # Zweiter Lauf: nichts mehr offen, kein Aufruf.
    assert shortlist.run(shoot, con, cfg)["groups"] == 0
    assert len(fake.gesehen) == 1
    con.close()


def test_stufe_3_bewertet_die_vorauswahl_und_ohne_sie_den_repraesentanten(tmp_path, monkeypatch):
    shoot = _shoot(tmp_path, monkeypatch)
    cfg = config.load()
    con = db.connect(shoot)
    _serie(con, 1, [(1, 100.0), (2, 200.0), (3, 300.0)])
    _serie(con, 2, [(4, 50.0), (5, 60.0)])
    con.commit()

    # Ohne Vorauswahl: genau die Repraesentanten, wie vor dieser Stufe.
    assert sorted(r["id"] for r in score.pending(con)) == [1, 4]

    monkeypatch.setattr(backends, "make", lambda *a, **k: FakeBackend())
    shortlist.run(shoot, con, cfg)
    # Serie 1 und 2 haben jetzt je zwei Bilder in der Vorauswahl.
    assert sorted(r["id"] for r in score.pending(con)) == [2, 3, 4, 5]
    con.close()


def test_grosse_serie_wird_technisch_beschnitten(tmp_path, monkeypatch):
    """40 Bilder aus einer Sekunde kosten sonst 40 Bilder im Aufruf."""
    shoot = _shoot(tmp_path, monkeypatch)
    cfg = config.load()
    cfg["shortlist"]["max_candidates"] = 4
    con = db.connect(shoot)
    _serie(con, 1, [(i, float(i * 10)) for i in range(1, 13)])
    con.commit()

    fake = FakeBackend()
    monkeypatch.setattr(backends, "make", lambda *a, **k: fake)
    shortlist.run(shoot, con, cfg)

    gesehen = fake.gesehen[0]
    assert len(gesehen) == 4
    assert set(gesehen) == {"img-9", "img-10", "img-11", "img-12"}, "die vier schaerfsten"
    # Und zwar in der Reihenfolge der Aufnahme: die Serie soll so vor dem Modell
    # liegen, wie sie entstanden ist. Die Sekunde ist hier id % 10.
    assert gesehen == ["img-10", "img-11", "img-12", "img-9"]
    con.close()


def test_serie_faellt_bei_einem_fehler_auf_die_technik_zurueck(tmp_path, monkeypatch):
    shoot = _shoot(tmp_path, monkeypatch)
    cfg = config.load()
    con = db.connect(shoot)
    _serie(con, 1, [(1, 100.0), (2, 900.0), (3, 300.0)])
    con.commit()

    class Kaputt:
        name, model = "kaputt", "-"

        def pick(self, items, n):
            raise backends.BackendError("keine Antwort")

    monkeypatch.setattr(backends, "make", lambda *a, **k: Kaputt())
    ergebnis = shortlist.run(shoot, con, cfg)

    assert len(ergebnis["errors"]) == 1
    # Nicht leer geblieben: das technisch beste Bild bekommt Rang 1.
    assert con.execute(
        "SELECT image_id FROM cluster_member WHERE pick_rank = 1").fetchone()[0] == 2
    assert "technisch entschieden" in con.execute("SELECT note FROM run").fetchone()[0]
    con.close()


def test_erfundene_dateinamen_werden_verworfen():
    """Ein Modell, das ein Bild nennt, das nicht in der Serie ist, waehlt nichts."""
    gueltig = {"img-1", "img-2"}
    assert backends._picks('{"picks": ["img-2", "img-7"]}', gueltig) == ["img-2"]
    with pytest.raises(backends.BackendError):
        backends._picks('{"picks": ["img-99"]}', gueltig)
    with pytest.raises(backends.BackendError):
        backends._picks("kein JSON", gueltig)


def test_kleine_serien_kosten_keinen_aufruf(tmp_path, monkeypatch):
    """min_group ist die Schraube fuer die Kosten: darunter rechnet die Technik."""
    shoot = _shoot(tmp_path, monkeypatch)
    cfg = config.load()
    cfg["shortlist"]["min_group"] = 3
    con = db.connect(shoot)
    _serie(con, 1, [(1, 100.0), (2, 900.0)])                        # zu klein
    _serie(con, 2, [(3, 100.0), (4, 200.0), (5, 300.0)])            # gross genug
    con.commit()

    fake = FakeBackend()
    monkeypatch.setattr(backends, "make", lambda *a, **k: fake)
    ergebnis = shortlist.run(shoot, con, cfg)

    assert [g[0] for g in fake.gesehen] == ["img-3"], "nur die grosse Serie ging ans Modell"
    assert ergebnis["computed"] == 1 and ergebnis["groups"] == 1
    # Die kleine Serie ist trotzdem entschieden - sonst bliebe sie ewig offen.
    assert con.execute(
        "SELECT image_id FROM cluster_member WHERE cluster_id = 1 AND pick_rank = 1"
    ).fetchone()[0] == 2
    assert shortlist.groups(con, cfg) == []
    con.close()


def test_uebersicht_zeigt_was_der_lauf_kosten_wuerde(tmp_path, monkeypatch):
    """Die Zahl in der Übersicht ist die, die den Preis treibt: Bilder, nicht Serien."""
    from fotocull import server

    shoot = _shoot(tmp_path, monkeypatch)
    con = db.connect(shoot)
    _serie(con, 1, [(1, 100.0), (2, 200.0)])                         # 2 Bilder
    _serie(con, 2, [(i, float(i)) for i in range(3, 15)])            # 12, gedeckelt auf 8
    con.commit()
    con.close()

    server.state.shoots.clear()
    offen = server.state.open(shoot)
    offen.cfg["shortlist"].update({"max_candidates": 8, "min_group": 2})
    assert server.api_shoot(offen)["counts"]["to_compare"] == 10

    # Grössere Mindestserie: die Zweier-Serie faellt raus.
    offen.cfg["shortlist"]["min_group"] = 3
    assert server.api_shoot(offen)["counts"]["to_compare"] == 8
    server.state.shoots.clear()
