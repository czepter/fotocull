"""Der eingebettete Preview traegt kein EXIF. Drehen muss der Server."""

import io

from fastapi.testclient import TestClient
from PIL import Image

from conftest import build_arw, make_jpeg
from fotocull import config, db, index, server


def test_preview_wird_nach_orientation_gedreht(tmp_path, monkeypatch):
    cache = lambda shoot: tmp_path / "cache"
    monkeypatch.setattr(db, "cache_dir", cache)
    monkeypatch.setattr(index, "cache_dir", cache)
    shoot = tmp_path / "Shooting"
    shoot.mkdir()
    build_arw(shoot / "quer.ARW", make_jpeg(800, 400), orientation=1)
    build_arw(shoot / "hoch.ARW", make_jpeg(800, 400), orientation=6)

    cfg = config.load(shoot)
    con = db.connect(shoot)
    index.run(shoot, con, cfg)
    ids = {r["filename"]: r["id"] for r in con.execute("SELECT id, filename FROM image")}
    con.close()

    server.state.shoots.clear()
    server.state.open(shoot).cfg = cfg
    client = TestClient(server.app)
    groesse = lambda name: Image.open(io.BytesIO(
        client.get(f"/api/preview/{ids[name]}?w=400").content)).size

    breit, hoch = groesse("quer.ARW"), groesse("hoch.ARW")
    assert breit[0] > breit[1]
    assert hoch[1] > hoch[0]          # gedreht, sonst laege es quer
