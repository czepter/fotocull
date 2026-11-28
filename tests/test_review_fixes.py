"""Regressionstests zur Durchsicht der lokalen Modelle: jeder Test hier haelt einen
Fehler fest, der in der ersten Fassung drin war."""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
import types

import numpy as np
import pytest
from fastapi.testclient import TestClient

from fotocull import backends, cli, cluster, config, db, measure, score, select, server, shortlist, wertung
from fotocull.measure import base, bench, device, embedding, faces
from fotocull.measure.base import Pass

from test_genres import add_image, cfg_for, one_series, unit  # noqa: F401  (Hilfen)
from test_genres import con, client  # noqa: F401  (Fixtures)


# 1 ------------------------------------------------ alte Indizes

def _alter_index(shoot):
    """Ein Index von vor der Messung: ohne measure und embedding."""
    c = db.connect(shoot)
    c.execute("INSERT INTO image (rel_path, filename, preview_sha1) VALUES ('a.ARW', 'a.ARW', 'x')")
    c.execute("DROP TABLE measure")
    c.execute("DROP TABLE embedding")
    c.commit()
    c.close()


def test_alter_index_wird_beim_oeffnen_ohne_create_migriert(shoot):
    _alter_index(shoot)
    c = db.connect(shoot, create=False)
    assert c.execute("SELECT COUNT(*) FROM measure").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM embedding").fetchone()[0] == 0
    c.close()


def test_cli_misst_und_bewertet_einen_alten_index(shoot, capsys):
    _alter_index(shoot)
    assert cli.main(["measure", str(shoot), "--passes", "tonal"]) == 0
    c = db.connect(shoot, create=False)
    c.execute("DROP TABLE measure")
    c.commit()
    c.close()
    # score und select oeffnen ebenfalls mit create=False und lesen measure.
    cli.main(["score", str(shoot), "--backend", "lokal"])
    cli.main(["select", str(shoot), "--genre", "portrait"])      # scheitert fachlich, nicht an der Tabelle
    assert "no such table" not in capsys.readouterr().err


def test_fehlendes_shooting_legt_keinen_zustand_an(tmp_path):
    neu = tmp_path / "gibt-es-nicht"
    neu.mkdir()
    with pytest.raises(FileNotFoundError):
        db.connect(neu, create=False)
    assert not db.state_dir(neu).exists()


# 2 ------------------------------------- tonal allein ist nicht gemessen

def _nur_tonal(con, n=3):
    for i in range(1, n + 1):
        add_image(con, i, contrast=0.1 * i, dynamic_range=0.2 * i)
        con.execute("UPDATE measure SET passes = '{\"tonal\": \"numpy-1\"}' WHERE image_id = ?", (i,))
        one_series(con, [i])
    con.commit()


def test_tonal_allein_gilt_nicht_als_gemessen(con, shoot, monkeypatch):
    _nur_tonal(con)
    assert wertung.model_measured(con) is False
    assert wertung.lokal_reason(con)
    # Ohne Aesthetik gibt es keine Wertung, also keine Wahl nach Kontrast.
    s = wertung.scores(wertung.load_rows(con), "portrait", cfg_for(shoot, "portrait"))
    assert set(s.values()) == {None}
    seen = []
    monkeypatch.setattr(backends, "make", lambda cfg, stage, name, measured=False:
                        (seen.append(measured), pytest.fail("stop"))[1])
    with pytest.raises(BaseException):
        score.run(shoot, con, cfg_for(shoot, "portrait"))
    assert seen == [False]


def test_lokal_wird_ohne_modellmessung_nicht_angeboten(client, shoot):
    c = db.connect(shoot)
    _nur_tonal(c)
    c.close()
    info = client.get("/api/shoot").json()
    assert "lokal" not in info["backends"] and "Lokale Modelle" in info["lokal_reason"]
    c = db.connect(shoot)
    add_image(c, 10, aesthetic=5.0)
    c.commit()
    c.close()
    info = client.get("/api/shoot").json()
    assert "lokal" in info["backends"] and info["lokal_reason"] is None


# 3 ------------------------------- Landschaft: Wahl nach Wertung

