"""Der Zustand liegt unter ~/.fotocull, nicht im Shooting-Ordner."""

from pathlib import Path

import pytest

from fotocull import db


def test_zustand_liegt_im_heimatverzeichnis(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "STATE", tmp_path / "state")
    shoot = tmp_path / "shoot"
    shoot.mkdir()

    assert db.db_path(shoot).parent == db.state_dir(shoot)
    assert shoot not in db.db_path(shoot).parents

    con = db.connect(shoot)
    con.close()
    assert db.db_path(shoot).is_file()
    assert not (shoot / ".fotocull").exists()
    assert (db.state_dir(shoot) / "shoot.txt").read_text("utf-8").strip() == str(shoot)


def test_alter_index_zieht_um(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "STATE", tmp_path / "state")
    shoot = tmp_path / "shoot"
    (shoot / ".fotocull").mkdir(parents=True)

    con = db.connect(shoot)                       # erst anlegen, dann zurueckschieben
    con.execute("INSERT INTO image (rel_path, filename) VALUES ('a.arw', 'a.arw')")
    con.commit()
    con.close()
    alt = shoot / ".fotocull" / "index.sqlite"
    db.db_path(shoot).rename(alt)

    con = db.connect(shoot, create=False)
    assert con.execute("SELECT filename FROM image").fetchone()["filename"] == "a.arw"
    con.close()
    assert not alt.exists()
    assert db.db_path(shoot).is_file()


def _index(shoot: Path, dateien: list[str]) -> None:
    con = db.connect(shoot)
    for rel in dateien:
        con.execute("INSERT INTO image (rel_path, filename) VALUES (?, ?)",
                    (rel, rel.rsplit("/", 1)[-1]))
    con.commit()
    con.close()


def test_verschobener_ordner_wird_gefunden_und_uebernommen(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "STATE", tmp_path / "state")
    alt, neu = tmp_path / "alt", tmp_path / "neu"
    dateien = [f"01 Trauung/DSC0{i}.ARW" for i in range(40)]
    for ordner in (alt, neu):
        (ordner / "01 Trauung").mkdir(parents=True)
    for rel in dateien:
        (neu / rel).write_bytes(b"x")
    _index(alt, dateien)
    kennung = db.shoot_id(alt)

    import shutil
    shutil.rmtree(alt)                       # Shooting ist umgezogen

    kandidat, = db.match(neu)
    assert kandidat["id"] == kennung and kandidat["hits"] == kandidat["probed"]
    assert kandidat["images"] == 40

    assert db.adopt(neu, kennung) == str(alt)
    con = db.connect(neu, create=False)
    assert con.execute("SELECT COUNT(*) FROM image").fetchone()[0] == 40
    con.close()


def test_fremder_ordner_passt_nicht(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "STATE", tmp_path / "state")
    alt, fremd = tmp_path / "alt", tmp_path / "fremd"
    alt.mkdir()
    (fremd / "01 Trauung").mkdir(parents=True)
    _index(alt, [f"01 Trauung/DSC0{i}.ARW" for i in range(40)])

    import shutil
    shutil.rmtree(alt)
    assert db.match(fremd) == []              # gleicher Aufbau, andere Dateien


def test_adopt_weist_unsinnige_kennung_ab(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "STATE", tmp_path / "state")
    shoot = tmp_path / "shoot"
    shoot.mkdir()
    for quelle in ("../../etc", "nicht hex", "deadbeefdeadbeef"):
        with pytest.raises(ValueError):
            db.adopt(shoot, quelle)


def test_ueberordner_kennt_die_schon_eingelesenen_unterordner(tmp_path, monkeypatch):
    """Wer den Ordner ueber fertigen Shootings oeffnet, bekommt sie zu sehen."""
    from fotocull import server

    monkeypatch.setattr(db, "STATE", tmp_path / "state")
    ober = tmp_path / "08 Hochzeit"
    unter = ober / "01 Trauung"
    unter.mkdir(parents=True)
    _index(unter, ["DSC01.ARW", "DSC02.ARW"])

    treffer = server.verschachtelt(ober)
    assert [t["name"] for t in treffer] == ["01 Trauung"]
    assert treffer[0]["relation"] == "unter"
    assert treffer[0]["counts"]["images"] == 2

    # Andersherum genauso: aus dem Unterordner heraus faellt der Ueberordner auf.
    _index(ober, ["01 Trauung/DSC01.ARW"])
    assert [t["relation"] for t in server.verschachtelt(unter)] == ["ueber"]

    # Nachbarn ohne Verschachtelung tauchen nicht auf.
    nachbar = tmp_path / "09 Anderes"
    nachbar.mkdir()
    _index(nachbar, ["DSC09.ARW"])
    assert [t["name"] for t in server.verschachtelt(ober)] == ["01 Trauung"]


