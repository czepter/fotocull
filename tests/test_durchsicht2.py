"""Zweite Durchsicht: veraltete Bewertungen, Auftragswettlauf, Vorschau-URL, Auto-Start."""

from __future__ import annotations

import pathlib
import threading

import numpy as np
import pytest
from fastapi.testclient import TestClient

from fotocull import config, db, measure, prompts, score, server, zeroshot
from test_genres import add_image, cfg_for, con, one_series, unit  # noqa: F401
from test_zeroshot import bild, prompt_set

ROOT = pathlib.Path(__file__).parent.parent


def _bild(con, i, vec, **kw):
    add_image(con, i, vec=vec, **kw)
    one_series(con, [i])


def test_bewertung_ist_veraltet_wenn_modell_oder_grundlage_abweichen(con, shoot, monkeypatch):
    cfg = cfg_for(shoot, "hochzeit")
    _bild(con, 1, bild("emotion+"), faces=1, face_ratio=0.1, min_age=40)
    _bild(con, 2, bild("emotion-"), faces=1, face_ratio=0.1, min_age=40)
    _bild(con, 3, bild("child-"), faces=1, face_ratio=0.1, min_age=40)
    con.commit()
    monkeypatch.setattr(zeroshot, "prompt_set", lambda cfg: prompt_set())
    assert score.run(shoot, con, cfg)["scored"] == 3
    assert score.pending(con) == [], "unveraendert: nichts zu tun"

    # Eine alte Bewertung von Claude (anderes Modell, ohne Grundlage) wird ersetzt.
    con.execute("UPDATE score SET model = 'claude-haiku-4-5', basis = NULL WHERE image_id = 1")
    # Das juengste Alter aendert sich (Nachmessung der Gesichter): die Grundlage ist neu.
    con.execute("UPDATE measure SET min_age = 9 WHERE image_id = 2")
    con.commit()
    assert sorted(r["id"] for r in score.pending(con)) == [1, 2]
    out = score.run(shoot, con, cfg)
    assert out["scored"] == 2
    row = con.execute("SELECT model, minors FROM score WHERE image_id = 2").fetchone()
    assert row["model"] == score.current_model() and row["minors"] == 1
    assert con.execute("SELECT model FROM score WHERE image_id = 1").fetchone()[0] == score.current_model()

    # Ein anderer Bildvektor (neues Arbeitsbild, Nachmessung) macht sie ebenfalls veraltet.
    con.execute("UPDATE embedding SET vector = ? WHERE image_id = 3",
                (np.asarray(bild("emotion+"), np.float16).tobytes(),))
    con.commit()
    assert [r["id"] for r in score.pending(con)] == [3]


def test_neu_bewerten_loescht_nur_die_modellbewertung_nicht_die_menschen(con, shoot, monkeypatch):
    cfg = cfg_for(shoot, "hochzeit")
    _bild(con, 1, bild("emotion+"), faces=1, face_ratio=0.1, min_age=40)
    _bild(con, 2, bild("emotion-"), faces=1, face_ratio=0.1, min_age=40)
    con.execute("INSERT INTO decision (image_id, tier, source, rank, decided_at) "
                "VALUES (1, 'highlight', 'human', 1, 'x')")
    con.commit()
    monkeypatch.setattr(zeroshot, "prompt_set", lambda cfg: prompt_set())
    score.run(shoot, con, cfg)
    con.execute("UPDATE score SET emotion = 1")             # ein Wert, den nur ein Neulauf zurueckholt
    con.commit()
    out = score.run(shoot, con, cfg, rescore=True)
    assert out["scored"] == 2
    assert con.execute("SELECT emotion FROM score WHERE image_id = 1").fetchone()[0] != 1
    assert con.execute("SELECT tier, source FROM decision WHERE image_id = 1").fetchone()[:] == ("highlight", "human")


def test_zwei_gleichzeitige_auftraege_im_selben_shooting_starten_nur_einmal(shoot, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "RECENT", tmp_path / "recent.json")
    monkeypatch.setattr(server, "OPEN", tmp_path / "open.json")
    server.state.shoots.clear()
    server.state.jobs.clear()
    frei = threading.Event()
    gestartet = []
    monkeypatch.setattr(server, "_run_job", lambda job, sh, params: (gestartet.append(job.id), frei.wait(5)))
    client = TestClient(server.app)
    assert client.post("/api/shoot/open", json={"path": str(shoot)}).status_code == 200
    codes = []
    start = threading.Barrier(8)

    def los():
        start.wait()
        codes.append(client.post("/api/jobs", json={"stage": "prepare", "params": {}},
                                 params={"shoot": str(shoot)}).status_code)

    threads = [threading.Thread(target=los) for _ in range(8)]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    frei.set()
    assert sorted(codes) == [200] + [400] * 7, codes
    assert len(server.state.jobs) == 1


def test_oberflaeche_haengt_den_stand_des_bildes_an_die_vorschau_und_wartet_auf_den_benutzer():
    html = (ROOT / "fotocull/static/index.html").read_text("utf-8")
    import re
    previews = re.findall(r"/api/preview/\$\{\w+\.id\}\?w=\d+[^`]*`", html)
    assert previews and all("&v=${" in p and "preview_sha1" in p for p in previews)
    # Kein Auto-Start, solange Uebernehmen oder Zusammenfuehren angeboten wird.
    assert "shoot.orphans" in html and "shoot.nested" in html and "!entscheidung" in html
    assert "Neu bewerten" in html and "Erneut versuchen" in html


def test_shoot_info_zaehlt_gescheiterte_wandlungen_und_zu_bewertende(shoot, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "RECENT", tmp_path / "recent.json")
    monkeypatch.setattr(server, "OPEN", tmp_path / "open.json")
    server.state.shoots.clear()
    c = db.connect(shoot)
    c.execute("INSERT INTO image (rel_path, filename) VALUES ('a.ARW', 'a.ARW')")
    c.execute("INSERT INTO dng_state (rel_path, raw_size, raw_mtime, fingerprint, state) "
              "VALUES ('a.ARW', 1, 1.0, 'x', 'failed'), ('weg.ARW', 1, 1.0, 'x', 'failed')")
    c.commit()
    c.close()
    client = TestClient(server.app)
    info = client.post("/api/shoot/open", json={"path": str(shoot)}).json()
    assert info["counts"]["dng_failed"] == 1 and info["counts"]["to_score"] == 0