def test_landschaft_ordnet_die_serie_nach_wertung_nur_der_vertreter_nach_dynamik(shoot):
    cfg = cfg_for(shoot, "landschaft")
    rows = [{"id": 1, "dynamic_range": 0.9, "clipping": 0.0, "score": 0.1},
            {"id": 2, "dynamic_range": 0.2, "clipping": 0.0, "score": 0.9},
            {"id": 3, "dynamic_range": 0.5, "clipping": 0.0, "score": 0.5}]
    assert cluster.pick_representative(rows, cfg) == 1
    assert shortlist.local_order(rows, cfg) == [2, 3, 1]


def test_portrait_schiebt_geschlossene_augen_ans_ende(shoot):
    cfg = cfg_for(shoot, "portrait")
    rows = [{"id": 1, "score": 0.9, "main_eyes_closed": 1},
            {"id": 2, "score": 0.2, "main_eyes_closed": 0},
            {"id": 3, "score": 0.5, "main_eyes_closed": 0}]
    assert shortlist.local_order(rows, cfg) == [3, 2, 1]


# 4 ------------------------------------------- Schloesser

def test_zweite_messung_im_prozess_bekommt_einen_klaren_fehler(previews):
    shoot, con, ids = previews
    cfg = config.load(shoot)
    cfg["measure"]["passes"] = ["tonal"]
    with measure.exclusive():
        with pytest.raises(measure.Busy, match="läuft schon"):
            measure.run(shoot, con, cfg)
    assert measure.run(shoot, con, cfg)[0] == 4          # danach geht es wieder


def test_text_und_bilddurchgang_rechnen_unter_demselben_schloss(monkeypatch):
    wo = []
    monkeypatch.setattr(embedding, "_acquire", lambda *a, **k: wo.append(embedding._lock._is_owned()) or (_ for _ in ()).throw(RuntimeError("stop")))
    with pytest.raises(RuntimeError):
        embedding.encode_text(["x"], device=device.Device())
    assert wo == [True]


def test_freigeben_wartet_auf_eine_laufende_rechnung():
    embedding._loaded.update(device="cpu", model=object(), processor=object())
    fertig = threading.Event()
    with embedding._lock:
        t = threading.Thread(target=lambda: (embedding.release(), fertig.set()))
        t.start()
        assert not fertig.wait(0.2)                  # blockiert, solange die Rechnung das Schloss hat
        assert embedding._loaded.get("model") is not None
    t.join(2)
    assert fertig.is_set() and not embedding._loaded


# 5 --------------------------------------- InsightFace auf der CPU

def _fake_insightface(monkeypatch):
    seen = {}

    class FA:
        def __init__(self, **kw):
            seen["init"] = kw

        def prepare(self, **kw):
            seen["prepare"] = kw

    app = types.ModuleType("insightface.app")
    app.FaceAnalysis = FA
    pkg = types.ModuleType("insightface")
    pkg.app = app
    monkeypatch.setitem(sys.modules, "insightface", pkg)
    monkeypatch.setitem(sys.modules, "insightface.app", app)
    return seen


def test_gesichter_nutzen_nie_coreml_und_laden_nur_detektor_und_landmarks(tmp_path, monkeypatch):
    seen = _fake_insightface(monkeypatch)
    mac = device.Device(torch="mps", onnx=("CoreMLExecutionProvider", "CPUExecutionProvider"))
    faces.Faces(tmp_path).load(mac)
    assert seen["init"]["providers"] == ["CPUExecutionProvider"]
    assert seen["init"]["allowed_modules"] == ["detection", "landmark_2d_106"]
    assert seen["prepare"]["ctx_id"] == -1
    cuda = device.Device(torch="cuda", onnx=("CUDAExecutionProvider", "CPUExecutionProvider"))
    faces.Faces(tmp_path).load(cuda)
    assert seen["init"]["providers"][0] == "CUDAExecutionProvider" and seen["prepare"]["ctx_id"] == 0
    assert "CoreMLExecutionProvider" not in device.ONNX_ORDER


def test_models_sagt_ehrlich_dass_gesichter_auf_der_cpu_laufen(capsys):
    assert cli.main(["models"]) == 0
    assert "Gesichter (InsightFace) rechnen auf der CPU" in capsys.readouterr().out