def test_unter_shooting_wird_uebernommen(tmp_path, monkeypatch):
    """Uebernehmen holt alles herueber, damit das Einlesen nur noch den Rest kostet."""
    monkeypatch.setattr(db, "STATE", tmp_path / "state")
    ober = tmp_path / "08 Hochzeit"
    unter = ober / "01 Trauung"
    unter.mkdir(parents=True)

    con = db.connect(unter)
    for i in (1, 2):
        con.execute("""INSERT INTO image (id, rel_path, filename, preview_sha1, orientation, seen_at)
                       VALUES (?, ?, ?, ?, 1, '2026-08-22T10:00:00')""",
                    (i, f"DSC0{i}.ARW", f"DSC0{i}.ARW", f"sha{i}"))
        con.execute("INSERT INTO technical (image_id, sharpness) VALUES (?, ?)", (i, 0.5))
        con.execute("INSERT INTO score (image_id, emotion) VALUES (?, ?)", (i, 4))
    con.execute("INSERT INTO decision (image_id, tier, source) VALUES (1, 'highlight', 'human')")
    con.execute("INSERT INTO cluster (id, representative) VALUES (7, 2)")
    con.executemany("INSERT INTO cluster_member (cluster_id, image_id) VALUES (7, ?)", [(1,), (2,)])
    con.execute("INSERT INTO run (stage, backend, items) VALUES ('score', 'claude-cli', 2)")
    con.commit()
    con.close()
    cache = db.cache_dir(unter)
    cache.mkdir(parents=True, exist_ok=True)
    (cache / "sha1.jpg").write_bytes(b"jpeg")

    ergebnis = db.merge(ober, unter)
    assert ergebnis["images"] == 2 and ergebnis["clusters"] == 1
    assert (db.cache_dir(ober) / "sha1.jpg").read_bytes() == b"jpeg"

    con = db.connect(ober, create=False)
    rels = [r[0] for r in con.execute("SELECT rel_path FROM image ORDER BY rel_path")]
    assert rels == ["01 Trauung/DSC01.ARW", "01 Trauung/DSC02.ARW"]
    assert {r[0] for r in con.execute("SELECT phase FROM image")} == {"01 Trauung"}
    # Die Kennungen sind neu, die Verknuepfungen zeigen trotzdem richtig.
    rel = con.execute("""SELECT i.rel_path FROM cluster c
                         JOIN image i ON i.id = c.representative""").fetchone()[0]
    assert rel == "01 Trauung/DSC02.ARW"
    assert con.execute("SELECT COUNT(*) FROM cluster_member").fetchone()[0] == 2
    assert con.execute("SELECT COUNT(*) FROM score").fetchone()[0] == 2
    tier, hoch = con.execute("""SELECT d.tier, i.rel_path FROM decision d
                                JOIN image i ON i.id = d.image_id""").fetchone()
    assert (tier, hoch) == ("highlight", "01 Trauung/DSC01.ARW")
    assert con.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 1
    assert con.execute("SELECT seen_at FROM image LIMIT 1").fetchone()[0] is not None
    con.close()

    # Zweimal uebernehmen darf nichts verdoppeln.
    db.merge(ober, unter)
    con = db.connect(ober, create=False)
    assert con.execute("SELECT COUNT(*) FROM image").fetchone()[0] == 2
    assert con.execute("SELECT COUNT(*) FROM cluster").fetchone()[0] == 1
    assert con.execute("SELECT COUNT(*) FROM cluster_member").fetchone()[0] == 2
    assert con.execute("SELECT COUNT(*) FROM run").fetchone()[0] == 1
    con.close()

    with pytest.raises(ValueError):
        db.merge(unter, ober)                     # nur von unten nach oben


def test_alte_bewertungstabelle_bekommt_die_neuen_spalten(tmp_path, monkeypatch):
    """Ein Shooting von vor der Rollen- und der Filterachse muss weiterlaufen.
    Ohne die Wanderung bricht jeder Zugriff auf score mit "no such column"."""
    monkeypatch.setattr(db, "STATE", tmp_path / "state")
    shoot = tmp_path / "shoot"
    shoot.mkdir()

    con = db.connect(shoot)
    con.execute("INSERT INTO image (id, rel_path, filename) VALUES (1, 'a.ARW', 'a.ARW')")
    con.execute("""INSERT INTO score (image_id, model, emotion, moment, composition,
                                      tags, scored_at)
                   VALUES (1, 'alt', 8, 7, 6, '["child"]', '2026-01-01')""")
    con.commit()
    for spalte in ("role", "minors"):                 # Stand vor den zwei Achsen
        con.execute(f"ALTER TABLE score DROP COLUMN {spalte}")
    con.commit()
    con.close()

    con = db.connect(shoot)
    spalten = {r["name"] for r in con.execute("PRAGMA table_info(score)")}
    assert {"role", "minors"} <= spalten
    zeile = con.execute("SELECT emotion, role, minors, tags FROM score").fetchone()
    # Leer, nicht falsch: die Auswahl liest daraus "unbekannt" und faellt fuer
    # den Kinderfilter auf den Tag zurueck.
    assert (zeile["emotion"], zeile["role"], zeile["minors"]) == (8, None, None)
    assert zeile["tags"] == '["child"]'
    con.close()
