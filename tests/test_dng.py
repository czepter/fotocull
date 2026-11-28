"""Arbeitsbilder ueber den Adobe DNG Converter, mit einem Ersatz-Converter (kein Adobe
auf Linux): Batches, kollisionsfreie Namen, Idempotenz, Abbruch, Rueckfall, Aufwerten."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
import threading
import time
from pathlib import Path

import pytest
from PIL import Image

from conftest import build_arw, make_jpeg
from fotocull import config, db, dng, index


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """Ein ausfuehrbarer Ersatz fuer den Converter und sein Aufrufprotokoll."""
    script = tmp_path / "fake-dng-converter"
    script.write_text(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(Path(__file__).parent)!r})\n"
                      "import fake_dng_converter\nraise SystemExit(fake_dng_converter.main(sys.argv))\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_DNG_LOG", str(log))

    class F:
        path = script

        @staticmethod
        def calls():
            return [json.loads(ln) for ln in log.read_text().splitlines()] if log.exists() else []

    return F


@pytest.fixture
def cfg(fake):
    c = config.load()
    c["dng"]["converter"] = str(fake.path)
    c["dng"]["batch"] = 3
    return c


def make_shoot(tmp_path, n=5, orientation=1):
    root = tmp_path / "Hochzeit"
    (root / "01 Trauung").mkdir(parents=True)
    (root / "02 Feier").mkdir()
    # Dieselbe Dateinummer in zwei Unterordnern: die Namen kollidieren im Converter.
    build_arw(root / "01 Trauung" / "DSC00001.ARW", make_jpeg(1616, 1080, seed=1), "2026:07:12 14:00:01")
    build_arw(root / "02 Feier" / "DSC00001.ARW", make_jpeg(1616, 1080, seed=2), "2026:07:12 18:00:01")
    for i in range(2, n):
        build_arw(root / "01 Trauung" / f"DSC0000{i}.ARW", make_jpeg(1616, 1080, seed=i),
                  f"2026:07:12 14:00:0{i}", orientation=orientation)
    return root


def tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def test_converter_wird_gefunden_oder_nicht(tmp_path, fake):
    assert dng.converter_path({"dng": {"converter": str(fake.path)}}) == fake.path
    assert dng.converter_path({"dng": {"converter": str(tmp_path / "nirgends")}}) is None
    assert dng.converter_path(config.load()) is None or sys.platform in ("darwin", "win32")
    # Linux kennt keinen Standardort, nimmt aber einen eingestellten Pfad wie jeden anderen.
    assert dng.MAC.endswith("Adobe DNG Converter") and "Program Files" in dng.WINDOWS


def test_batches_ohne_doppelte_namen(tmp_path):
    items = [("a/IMG1.ARW", Path("a/IMG1.ARW")), ("b/IMG1.ARW", Path("b/IMG1.ARW")),
             ("c/img1.CR2", Path("c/img1.CR2")), ("a/IMG2.ARW", Path("a/IMG2.ARW")),
             ("a/IMG3.ARW", Path("a/IMG3.ARW"))]
    got = dng.batches(items, 10)
    for batch in got:
        stems = [p.stem.lower() for _, p in batch]
        assert len(stems) == len(set(stems))
    assert sum(len(b) for b in got) == 5 and len(got) == 3        # IMG1 dreimal: drei Aufrufe
    assert [len(b) for b in dng.batches(items[3:] * 1, 1)] == [1, 1]


def test_aufruf_nutzt_die_adobe_flags_und_buendelt(tmp_path, cfg, fake):
    root = make_shoot(tmp_path, n=6)
    con = db.connect(root)
    total, notes = index.run(root, con, cfg)
    calls = fake.calls()
    assert total == 6 and not [n for n in notes if "DNG" in n.reason]
    # 6 Raws, DSC00001 doppelt, batch 3: der Stamm DSC00001 trennt zwei Aufrufe.
    assert sum(len(c["files"]) for c in calls) == 6 and len(calls) == 2
    for c in calls:
        assert c["side"] == 1600 and "-lossy" in c["flags"] and "-p2" in c["flags"]
        assert "-fl" in c["flags"] and "-mp" in c["flags"] and c["out"] != "None"
        assert len(set(f.lower() for f in c["files"])) == len(c["files"])
    rows = con.execute("SELECT preview_source, orientation, raw_size FROM image").fetchall()
    assert all(r["preview_source"] == "adobe-dng" and r["orientation"] == 1 and r["raw_size"] for r in rows)
    con.close()


def test_sidecars_liegen_im_cache_und_nichts_im_shooting_ordner(tmp_path, cfg):
    root = make_shoot(tmp_path)
    vorher = tree(root)
    con = db.connect(root)
    index.run(root, con, cfg)
    con.close()
    assert tree(root) == vorher, "der Index schreibt nichts in den Shooting-Ordner"
    sidecars = sorted(dng.sidecar_dir(root).glob("*.dng"))
    assert len(sidecars) == 5
    assert len({s.name for s in sidecars}) == 5                    # gleiche Dateinamen, getrennte Sidecars
    assert not list(dng.sidecar_dir(root).glob("batch-*"))          # Temp-Verzeichnisse aufgeraeumt
    assert dng.sidecar_dir(root).parent == db.state_dir(root)


def test_arbeitsbild_ist_der_preview_aus_dem_dng_auf_preview_px(tmp_path, cfg):
    root = make_shoot(tmp_path)
    cfg["dng"]["side_px"] = 1200
    con = db.connect(root)
    index.run(root, con, cfg)
    sha = con.execute("SELECT preview_sha1 FROM image LIMIT 1").fetchone()[0]
    w, h = Image.open(db.cache_dir(root) / f"{sha}.jpg").size
    assert max(w, h) == 1200, "kleiner als preview_px: nie vergroessert"
    con.close()


def test_zweiter_lauf_wandelt_nichts_neu(tmp_path, cfg, fake):
    root = make_shoot(tmp_path)
    con = db.connect(root)
    index.run(root, con, cfg)
    n = len(fake.calls())
    assert index.run(root, con, cfg)[0] == 0 and len(fake.calls()) == n
    # Ein neues Raw: nur das geht an den Converter.
    build_arw(root / "01 Trauung" / "NEU.ARW", make_jpeg(1616, 1080, seed=9), "2026:07:12 15:00:00")
    assert index.run(root, con, cfg)[0] == 1
    assert fake.calls()[-1]["files"] == ["NEU.ARW"]
    # Ein veraendertes Raw (Groesse): wird neu gewandelt, sein Messstand verworfen.
    iid = con.execute("SELECT id FROM image WHERE filename = 'NEU.ARW'").fetchone()[0]
    con.execute("INSERT INTO measure (image_id, aesthetic, passes) VALUES (?, 5.0, '{}')", (iid,))
    con.commit()
    build_arw(root / "01 Trauung" / "NEU.ARW", make_jpeg(1616, 1080, seed=77), "2026:07:12 15:00:00",
              thumb=make_jpeg(320, 240, 3))
    assert index.run(root, con, cfg)[0] == 1
    assert con.execute("SELECT COUNT(*) FROM measure WHERE image_id = ?", (iid,)).fetchone()[0] == 0
    con.close()


def test_ohne_converter_rueckfall_auf_den_eingebetteten_preview_mit_anmerkung(tmp_path):
    root = make_shoot(tmp_path)
    con = db.connect(root)
    total, notes = index.run(root, con, config.load())
    assert total == 5
    assert any("Adobe DNG Converter nicht gefunden" in n.reason for n in notes)
    assert {r[0] for r in con.execute("SELECT preview_source FROM image")} == {"embedded"}
    assert not dng.sidecar_dir(root).exists()
    con.close()


def test_spaeter_installierter_converter_wertet_auf_und_verwirft_die_messung(tmp_path, cfg, fake):
    root = make_shoot(tmp_path)
    con = db.connect(root)
    kein = config.load()
    index.run(root, con, kein)                        # ohne Converter
    iid = con.execute("SELECT id FROM image ORDER BY id LIMIT 1").fetchone()[0]
    con.execute("INSERT INTO measure (image_id, aesthetic, passes) VALUES (?, 5.0, '{}')", (iid,))
    con.execute("INSERT INTO embedding (image_id, model, vector) VALUES (?, 'm', x'00')", (iid,))
    con.execute("INSERT INTO decision (image_id, tier, source, rank, decided_at) VALUES (?, 'out', 'human', NULL, 'x')", (iid,))
    con.commit()
    alt = con.execute("SELECT preview_sha1 FROM image WHERE id = ?", (iid,)).fetchone()[0]

    total, _ = index.run(root, con, cfg)              # jetzt mit Converter
    assert total == 5
    row = con.execute("SELECT preview_source, preview_sha1 FROM image WHERE id = ?", (iid,)).fetchone()
    assert row["preview_source"] == "adobe-dng" and row["preview_sha1"] != alt
    assert con.execute("SELECT COUNT(*) FROM measure").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM embedding").fetchone()[0] == 0
    # Die Entscheidung am Raw bleibt.
    assert con.execute("SELECT tier, source FROM decision WHERE image_id = ?", (iid,)).fetchone()[:] == ("out", "human")
    con.close()


def test_fehlt_einzelnen_raws_das_dng_geht_es_mit_dem_eingebetteten_preview_weiter(tmp_path, cfg, monkeypatch):
    root = make_shoot(tmp_path)
    monkeypatch.setenv("FAKE_DNG_SKIP", "DSC00002")
    con = db.connect(root)
    total, notes = index.run(root, con, cfg)
    assert total == 5
    assert any("DSC00002" in n.rel_path and "fehlgeschlagen" in n.reason for n in notes)
    src = dict(con.execute("SELECT filename, preview_source FROM image").fetchall())
    assert src["DSC00002.ARW"] == "embedded" and src["DSC00003.ARW"] == "adobe-dng"
    con.close()


def test_dng_ohne_preview_wird_von_rawpy_gerechnet_oder_faellt_zurueck(tmp_path, cfg, monkeypatch):
    root = make_shoot(tmp_path, n=3)
    monkeypatch.setenv("FAKE_DNG_NOPREVIEW", "1")
    con = db.connect(root)
    # Ohne rawpy: eingebetteter Preview, mit Anmerkung.
    monkeypatch.setattr(index.render, "importable", lambda: False)
    _t, notes = index.run(root, con, cfg)
    assert any("ohne Preview" in n.reason for n in notes)
    assert {r[0] for r in con.execute("SELECT preview_source FROM image")} == {"embedded"}
    con.close()

    root2 = make_shoot(tmp_path / "zwei", n=3)
    con = db.connect(root2)
    monkeypatch.setattr(index.render, "importable", lambda: True)
    buf = io.BytesIO()
    Image.new("RGB", (2000, 1300), (10, 120, 200)).save(buf, "JPEG")
    gerufen = []
    monkeypatch.setattr(index.render, "render_dng", lambda p, px: (gerufen.append(p), buf.getvalue())[1])
    index.run(root2, con, cfg)
    assert len(gerufen) == 3 and all(p.suffix == ".dng" for p in gerufen)
    assert {r[0] for r in con.execute("SELECT preview_source FROM image")} == {"adobe-dng"}
    con.close()


def test_orientierung_wird_ins_arbeitsbild_gebacken(tmp_path, cfg):
    root = make_shoot(tmp_path, n=3, orientation=6)
    con = db.connect(root)
    index.run(root, con, cfg)
    rows = con.execute("SELECT filename, preview_sha1, width, height, orientation FROM image "
                       "WHERE filename IN ('DSC00002.ARW')").fetchall()
    r = rows[0]
    assert r["orientation"] == 1 and r["height"] > r["width"], "Hochformat: die Drehung ist im Bild"
    assert Image.open(db.cache_dir(root) / f"{r['preview_sha1']}.jpg").size[1] > Image.open(
        db.cache_dir(root) / f"{r['preview_sha1']}.jpg").size[0]
    con.close()


def test_hochkant_vorgerenderter_preview_wird_nicht_ein_zweites_mal_gedreht():
    assert index._upright(6, 800, 1200) == 1          # Adobe hat schon gedreht
    assert index._upright(6, 1200, 800) == 6          # noch quer: die Lage gehoert drauf
    assert index._upright(1, 1200, 800) == 1


def test_abbruch_beendet_den_converter_und_laesst_keine_temp_dateien(tmp_path, cfg, monkeypatch):
    root = make_shoot(tmp_path)
    monkeypatch.setenv("FAKE_DNG_SLEEP", "30")
    con = db.connect(root)
    abbrechen = threading.Event()

    def progress(done, total, name):
        if abbrechen.is_set():
            raise KeyboardInterrupt("abgebrochen")

    threading.Timer(1.0, abbrechen.set).start()
    t0 = time.time()
    with pytest.raises(KeyboardInterrupt):
        index.run(root, con, cfg, progress)
    assert time.time() - t0 < 15, "der Converter wurde beendet, nicht abgewartet"
    assert not list(dng.sidecar_dir(root).glob("batch-*"))
    assert con.execute("SELECT COUNT(*) FROM image").fetchone()[0] == 0
    con.close()


def test_entscheidung_am_raw_ueberlebt_den_wechsel_auf_den_converter(tmp_path, cfg):
    root = make_shoot(tmp_path)
    con = db.connect(root)
    index.run(root, con, config.load())
    iid = con.execute("SELECT id FROM image ORDER BY id LIMIT 1").fetchone()[0]
    con.execute("INSERT INTO decision (image_id, tier, source, rank, decided_at) VALUES (?, 'highlight', 'human', 1, 'x')", (iid,))
    con.commit()
    index.run(root, con, cfg)
    assert con.execute("SELECT id FROM image ORDER BY id LIMIT 1").fetchone()[0] == iid     # dieselbe Zeile
    assert con.execute("SELECT tier, source FROM decision WHERE image_id = ?", (iid,)).fetchone()[:] == ("highlight", "human")
    con.close()


def test_converter_der_nichts_erzeugt_ist_ein_fehler_pro_datei_kein_absturz(tmp_path, cfg, monkeypatch):
    root = make_shoot(tmp_path, n=3)
    monkeypatch.setenv("FAKE_DNG_SKIP", "DSC00001,DSC00002")
    res = dng.convert(root, [("01 Trauung/DSC00001.ARW", root / "01 Trauung" / "DSC00001.ARW"),
                              ("01 Trauung/DSC00002.ARW", root / "01 Trauung" / "DSC00002.ARW")], cfg)
    assert all(isinstance(v, str) and "kein DNG erzeugt" in v for v in res.values())


def test_api_nennt_den_converter_und_oeffnet_adobes_seite(tmp_path, monkeypatch, fake):
    from fastapi.testclient import TestClient

    from fotocull import server

    monkeypatch.setattr(server, "RECENT", tmp_path / "recent.json")
    monkeypatch.setattr(server, "OPEN", tmp_path / "open.json")
    client = TestClient(server.app)
    d = client.get("/api/models").json()["dng"]
    assert d["found"] is False and d["url"].startswith("https://helpx.adobe.com/")
    assert d["supported"] is (sys.platform in ("darwin", "win32"))

    import webbrowser
    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)
    assert client.post("/api/dng/download-page").json()["opened"] is True
    assert opened == [dng.DOWNLOAD_PAGE]      # kein Download, kein Aufruf von Adobes Installer

    monkeypatch.setattr(config, "load", (lambda real: lambda *a, **k: {
        **real(*a, **k), "dng": {**real(*a, **k)["dng"], "converter": str(fake.path)}})(config.load))
    d = client.get("/api/models").json()["dng"]
    assert d["found"] and d["supported"] and d["path"] == str(fake.path)