def test_spec_und_readme_versprechen_kein_coreml_fuer_gesichter():
    import pathlib
    root = pathlib.Path(__file__).parent.parent
    for f in (root / "README.md", root / "docs/superpowers/specs/2026-11-28-lokale-modelle.md"):
        text = f.read_text("utf-8")
        assert "InsightFace über ONNX Runtime auf CoreML" not in text
        assert "ONNX Runtime, CoreML" not in text
        assert "CPU" in text


# 6 ------------------- Pakete nur der Arbeitsweise zaehlen

def test_fehlendes_paket_einer_fremden_arbeitsweise_blockiert_nicht(client, monkeypatch):
    from fotocull.measure.saliency import Saliency
    monkeypatch.setattr(Pass, "missing", lambda self: [])      # alles da ...
    monkeypatch.setattr(Saliency, "missing", lambda self: ["kornia"])      # ... bis auf eines
    client.post("/api/shoot/genre", json={"genre": "portrait"})
    m = client.get("/api/shoot").json()["measure"]
    assert m["skipped"] == {} and "tonal" in m["runnable"]          # Portrait braucht kein Motiv
    client.post("/api/shoot/genre", json={"genre": "landschaft"})
    m = client.get("/api/shoot").json()["measure"]
    assert m["skipped"] == {"saliency": ["kornia"]}
    assert "tonal" in m["runnable"] and "saliency" not in m["runnable"]


# 7 ---------------------------------------------- Gewichtspruefung

def test_hf_ordner_ohne_gewichte_gilt_nicht_als_geladen(tmp_path):
    snap = tmp_path / "huggingface/hub/models--a--b/snapshots/rev"
    snap.mkdir(parents=True)
    assert base.hf_cached(tmp_path, "a/b", ("config.json", "*.safetensors")) is False
    (snap / "config.json").write_text("{}")
    assert base.hf_cached(tmp_path, "a/b", ("config.json", "*.safetensors")) is False
    (snap / "model.safetensors").write_bytes(b"x")
    assert base.hf_cached(tmp_path, "a/b", ("config.json", "*.safetensors")) is True


def test_saliency_und_embedding_pruefen_die_dateien(tmp_path):
    from fotocull.measure.saliency import Saliency
    (tmp_path / "huggingface/hub/models--ZhengPeng7--BiRefNet_dynamic/snapshots/r").mkdir(parents=True)
    (tmp_path / "huggingface/hub/models--google--siglip2-so400m-patch16-naflex/snapshots/r").mkdir(parents=True)
    assert not Saliency(tmp_path).cached() and not measure.Embedding(tmp_path).cached()
    s = tmp_path / "huggingface/hub/models--ZhengPeng7--BiRefNet_dynamic/snapshots/r"
    for f in ("config.json", "birefnet.py", "model.safetensors"):
        (s / f).write_bytes(b"x")
    assert Saliency(tmp_path).cached()
    e = tmp_path / "huggingface/hub/models--google--siglip2-so400m-patch16-naflex/snapshots/r"
    for f in ("config.json", "model.safetensors", "tokenizer.json"):
        (e / f).write_bytes(b"x")
    assert measure.Embedding(tmp_path).cached()


def test_gesichtsqualitaet_braucht_auch_das_timm_backbone(tmp_path):
    from fotocull.measure.face_iqa import FaceIQA
    p = tmp_path / "torch/pyiqa"
    p.mkdir(parents=True)
    for f in ("topiq_nr_cgfiqa_res50-x.pth", "detection_Resnet50_Final.pth", "parsing_parsenet.pth"):
        (p / f).write_bytes(b"x")
    assert not FaceIQA(tmp_path).cached()
    snap = tmp_path / "huggingface/hub/models--timm--resnet50.a1_in1k/snapshots/r"
    snap.mkdir(parents=True)
    (snap / "model.safetensors").write_bytes(b"x")
    assert FaceIQA(tmp_path).cached()


