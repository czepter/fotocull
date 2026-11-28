"""Die Einstellungsseite schreibt in dieselben Dateien wie die Regler in der
Übersicht. Wichtig ist dabei nur zweierlei: dass ein vertippter Wert nicht
durchkommt, und dass "nur hier" wirklich nur hier gilt."""

from __future__ import annotations

from fastapi.testclient import TestClient

from fotocull import config, db, server


def _client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "STATE", tmp_path / "state")
    monkeypatch.setattr(server, "RECENT", tmp_path / "recent.json")
    monkeypatch.setattr(server, "OPEN", tmp_path / "open.json")
    monkeypatch.setattr(config, "USER_CONFIG", tmp_path / "global" / "fotocull.toml")
    server.state.shoots.clear()
    return TestClient(server.app)


def test_global_speichern_und_oertliche_ausnahme(shoot, tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    trauung = shoot / "01 Trauung"
    assert client.post("/api/shoot/open", json={"path": str(trauung)}).status_code == 200
    p = {"shoot": str(trauung)}

    vorher = client.get("/api/config", params=p).json()
    assert vorher["tables"]["shortlist"]["max_picks"] == 3
    assert vorher["local"]["shortlist"] == []

    # Global: landet in der Nutzerdatei, nicht im Shooting-Ordner.
    antwort = client.put("/api/config", params=p, json={
        "table": "shortlist", "values": {"max_picks": 2},
        "scope": "global"})
    assert antwort.status_code == 200, antwort.text
    assert antwort.json()["tables"]["shortlist"]["max_picks"] == 2
    assert config.read_table(config.USER_CONFIG, "shortlist")["max_picks"] == 2
    assert not (trauung / "fotocull.toml").exists()

    # Nur hier: steht danach im Ordner und ist als oertlich markiert.
    antwort = client.put("/api/config", params=p, json={
        "table": "shortlist", "values": {"max_picks": 1}, "scope": "shoot"}).json()
    assert antwort["local"]["shortlist"] == ["max_picks"]
    assert config.read_table(trauung / "fotocull.toml", "shortlist")["max_picks"] == 1
    assert config.read_table(config.USER_CONFIG, "shortlist")["max_picks"] == 2

    # Zurueck auf global loescht die Ausnahme, sonst wuerde sie den Wert verdecken.
    antwort = client.put("/api/config", params=p, json={
        "table": "shortlist", "values": {"max_picks": 3}, "scope": "global"}).json()
    assert antwort["local"]["shortlist"] == []
    assert antwort["tables"]["shortlist"]["max_picks"] == 3
    # Und das offene Shooting rechnet sofort damit.
    assert server.state.shoots[str(trauung)].cfg["shortlist"]["max_picks"] == 3


def test_werte_werden_begrenzt_und_unbekannte_abgewiesen(shoot, tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    trauung = shoot / "01 Trauung"
    client.post("/api/shoot/open", json={"path": str(trauung)})
    p = {"shoot": str(trauung)}

    # Ausserhalb der Grenze: nicht Fehler, sondern gekappt - der Wert soll gelten.
    nach = client.put("/api/config", params=p, json={
        "table": "shortlist", "values": {"max_picks": 999}}).json()
    assert nach["tables"]["shortlist"]["max_picks"] == 10

    assert client.put("/api/config", params=p, json={
        "table": "shortlist", "values": {"max_picks": "drei"}}).status_code == 400
    assert client.put("/api/config", params=p, json={
        "table": "shortlist", "values": {"gibtsnicht": 1}}).status_code == 400
    # Aus der Zeit mit Claude: Tabelle und Schluessel gibt es nicht mehr.
    assert client.put("/api/config", params=p, json={
        "table": "score", "values": {"backend": "api"}}).status_code == 400
    assert client.put("/api/config", params=p, json={
        "table": "select", "values": {"model": "claude-opus-4-6"}}).status_code == 400
    assert client.put("/api/config", params=p, json={
        "table": "index", "values": {"threads": 1}}).status_code == 400
    # Ein leerer Pfad zum Converter ist erlaubt (= der uebliche Ort), ein leerer Text sonst nicht.
    assert client.put("/api/config", params=p, json={
        "table": "dng", "values": {"converter": ""}, "scope": "shoot"}).status_code == 200


def test_ohne_offenes_shooting_gibt_es_die_globalen_werte(tmp_path, monkeypatch):
    """Die Seite ist auch von der Shooting-Liste aus erreichbar."""
    client = _client(tmp_path, monkeypatch)
    antwort = client.get("/api/config").json()
    assert antwort["shoot"] is None
    assert "score" not in antwort["tables"]
    assert antwort["tables"]["shortlist"]["distinct_cosine"] == 0.97
    assert antwort["local"]["shortlist"] == []

    assert client.put("/api/config", json={
        "table": "cluster", "values": {"max_hamming": 6}}).status_code == 200
    assert config.read_table(config.USER_CONFIG, "cluster")["max_hamming"] == 6
    # "nur hier" ohne Shooting waere ein Schreiben ins Nichts.
    assert client.put("/api/config", json={
        "table": "cluster", "values": {"max_hamming": 6}, "scope": "shoot"}).status_code == 400


def test_alte_toml_mit_claude_schluesseln_wird_ohne_fehler_geladen(tmp_path):
    """Eine fotocull.toml aus der Zeit mit Claude: ihre toten Schluessel werden ignoriert."""
    ordner = tmp_path / "s"
    ordner.mkdir()
    (ordner / "fotocull.toml").write_text(
        '[score]\nbackend = "api-batch"\nmodel = "claude-haiku"\n'
        '[shortlist]\nmax_picks = 2\nmodel = "x"\ncli_model = "haiku"\nmin_group = 3\n'
        '[select]\nbackend = "claude-cli"\nrole_floor = 0.7\nwith_images = true\n')
    cfg = config.load(ordner)
    assert "score" not in cfg
    assert cfg["shortlist"]["max_picks"] == 2 and "model" not in cfg["shortlist"]
    assert "cli_model" not in cfg["shortlist"] and "min_group" not in cfg["shortlist"]
    assert cfg["select"]["role_floor"] == 0.7
    assert "backend" not in cfg["select"] and "with_images" not in cfg["select"]
