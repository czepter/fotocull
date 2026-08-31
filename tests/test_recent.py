"""Die Merkliste: archivieren und entfernen ruehren den Ordner nicht an."""

from fastapi.testclient import TestClient

from fotocull import server


def test_archive_and_remove(tmp_path, monkeypatch):
    shoot = tmp_path / "Shooting"
    shoot.mkdir()
    monkeypatch.setattr(server, "RECENT", tmp_path / "recent.json")
    server.touch_recent(shoot, shoot.name, 12)
    client = TestClient(server.app)

    entry, = client.get("/api/recent").json()
    assert entry["archived"] is False and entry["available"] is True

    entry, = client.patch("/api/recent", json={"path": str(shoot), "archived": True}).json()
    assert entry["archived"] is True
    assert shoot.is_dir()

    assert client.patch("/api/recent", json={"path": str(shoot)}).json() == []
    assert shoot.is_dir()


def test_span_over_midnight():
    # Uhrzeiten allein wuerden hier eine negative Dauer ergeben.
    assert server._span("2026-05-17T13:20:00", "2026-05-18T01:58:00") == "13:20 – 01:58 · 12 h 38"
    assert server._span("2026-05-17T13:20:00", "2026-05-17T13:45:00") == "13:20 – 13:45 · 25 min"
    assert server._span(None, "2026-05-17T13:45:00") is None


def test_stats_reads_the_shoot_without_opening_it(tmp_path):
    from fotocull import db

    shoot = tmp_path / "Shooting"
    shoot.mkdir()
    assert server.stats(shoot) is None          # kein Index, keine Zahlen

    con = db.connect(shoot)
    con.executemany(
        "INSERT INTO image (rel_path, filename, captured_at) VALUES (?, ?, ?)",
        [("a.ARW", "a.ARW", "2026-05-17T13:20:00"),
         ("b.ARW", "b.ARW", "2026-05-18T01:58:00")])
    con.commit()
    con.close()

    st = server.stats(shoot)
    assert st["counts"]["images"] == 2 and st["counts"]["clusters"] == 0
    assert st["done"] == 1 and st["cta"] == "Einlesen"
    assert st["date"] == "2026-05-17"
    assert st["span"] == "13:20 – 01:58 · 12 h 38"