def test_bench_laedt_nichts_ohne_download(previews):
    shoot, con, ids = previews
    cfg = config.load(shoot)

    class Leer(Pass):
        name, model_id, columns = "aesthetic", "m", ("aesthetic",)
        gelaufen = 0

        def cached(self):
            return False

        def load(self, dev):
            pass

        def run(self, images):
            type(self).gelaufen += 1
            return [{"aesthetic": 1.0}] * len(images)

    out = bench.run(shoot, con, cfg, 2, ["aesthetic"], registry={"aesthetic": Leer})
    assert "--download" in out["passes"][0]["note"] and Leer.gelaufen == 0
    out = bench.run(shoot, con, cfg, 2, ["aesthetic"], registry={"aesthetic": Leer}, allow_download=True)
    assert "ms_per_image" in out["passes"][0]
    assert cli.main(["bench", str(shoot), "--download", "-n", "1", "--passes", "tonal"]) == 0


def test_offline_setzt_die_hub_schalter_und_stellt_sie_zurueck(monkeypatch):
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    with base.offline_guard(True):
        import os
        assert os.environ["HF_HUB_OFFLINE"] == "1" and os.environ["TRANSFORMERS_OFFLINE"] == "1"
    assert "HF_HUB_OFFLINE" not in __import__("os").environ
    with base.offline_guard(False):
        assert "HF_HUB_OFFLINE" not in __import__("os").environ


def test_offline_aus_der_konfiguration_erreicht_die_durchgaenge(tmp_path):
    cfg = config.load()
    cfg["offline"] = True
    assert measure._make(measure.Embedding, tmp_path, cfg)._offline is True
    cfg["offline"] = False
    assert measure._make(measure.Embedding, tmp_path, cfg)._offline is False


# 8 ---------------------------- Neu gruppieren behaelt die Vorauswahl

def test_gruppieren_behaelt_raenge_unveraenderter_serien(con, shoot):
    cfg = cfg_for(shoot, "portrait")
    v = unit(1, 0, 0)
    # Serie A (Bilder 1, 2) und B (3) bleiben; 4 und 5 werden durch den Vektor zusammengefuehrt.
    # Hashes weit auseinander (mehr als 8 Bit), damit nur die Vektoren verbinden.
    add_image(con, 1, sec=0, phash=f"{0:016x}", aesthetic=1.0)
    add_image(con, 2, sec=1, phash=f"{1:016x}", aesthetic=2.0)
    add_image(con, 3, sec=40, phash=f"{2**64 - 1:016x}", aesthetic=3.0)
    add_image(con, 4, sec=50, phash=f"{2**32 - 1:016x}", aesthetic=4.0)
    add_image(con, 5, sec=55, phash=f"{(2**32 - 1) << 32:016x}", aesthetic=5.0)
    con.commit()
    assert cluster.rebuild(con, cfg) is None                # noch nie gruppiert
    cluster.run(con, cfg)
    con.execute("UPDATE cluster_member SET pick_rank = 1")
    con.commit()
    assert con.execute("SELECT COUNT(*) FROM cluster").fetchone()[0] == 4
    for i in (4, 5):                                        # Embeddings kommen nach
        con.execute("INSERT INTO embedding (image_id, model, vector) VALUES (?, ?, ?)",
                    (i, measure.Embedding.model_id, np.asarray(v, np.float16).tobytes()))
    con.commit()
    _, n = cluster.rebuild(con, cfg)
    assert n == 3
    ranks = {r[0]: r[1] for r in con.execute("SELECT image_id, pick_rank FROM cluster_member")}
    assert ranks[1] == ranks[2] == ranks[3] == 1            # unveraenderte Serien
    assert ranks[4] is None and ranks[5] is None            # neu gebildet: wieder an die Vorauswahl


def test_messen_job_gruppiert_neu_wenn_es_serien_gibt(previews, monkeypatch):
    shoot, con, ids = previews
    con.close()

    class Vek(Pass):
        name, model_id, columns, batch = "embedding", measure.Embedding.model_id, (), 4

        def load(self, dev):
            pass

        def run(self, images):
            return [{"vector": unit(1, 0, 0)} for _ in images]

    monkeypatch.setattr(measure, "REGISTRY", {"embedding": Vek})
    s = server.Shoot(shoot)
    s.cfg["measure"]["passes"] = ["embedding"]
    c = s.con()
    for i in ids:
        c.execute("INSERT INTO technical (image_id, sharpness, exposure, clipping, face_count, phash, verdict) "
                  "VALUES (?, 300, 0.5, 0, 0, ?, 'ok')", (i, f"{2 ** (8 * i) - 1:016x}"))
        c.execute("UPDATE image SET captured_at = ? WHERE id = ?", (f"2026-07-12T14:22:{i:02d}", i))
    c.commit()
    cluster.run(c, s.cfg)
    assert c.execute("SELECT COUNT(*) FROM cluster").fetchone()[0] == 4
    c.close()
    job = server.Job(id=1, stage="measure")
    server._run_job(job, s, {})
    assert job.state == "fertig", job.error
    assert job.result["clusters"] == 1                      # gleicher Vektor, wenige Sekunden


