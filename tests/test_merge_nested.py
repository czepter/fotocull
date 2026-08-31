"""Der Ueberordner ueber schon eingelesenen Shootings: erkennen und uebernehmen.

Ohne das faengt jeder, der einmal den Ordner darueber oeffnet, still von vorn an
- gleiche Dateien, zweiter Zustand, alle Bewertungen liegen im Unterordner.
"""

from fastapi.testclient import TestClient

from fotocull import cluster, config, db, index, server, technical


def test_ueberordner_uebernimmt_das_unter_shooting(shoot, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "RECENT", tmp_path / "recent.json")
    monkeypatch.setattr(server, "OPEN", tmp_path / "open.json")
    server.state.shoots.clear()
    client = TestClient(server.app)

    # Das Unter-Shooting ist durch: eingelesen, gemessen, gruppiert.
    trauung = shoot / "01 Trauung"
    cfg = config.load(trauung)
    cfg["technical"]["faces"] = False              # Vision ist nicht ueberall da
    con = db.connect(trauung)
    assert index.run(trauung, con, cfg)[0] == 4
    technical.run(trauung, con, cfg)
    cluster.run(con, cfg)
    con.execute("""INSERT INTO decision (image_id, tier, source)
                   SELECT id, 'highlight', 'human' FROM image LIMIT 1""")
    con.commit()
    con.close()

    ober = client.post("/api/shoot/open", json={"path": str(shoot)}).json()
    assert ober["counts"]["images"] == 0
    assert [n["name"] for n in ober["nested"]] == ["01 Trauung"]
    assert ober["nested"][0]["relation"] == "unter"

    nach = client.post("/api/shoot/merge", params={"shoot": str(shoot)},
                       json={"path": str(trauung)})
    assert nach.status_code == 200, nach.text
    daten = nach.json()
    assert daten["merged"]["images"] == 4
    # Drei Bilder der Serie teilen sich ein Preview - der Cache zaehlt Dateien.
    assert daten["merged"]["previews"] == 2
    assert daten["counts"]["images"] == 4
    assert daten["counts"]["technical"] == 4
    assert daten["counts"]["clusters"] == daten["merged"]["clusters"] > 0
    assert daten["counts"]["highlight"] == 1
    assert [p["phase"] for p in daten["phases"]] == ["01 Trauung"]

    # Der Punkt der Uebung: das Einlesen im Ueberordner kostet nur noch das,
    # was dort vorher nicht stand.
    con = db.connect(shoot, create=False)
    offen, _ = index.run(shoot, con, config.load(shoot))
    con.close()
    assert offen == 2                              # nur der Sektempfang

    # Der Unterordner bleibt, wie er war - Uebernehmen ist kein Verschieben.
    assert db.db_path(trauung).is_file()
