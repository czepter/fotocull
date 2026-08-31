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