# 9 ------------------- Backends nur fuer Stufen, die sie koennen

def test_lokal_und_fastvlm_koennen_weder_vorauswahl_noch_auswahl(shoot):
    cfg = cfg_for(shoot, "hochzeit")
    for name in ("lokal", "fastvlm"):
        for stage in ("shortlist", "select"):
            with pytest.raises(backends.BackendError, match="kann diese Stufe"):
                backends.make(cfg, stage, name)
    assert isinstance(backends.make(cfg, "score", "lokal", True), backends.LokalBackend)


def test_server_lehnt_ein_backend_fuer_die_falsche_stufe_ab(client, shoot):
    P = {"shoot": str(shoot)}
    r = client.put("/api/config", params=P, json={"table": "select", "values": {"backend": "lokal"}, "scope": "shoot"})
    assert r.status_code == 400 and "kann die Stufe select nicht" in r.json()["detail"]
    r = client.put("/api/config", params=P, json={"table": "shortlist", "values": {"backend": "fastvlm"}, "scope": "shoot"})
    assert r.status_code == 400
    r = client.put("/api/config", params=P, json={"table": "score", "values": {"backend": "lokal"}, "scope": "shoot"})
    assert r.status_code == 200
    sb = client.get("/api/config").json()["stage_backends"]
    assert "lokal" in sb["score"] and "lokal" not in sb["select"] and "fastvlm" not in sb["shortlist"]


# 10 --------------------------------------------- transformers

def test_transformers_untergrenze_kennt_dtype():
    import pathlib
    text = (pathlib.Path(__file__).parent.parent / "pyproject.toml").read_text("utf-8")
    assert '"transformers>=4.56"' in text            # ab 4.56 heisst es dtype=


# 11 ------------------------ Regler passen zur geltenden Formel

def test_regler_der_gemessenen_hochzeit_schreiben_in_genre_hochzeit_weights(client, shoot):
    assert client.get("/api/config").json()["formula"] == "klassisch"
    c = db.connect(shoot)
    add_image(c, 1, aesthetic=5.0)
    c.commit()
    c.close()
    antwort = client.get("/api/config", params={"shoot": str(shoot)}).json()
    assert antwort["formula"] == "gemessen"
    assert set(antwort["tables"]["gewichte"]) == {"emotion", "moment", "composition", "messung"}
    r = client.put("/api/config", params={"shoot": str(shoot)},
                   json={"table": "gewichte", "values": {"emotion": 0.5, "messung": 0.1}, "scope": "shoot"})
    assert r.status_code == 200
    assert config.load(shoot)["genre"]["hochzeit"]["weights"]["emotion"] == 0.5
    assert config.read_table(shoot / "fotocull.toml", "genre.hochzeit.weights")["messung"] == 0.1
    # und die Auswahl rechnet damit
    cfg = config.load(shoot)
    row = {"emotion": 10, "moment": 0, "composition": 0, "measure_score": 1.0}
    assert select.total_score(row, cfg, 1.0) == pytest.approx(0.5 * 1.0 + 0.1 * 1.0)
    assert client.put("/api/config", params={"shoot": str(shoot)},
                      json={"table": "gewichte", "values": {"technik": 1}, "scope": "shoot"}).status_code == 400


def test_klassische_regler_gelten_ohne_messung(client, shoot):
    r = client.put("/api/config", params={"shoot": str(shoot)},
                   json={"table": "select", "values": {"weight_emotion": 0.9}, "scope": "shoot"})
    assert r.status_code == 200
    cfg = config.load(shoot)
    assert select.total_score({"emotion": 10, "sharpness": 0}, cfg, 1.0) == pytest.approx(0.9)
