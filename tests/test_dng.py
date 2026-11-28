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

from conftest import build_arw, make_exe, make_jpeg
from fotocull import config, db, dng, index


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """Ein ausfuehrbarer Ersatz fuer den Converter und sein Aufrufprotokoll."""
    script = make_exe(tmp_path / "fake-dng-converter",
                      f"import sys\nsys.path.insert(0, {str(Path(__file__).parent)!r})\n"
                      "import fake_dng_converter\nraise SystemExit(fake_dng_converter.main(sys.argv))\n")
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


def test_side_px_hat_ein_minimum_und_gehoert_zum_fingerabdruck(tmp_path, cfg, fake):
    root = make_shoot(tmp_path)
    cfg["dng"]["side_px"] = 1200                         # kleiner als das Arbeitsbild: angehoben
    con = db.connect(root)
    index.run(root, con, cfg)
    assert {c["side"] for c in fake.calls()} == {1536}
    sha = con.execute("SELECT preview_sha1 FROM image LIMIT 1").fetchone()[0]
    assert max(Image.open(db.cache_dir(root) / f"{sha}.jpg").size) == 1536
    n = len(fake.calls())
    assert index.run(root, con, cfg)[0] == 0 and len(fake.calls()) == n
    cfg["dng"]["side_px"] = 2000                         # ein anderer Fingerabdruck: neu wandeln
    assert index.run(root, con, cfg)[0] == 5
    assert {c["side"] for c in fake.calls()[n:]} == {2000}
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


def test_dng_ohne_preview_wird_einmal_neu_gewandelt_dann_rueckfall(tmp_path, cfg, fake, monkeypatch):
    root = make_shoot(tmp_path, n=3)
    monkeypatch.setenv("FAKE_DNG_NOPREVIEW", "1")
    con = db.connect(root)
    _t, notes = index.run(root, con, cfg)
    assert any("ohne Preview" in n.reason or "nicht dekodierbar" in n.reason for n in notes)
    assert {r[0] for r in con.execute("SELECT preview_source FROM image")} == {"embedded"}
    # Zweimal gewandelt (der erste Versuch plus die einmalige Wiederholung), nicht oefter.
    assert sum(len(c["files"]) for c in fake.calls()) == 6
    assert {r[0] for r in con.execute("SELECT state FROM dng_state")} == {"failed"}
    con.close()


