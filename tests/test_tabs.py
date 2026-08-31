"""Mehrere Shootings gleichzeitig offen: jede Anfrage muss in ihrer eigenen
Datenbank landen. Ohne diesen Test faellt der Rueckfall auf "das eine offene
Shooting" niemandem auf - er greift nur, solange genau eines offen ist."""

from fastapi.testclient import TestClient

from fotocull import server


def oeffne(client, path):
    antwort = client.post("/api/shoot/open", json={"path": str(path)})
    assert antwort.status_code == 200, antwort.text
    return antwort.json()


def test_zwei_shootings_bleiben_getrennt(shoot, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "RECENT", tmp_path / "recent.json")
    monkeypatch.setattr(server, "OPEN", tmp_path / "open.json")
    server.state.shoots.clear()
    client = TestClient(server.app)

    trauung, sekt = shoot / "01 Trauung", shoot / "02 Sektempfang"
    assert oeffne(client, trauung)["counts"]["on_disk"] == 4
    assert oeffne(client, sekt)["counts"]["on_disk"] == 2

    offen = client.get("/api/shoots").json()
    assert [e["name"] for e in offen] == ["01 Trauung", "02 Sektempfang"]

    # Der Parameter entscheidet, welche Datenbank antwortet.
    for pfad, erwartet in ((trauung, 4), (sekt, 2)):
        counts = client.get("/api/shoot", params={"shoot": str(pfad)}).json()["counts"]
        assert counts["on_disk"] == erwartet

    # Ohne Parameter geht es bei zweien nicht mehr - lieber ein Fehler als die
    # falsche Datenbank.
    assert client.get("/api/shoot").status_code == 400
    assert client.get("/api/shoot", params={"shoot": str(tmp_path)}).status_code == 400

    # Die offenen Tabs stehen auf der Platte, damit sie den Neustart ueberleben.
    assert server.read_open() == [str(trauung), str(sekt)]

    client.post("/api/shoot/close", json={"path": str(trauung)})
    assert [e["name"] for e in client.get("/api/shoots").json()] == ["02 Sektempfang"]
    assert trauung.is_dir()                       # geschlossen heisst: nur aus dem Fenster
    assert server.read_open() == [str(sekt)]

    # Genau eines offen: der Rueckfall greift wieder.
    assert client.get("/api/shoot").json()["name"] == "02 Sektempfang"


def test_close_verweigert_solange_ein_auftrag_laeuft(shoot, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "RECENT", tmp_path / "recent.json")
    monkeypatch.setattr(server, "OPEN", tmp_path / "open.json")
    server.state.shoots.clear()
    server.state.jobs.clear()
    client = TestClient(server.app)

    trauung = shoot / "01 Trauung"
    oeffne(client, trauung)
    offen = server.state.shoots[str(trauung)]
    server.state.jobs[99] = server.Job(id=99, stage="score", shoot=offen.key)

    antwort = client.post("/api/shoot/close", json={"path": str(trauung)})
    assert antwort.status_code == 400
    assert "Bewerten" in antwort.json()["detail"]
    assert str(trauung) in server.state.shoots