def _zweifarbig(w, h):
    """Links rot, rechts blau: an den Farben sieht man, wohin gedreht wurde."""
    im = Image.new("RGB", (w, h), (0, 0, 255))
    im.paste((255, 0, 0), (0, 0, w // 2, h))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=95)
    return buf.getvalue()


@pytest.mark.parametrize("lage,w,h,oben", [(6, 1600, 1000, "rot"), (8, 1600, 1000, "blau"),
                                          (6, 1200, 1200, "rot"), (8, 1200, 1200, "blau")])
def test_lage_des_dng_wird_auf_den_preview_angewandt(tmp_path, cfg, lage, w, h, oben):
    """Die Lage steht im IFD0 des DNG; der Preview darin ist ungedreht. Hoch- und Quadrat-
    format gleichermassen: es wird nichts geraten, die Lage gilt immer."""
    root = tmp_path / "S"
    root.mkdir()
    build_arw(root / "A.ARW", _zweifarbig(w, h), "2026:07:12 14:00:00", orientation=lage)
    con = db.connect(root)
    index.run(root, con, cfg)
    r = con.execute("SELECT preview_sha1, width, height, orientation FROM image").fetchone()
    assert r["orientation"] == 1 and r["height"] >= r["width"]
    im = Image.open(db.cache_dir(root) / f"{r['preview_sha1']}.jpg").convert("RGB")
    farbe = im.getpixel((im.width // 2, 5))
    # Lage 6 (im Uhrzeigersinn gedreht): die linke Haelfte (rot) kommt nach oben; 8: nach unten.
    assert (farbe[0] > 200) == (oben == "rot"), farbe
    con.close()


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


def test_abbruch_bei_neunzig_prozent_verliert_nur_den_letzten_aufruf(tmp_path, cfg, fake):
    root = make_shoot(tmp_path, n=6)                      # 6 Raws, Aufrufe zu 3 -> mindestens zwei
    con = db.connect(root)

    sicht = db.connect(root, create=False)               # sieht nur, was festgeschrieben ist

    def abbrechen(done, total, name):
        if sicht.execute("SELECT COUNT(*) FROM image").fetchone()[0] >= 3:
            raise KeyboardInterrupt("abgebrochen")

    with pytest.raises(KeyboardInterrupt):
        index.run(root, con, cfg, abbrechen)
    con.close()
    # Der fertige Aufruf steht in der Datenbank, auch ohne dass der Lauf zu Ende kam.
    neu = db.connect(root, create=False)
    fertig = neu.execute("SELECT COUNT(*) FROM image WHERE preview_source = 'adobe-dng'").fetchone()[0]
    assert fertig >= 3
    assert neu.execute("SELECT COUNT(*) FROM dng_state WHERE state = 'ok'").fetchone()[0] == fertig
    gewandelt = sum(len(c["files"]) for c in fake.calls())
    index.run(root, neu, cfg)
    nachher = sum(len(c["files"]) for c in fake.calls()) - gewandelt
    assert nachher == 6 - fertig, "nur der Rest wird gewandelt"
    assert neu.execute("SELECT COUNT(*) FROM image WHERE preview_source = 'adobe-dng'").fetchone()[0] == 6
    neu.close()


def test_gescheiterte_wandlung_wird_nicht_bei_jedem_scan_neu_versucht(tmp_path, cfg, fake, monkeypatch):
    root = make_shoot(tmp_path, n=3)
    monkeypatch.setenv("FAKE_DNG_SKIP", "DSC00002")
    con = db.connect(root)
    index.run(root, con, cfg)
    n = len(fake.calls())
    assert con.execute("SELECT state FROM dng_state WHERE rel_path LIKE '%DSC00002%'").fetchone()[0] == "failed"
    index.run(root, con, cfg)
    assert len(fake.calls()) == n, "nichts hat sich geaendert: kein neuer Versuch"
    monkeypatch.delenv("FAKE_DNG_SKIP")
    index.run(root, con, cfg)
    assert len(fake.calls()) == n                        # auch nicht von selbst
    assert index.run(root, con, cfg, retry_failed=True)[0] == 1          # "Erneut versuchen"
    src = dict(con.execute("SELECT filename, preview_source FROM image").fetchall())
    assert src["DSC00002.ARW"] == "adobe-dng"
    # Ein geaenderter Stand des Converters (Fingerabdruck) versucht es ebenfalls neu.
    con.execute("UPDATE dng_state SET state = 'failed', fingerprint = 'alt'")
    con.commit()
    assert index.run(root, con, cfg)[0] == 3
    con.close()


def test_abgeschnittenes_sidecar_wird_nicht_ewig_wiederverwendet(tmp_path, cfg, fake):
    root = make_shoot(tmp_path, n=3)
    con = db.connect(root)
    index.run(root, con, cfg)
    rel = "01 Trauung/DSC00002.ARW"
    sc = dng.sidecar_path(root, rel)
    sc.write_bytes(sc.read_bytes()[:40])                 # abgeschnitten, der Stand sagt weiter "ok"
    # Das Arbeitsbild im Cache ist weg (etwa weil der Cache geleert wurde): es muss neu entstehen.
    sha = con.execute("SELECT preview_sha1 FROM image WHERE rel_path = ?", (rel,)).fetchone()[0]
    (db.cache_dir(root) / f"{sha}.jpg").unlink()
    n = sum(len(c["files"]) for c in fake.calls())
    index.run(root, con, cfg)
    assert sum(len(c["files"]) for c in fake.calls()) == n + 1       # einmal neu gewandelt
    assert dng.sidecar_path(root, rel).stat().st_size > 1000
    assert con.execute("SELECT preview_source FROM image WHERE rel_path = ?", (rel,)).fetchone()[0] == "adobe-dng"
    con.close()


def test_lesefehler_laesst_die_alte_zeile_und_ihre_ableitungen_stehen(tmp_path):
    root = make_shoot(tmp_path, n=3)
    con = db.connect(root)
    index.run(root, con, config.load())
    iid = con.execute("SELECT id FROM image ORDER BY id LIMIT 1").fetchone()[0]
    con.execute("INSERT INTO measure (image_id, aesthetic, passes) VALUES (?, 4.0, '{}')", (iid,))
    con.execute("UPDATE image SET orientation = NULL")   # erzwingt das erneute Lesen
    con.commit()
    (root / "01 Trauung" / "DSC00001.ARW").write_bytes(b"kaputt")    # ein Lesefehler wie auf einem ruckelnden NAS
    index.run(root, con, config.load())
    row = con.execute("SELECT preview_sha1 FROM image WHERE id = ?", (iid,)).fetchone()
    assert row["preview_sha1"] is not None
    assert con.execute("SELECT COUNT(*) FROM measure WHERE image_id = ?", (iid,)).fetchone()[0] == 1
    con.close()


def test_start_des_converters_scheitert_ohne_den_job_abzubrechen(tmp_path, cfg):
    root = make_shoot(tmp_path, n=3)
    # Eine Datei, die sich nicht starten laesst: unter POSIX ein Shebang ins Leere, unter Windows
    # eine .exe, die keine ist (CreateProcess lehnt sie ab).
    kaputt = tmp_path / ("kaputt.exe" if sys.platform == "win32" else "kaputt")
    kaputt.write_text("#!/gibt/es/nicht\n")
    kaputt.chmod(0o755)
    cfg["dng"]["converter"] = str(kaputt)
    con = db.connect(root)
    total, notes = index.run(root, con, cfg)
    assert total == 3 and any("startet nicht" in n.reason for n in notes)
    assert {r[0] for r in con.execute("SELECT preview_source FROM image")} == {"embedded"}
    # Ein Startfehler ist kein Merkmal der Dateien: nichts wird als gescheitert vermerkt.
    assert con.execute("SELECT COUNT(*) FROM dng_state").fetchone()[0] == 0
    con.close()


def test_befehlszeile_bleibt_unter_der_windows_grenze():
    lang = "x" * 400
    items = [(f"r{i}", Path(f"//nas/{lang}/DSC{i:05d}.ARW")) for i in range(100)]
    got = dng.batches(items, 100, max_chars=5000)
    assert len(got) > 1 and sum(len(b) for b in got) == 100
    assert all(sum(len(str(p)) + 3 for _r, p in b) <= 5000 for b in got)
    assert dng.MAX_COMMAND_CHARS < 32767


def test_zwei_gleich_benannte_sidecars_in_verschiedenen_phasen_bleiben_getrennt(tmp_path, cfg):
    root = make_shoot(tmp_path)
    con = db.connect(root)
    index.run(root, con, cfg)
    a = dng.sidecar_path(root, "01 Trauung/DSC00001.ARW")
    b = dng.sidecar_path(root, "02 Feier/DSC00001.ARW")
    assert a != b and a.exists() and b.exists()
    con.close()


def test_befehl_pinnt_die_dng_version_vor_den_dateien(tmp_path, cfg, fake):
    """Ohne -dng1.6 bestimmt die Vorgabe des Converters, wie -lossy komprimiert; ab 1.7 ist das
    JPEG XL, das der Parser nicht liest. Alle Optionen stehen vor den Raws (Adobes Regel)."""
    root = make_shoot(tmp_path, n=3)
    con = db.connect(root)
    index.run(root, con, cfg)
    for call in fake.calls():
        argv = call["argv"]
        erstes = min(argv.index(f) for f in call["files"])
        assert "-dng1.6" in argv and argv.index("-dng1.6") < erstes
        assert all(argv.index(o) < erstes for o in ("-lossy", "-side", "-p2", "-fl", "-mp", "-d"))
    assert "dng=1.6" in dng.fingerprint(cfg, dng.converter_path(cfg))
    con.close()


def test_aenderung_der_dng_version_wandelt_neu(tmp_path, cfg, fake, monkeypatch):
    root = make_shoot(tmp_path, n=3)
    con = db.connect(root)
    index.run(root, con, cfg)
    n = len(fake.calls())
    monkeypatch.setattr(dng, "DNG_VERSION", "1.7")
    assert index.run(root, con, cfg)[0] == 3 and len(fake.calls()) > n
    con.close()


def test_jpeg_xl_im_sidecar_wird_sauber_abgelehnt_und_faellt_zurueck(tmp_path, cfg, fake, monkeypatch):
    from fotocull import raw
    from fake_dng_converter import write_jxl_dng

    probe = tmp_path / "jxl.dng"
    write_jxl_dng(probe)
    info = raw.read(probe)                      # kein Absturz, kein Muell-Preview
    assert info.preview is None

    root = make_shoot(tmp_path, n=3)
    monkeypatch.setenv("FAKE_DNG_JXL", "1")
    con = db.connect(root)
    _t, notes = index.run(root, con, cfg)
    assert any("ohne Preview" in n.reason for n in notes)
    assert {r[0] for r in con.execute("SELECT preview_source FROM image")} == {"embedded"}
    assert all(r[0] for r in con.execute("SELECT preview_sha1 FROM image"))
    con.close()


def test_update_des_converters_wandelt_nichts_neu_versucht_aber_fehler_noch_einmal(
        tmp_path, cfg, fake, monkeypatch):
    root = make_shoot(tmp_path, n=3)
    monkeypatch.setenv("FAKE_DNG_SKIP", "DSC00002")
    con = db.connect(root)
    index.run(root, con, cfg)
    n = len(fake.calls())
    monkeypatch.delenv("FAKE_DNG_SKIP")
    # Der Converter bekommt einen neuen Stand (mtime): Fertiges bleibt, nur der Fehler wird versucht.
    st = fake.path.stat()
    os.utime(fake.path, (st.st_atime, st.st_mtime + 1000))
    total, _notes = index.run(root, con, cfg)
    assert total == 1
    assert [f for c in fake.calls()[n:] for f in c["files"]] == ["DSC00002.ARW"]
    src = dict(con.execute("SELECT filename, preview_source FROM image").fetchall())
    assert set(src.values()) == {"adobe-dng"}
    # DNG-Version oder Seitenlaenge bleiben im Fingerabdruck: die wandeln alles neu.
    cfg["dng"]["side_px"] = 2000
    assert index.run(root, con, cfg)[0] == 3
    con.close()


def test_abbruch_des_converters_vermerkt_keinen_fehler_je_raw(tmp_path, cfg, fake, monkeypatch):
    root = make_shoot(tmp_path, n=3)
    monkeypatch.setenv("FAKE_DNG_SKIP", "DSC00001,DSC00002")      # nichts erzeugt
    items = [(p.relative_to(root).as_posix(), p) for p in sorted(root.rglob("*.ARW"))]
    batches = dng.batches(items, 3)
    multi = {rel for b in batches if len(b) > 1 for rel, _ in b}
    single = {rel for b in batches if len(b) == 1 for rel, _ in b}
    assert multi and single
    con = db.connect(root)
    _total, notes = index.run(root, con, cfg)
    # Mehrere Raws ohne jede Ausgabe: Abbruch, nichts vermerkt. Ein einzelnes Raw: die Datei ist es.
    failed = {r[0] for r in con.execute("SELECT rel_path FROM dng_state WHERE state = 'failed'")}
    assert failed == single and not (failed & multi)
    assert any("Converter-Abbruch" in n.reason for n in notes)
    # Beim naechsten Lauf wird nur das Abgebrochene wieder versucht, das Vermerkte nicht.
    n = len(fake.calls())
    monkeypatch.delenv("FAKE_DNG_SKIP")
    assert index.run(root, con, cfg)[0] == len(multi)
    assert {f for c in fake.calls()[n:] for f in c["files"]} <= {Path(r).name for r in multi}
    con.close()


def test_nicht_lesbares_einzelnes_raw_wird_nicht_bei_jedem_scan_neu_gelesen(tmp_path, cfg, fake, monkeypatch):
    root = make_shoot(tmp_path, n=2)                  # zwei Raws gleichen Namens: zwei Aufrufe mit je einem
    monkeypatch.setenv("FAKE_DNG_SKIP", "DSC00001")
    con = db.connect(root)
    index.run(root, con, cfg)
    assert {r[0] for r in con.execute("SELECT state FROM dng_state")} == {"failed"}
    n = len(fake.calls())
    assert index.run(root, con, cfg)[0] == 0 and len(fake.calls()) == n
    con.close()


def test_volle_platte_ist_ein_abbruch_kein_fehler_je_raw(tmp_path, cfg, fake, monkeypatch):
    root = make_shoot(tmp_path, n=3)
    monkeypatch.setattr(dng, "MIN_FREE", 1 << 60)
    monkeypatch.setenv("FAKE_DNG_SKIP", "DSC00002")             # fehlt: wegen der Platte, nicht der Datei
    con = db.connect(root)
    _t, notes = index.run(root, con, cfg)
    assert con.execute("SELECT COUNT(*) FROM dng_state WHERE state = 'failed'").fetchone()[0] == 0
    assert any("Platte" in n.reason for n in notes)
    con.close()


def test_einzelne_fehler_werden_vermerkt_wenn_der_converter_fuer_andere_lieferte(tmp_path, cfg, fake, monkeypatch):
    root = make_shoot(tmp_path, n=3)
    monkeypatch.setenv("FAKE_DNG_SKIP", "DSC00002")
    con = db.connect(root)
    index.run(root, con, cfg)
    assert [r[0] for r in con.execute("SELECT rel_path FROM dng_state WHERE state = 'failed'")] == [
        "01 Trauung/DSC00002.ARW"]
    con.close()


def test_dng_failed_zaehlt_nur_vorhandene_bilder(tmp_path, cfg, fake, monkeypatch):
    from fotocull import server
    root = make_shoot(tmp_path, n=3)
    monkeypatch.setenv("FAKE_DNG_SKIP", "DSC00002")
    con = db.connect(root)
    index.run(root, con, cfg)
    con.execute("INSERT INTO dng_state (rel_path, state) VALUES ('weg/DSC99999.ARW', 'failed')")
    con.commit()
    con.close()
    s = server.Shoot(root)
    s.on_disk = 3
    assert server.api_shoot(s)["counts"]["dng_failed"] == 1
