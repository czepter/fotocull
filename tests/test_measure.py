"""Stufe 1b ohne torch und ohne Gewichte: jeder Durchgang ist eine Attrappe mit
festen Werten. Geprueft wird, was still falsch sein kann."""

from __future__ import annotations

import numpy as np
import pytest

from fotocull import config, db, measure, server
from fotocull.measure import bench, device, faces, weights
from fotocull.measure.base import Pass


class _Fake(Pass):
    """Zaehlt, was man ihr gibt, und liefert feste Werte."""

    calls: list[list[str]] = []
    batch = 2

    def load(self, dev):
        pass

    def run(self, images):
        type(self).calls.append([p.name for p in images])
        return [self.value(p) for p in images]

    def value(self, path):
        raise NotImplementedError


def fake(name, columns, value, model="fake-1", packages=(), batch=2):
    """Eine neue Attrappen-Klasse mit eigenem Aufrufzaehler."""
    return type(f"Fake_{name}", (_Fake,), {
        "name": name, "columns": columns, "value": lambda self, p: value(p),
        "model_id": model, "packages": packages, "calls": [], "batch": batch})


def registry(*classes):
    return {c.name: c for c in classes}


@pytest.fixture
def cfg(previews):
    shoot, _con, _ids = previews
    c = config.load(shoot)
    c["measure"]["passes"] = ["faces", "aesthetic", "embedding"]
    return c


def faces_fake(**kw):
    # Das erste Bild hat kein Gesicht, die anderen eines.
    return fake("faces", ("faces", "face_ratio", "eyes_closed", "eye_sharpness"),
                lambda p: ({"faces": 0, "face_ratio": 0.0, "eyes_closed": 0, "main_eyes_closed": 0, "eye_sharpness": None}
                           if p.stem == first_sha[0] else
                           {"faces": 1, "face_ratio": 0.1, "eyes_closed": 0, "eye_sharpness": 3.0}),
                **kw)


first_sha: list[str] = [""]


def _prime(con):
    first_sha[0] = con.execute(
        "SELECT preview_sha1 FROM image ORDER BY id LIMIT 1").fetchone()[0]


# ---------------------------------------------------------------- Ablauf

def test_durchgang_ohne_paket_faellt_aus_ohne_die_anderen_mitzunehmen(previews, cfg):
    shoot, con, ids = previews
    kaputt = fake("faces", ("faces",), lambda p: {"faces": 1},
                  packages=(("gibt_es_nicht_xyz", "gibt-es-nicht"),))
    gut = fake("aesthetic", ("aesthetic",), lambda p: {"aesthetic": 6.5})

    gemessen, notes = measure.run(shoot, con, cfg, registry=registry(kaputt, gut))

    assert gemessen == 4, "nur die vier Bilder des Durchgangs, der lief"
    assert kaputt.calls == []
    assert len(notes) == 1 and "faces" in notes[0] and "gibt-es-nicht" in notes[0]
    assert "pip install" in notes[0]
    rows = measure.measures(con)
    assert all(r["aesthetic"] == 6.5 and "faces" not in r["passes"] for r in rows.values())


def test_zweiter_lauf_misst_nur_was_fehlt(previews, cfg):
    shoot, con, ids = previews
    a = fake("aesthetic", ("aesthetic",), lambda p: {"aesthetic": 5.0})
    reg = registry(a)
    measure.run(shoot, con, cfg, registry=reg)
    assert sorted(n for call in a.calls for n in call) and len(
        [n for call in a.calls for n in call]) == 4

    a.calls.clear()
    assert measure.run(shoot, con, cfg, registry=reg) == (0, [])
    assert a.calls == []

    # Ein neues Bild und ein neuer Durchgang: nur das Fehlende laeuft.
    con.execute("INSERT INTO image (rel_path, filename, preview_sha1) VALUES ('x', 'x.ARW', 'neu')")
    con.commit()
    cache = db.cache_dir(shoot)
    (cache / "neu.jpg").write_bytes((cache / next(cache.iterdir()).name).read_bytes())
    _prime(con)
    f = faces_fake()
    gemessen, _ = measure.run(shoot, con, cfg, registry=registry(a, f))
    assert [n for call in a.calls for n in call] == ["neu.jpg"]
    assert len([n for call in f.calls for n in call]) == 5
    assert gemessen == 6


def test_keine_gesichter_ist_ein_messwert_und_wird_nicht_wiederholt(previews, cfg):
    shoot, con, ids = previews
    _prime(con)
    f = faces_fake()
    measure.run(shoot, con, cfg, registry=registry(f))
    row = measure.measures(con)[ids[0]]
    assert row["faces"] == 0 and row["faces"] is not None
    assert row["passes"] == {"faces": "fake-1"}

    f.calls.clear()
    measure.run(shoot, con, cfg, registry=registry(f))
    assert f.calls == [], "faces=0 darf nicht als 'fehlt' gelten"


def test_abbruch_nach_einem_durchgang_wirft_ihn_nicht_weg(previews, cfg):
    shoot, con, ids = previews
    _prime(con)
    f = faces_fake()
    a = fake("aesthetic", ("aesthetic",), lambda p: {"aesthetic": 4.0})

    def abbrechen(done, total, current):
        if current.startswith("aesthetic") and done > 4:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        measure.run(shoot, con, cfg, abbrechen, registry=registry(f, a))
    rows = measure.measures(con)
    assert all("faces" in r["passes"] for r in rows.values())
    assert any("aesthetic" in r["passes"] for r in rows.values())

    f.calls.clear()
    a.calls.clear()
    measure.run(shoot, con, cfg, registry=registry(f, a))
    assert f.calls == []
    assert len([n for call in a.calls for n in call]) < 4, "die schon gemessenen bleiben"
    assert all(set(r["passes"]) == {"faces", "aesthetic"} for r in measure.measures(con).values())


def test_ein_kaputtes_bild_kostet_ein_bild_nicht_das_buendel(previews, cfg):
    shoot, con, ids = previews
    schlecht = con.execute("SELECT preview_sha1 FROM image WHERE id = ?", (ids[1],)).fetchone()[0]

    def wert(p):
        if p.stem == schlecht:
            raise ValueError("kein Bild")
        return {"aesthetic": 7.0}

    a = fake("aesthetic", ("aesthetic",), wert)
    gemessen, notes = measure.run(shoot, con, cfg, registry=registry(a))
    assert gemessen == 3
    assert len(notes) == 1 and "IMG_1.ARW" in notes[0] and "kein Bild" in notes[0]
    rows = measure.measures(con)
    assert "aesthetic" not in rows[ids[1]]["passes"] if ids[1] in rows else True
    # Beim naechsten Lauf wird genau dieses Bild nochmal versucht.
    a.calls.clear()
    measure.run(shoot, con, cfg, registry=registry(a))
    assert [n for call in a.calls for n in call] == [schlecht + ".jpg"]


def test_neue_modellfassung_misst_neu(previews, cfg):
    shoot, con, ids = previews
    v1 = fake("aesthetic", ("aesthetic",), lambda p: {"aesthetic": 1.0}, model="m-1")
    v2 = fake("aesthetic", ("aesthetic",), lambda p: {"aesthetic": 9.0}, model="m-2")
    measure.run(shoot, con, cfg, registry=registry(v1))
    gemessen, _ = measure.run(shoot, con, cfg, registry=registry(v2))
    assert gemessen == 4
    assert all(r["aesthetic"] == 9.0 and r["passes"] == {"aesthetic": "m-2"}
               for r in measure.measures(con).values())


def test_bilder_ohne_preview_werden_uebergangen(previews, cfg):
    shoot, con, ids = previews
    con.execute("INSERT INTO image (rel_path, filename) VALUES ('ohne', 'ohne.ARW')")
    con.commit()
    a = fake("aesthetic", ("aesthetic",), lambda p: {"aesthetic": 5.0})
    assert measure.run(shoot, con, cfg, registry=registry(a))[0] == 4


def test_offline_laedt_keine_gewichte_nach(previews, cfg):
    shoot, con, ids = previews
    cfg["offline"] = True
    a = fake("aesthetic", ("aesthetic",), lambda p: {"aesthetic": 5.0})
    a.cached = lambda self: False
    gemessen, notes = measure.run(shoot, con, cfg, registry=registry(a))
    assert gemessen == 0 and "models --download" in notes[0]


def test_ladefehler_ist_eine_anmerkung_kein_absturz(previews, cfg):
    shoot, con, ids = previews
    a = fake("aesthetic", ("aesthetic",), lambda p: {"aesthetic": 5.0})
    b = fake("faces", ("faces",), lambda p: {"faces": 1})

    def laden(self, dev):
        raise OSError("Gewichte nicht erreichbar")

    a.load = laden
    gemessen, notes = measure.run(shoot, con, cfg, registry=registry(a, b))
    assert gemessen == 4
    assert "aesthetic" in notes[0] and "nicht erreichbar" in notes[0]


def test_ohne_pakete_laeuft_nur_das_modelllose_tonal(previews):
    """Die echte Registry, wie ein Rechner ohne das Extra `lokal` sie sieht."""
    shoot, con, ids = previews
    cfg = config.load(shoot)
    cfg["measure"]["passes"] = ["tonal", "faces"]
    absent = lambda self: ["insightface"]                    # noqa: E731
    from fotocull.measure.faces import Faces
    orig = Faces.missing
    Faces.missing = absent
    try:
        gemessen, notes = measure.run(shoot, con, cfg)
    finally:
        Faces.missing = orig
    assert gemessen == 4
    rows = measure.measures(con)
    for r in rows.values():
        assert 0 <= r["dynamic_range"] <= 1 and 0 <= r["contrast"] <= 1
        assert r["passes"] == {"tonal": "numpy-1"}
    assert len(notes) == 1 and "faces" in notes[0]


# ------------------------------------------------------- Arbeitsweisen

def test_durchgaenge_der_arbeitsweise():
    assert "faces" in measure.passes_for("hochzeit")
    assert "composition" not in measure.passes_for("hochzeit")
    assert "faces" not in measure.passes_for("landschaft")
    assert "composition" in measure.passes_for("landschaft")
    assert set(measure.passes_for("portrait")) >= {"faces", "face_iqa", "composition", "embedding"}
    assert "saliency" not in measure.passes_for("portrait")
    assert measure.passes_for("gibt-es-nicht") == measure.passes_for("hochzeit")
    assert measure.passes_for(None) == measure.passes_for("hochzeit")
    # Laufreihenfolge = Reihenfolge der Registry, egal wie die Konfiguration sortiert.
    cfg = {"measure": {"passes": ["embedding", "faces", "unbekannt"]}}
    assert measure.passes_for("landschaft", cfg) == ["faces", "embedding"]


def test_genre_aus_der_konfiguration(previews, cfg):
    shoot, con, ids = previews
    cfg["measure"]["passes"] = []
    cfg["shoot"] = {"genre": "landschaft"}
    gesehen = []
    reg = {n: fake(n, (), lambda p: {}) for n in measure.GENRE_PASSES["landschaft"]
           + ("faces",)}
    for n, c in reg.items():
        c.load = lambda self, dev, n=n: gesehen.append(n)
    measure.run(shoot, con, cfg, registry=reg)
    assert "faces" not in gesehen and "saliency" in gesehen


# ---------------------------------------------------------- Embeddings

def test_embeddings_als_matrix(previews, cfg):
    shoot, con, ids = previews
    rng = np.random.default_rng(1)

    def vec(p):
        v = rng.normal(size=16).astype(np.float32)
        return {"vector": v / np.linalg.norm(v) * 3.0}        # absichtlich nicht normiert

    e = fake("embedding", (), vec, model="siglip-test")
    measure.run(shoot, con, cfg, registry=registry(e))
    got_ids, matrix = measure.embeddings(con, "siglip-test")
    assert got_ids == ids and matrix.shape == (4, 16) and matrix.dtype == np.float32
    np.testing.assert_allclose(np.linalg.norm(matrix, axis=1), 1.0, atol=1e-3)
    # Vektoren eines anderen Modells werden nicht zugemischt.
    assert measure.embeddings(con, "anderes") == ([], pytest.approx(np.zeros((0, 0))))
    assert measure.embeddings(con)[0] == []


def test_embeddings_ohne_vektoren(previews):
    _shoot, con, _ids = previews
    ids, matrix = measure.embeddings(con)
    assert ids == [] and matrix.shape == (0, 0)


# ------------------------------------------------------------- Schema

def test_alter_index_bekommt_die_neuen_tabellen(tmp_path, shoot):
    con = db.connect(shoot)
    con.execute("DROP TABLE measure")
    con.execute("DROP TABLE embedding")
    con.commit()
    con.close()
    con = db.connect(shoot)
    cols = {r["name"] for r in con.execute("PRAGMA table_info(measure)")}
    assert {"faces", "face_ratio", "eyes_closed", "eye_sharpness", "face_iqa",
            "subject_sharpness", "subject_ratio", "aesthetic", "quality",
            "composition", "dynamic_range", "contrast", "passes"} <= cols
    assert {r["name"] for r in con.execute("PRAGMA table_info(embedding)")} == {
        "image_id", "model", "vector"}
    con.close()


# --------------------------------------------------------------- Augen

def _eye(cx, cy, w, h):
    """Sechs Punkte wie InsightFace: aussen, innen, oben, oben2, unten, unten2."""
    return [(cx - w, cy), (cx + w, cy), (cx - w / 2, cy - h), (cx + w / 2, cy - h),
            (cx - w / 2, cy + h), (cx + w / 2, cy + h)]


def _landmarks(h_left, h_right=None, w_left=10, w_right=10):
    lm = np.zeros((106, 2), dtype=np.float32)
    for idx, pts in ((faces.LEFT_EYE, _eye(100, 100, w_left, h_left)),
                     (faces.RIGHT_EYE, _eye(160, 100, w_right, h_left if h_right is None else h_right))):
        for i, pt in zip(idx, pts):
            lm[i] = pt
    return lm


def test_ear_erkennt_geschlossene_augen():
    assert not faces.eyes_closed(_landmarks(h_left=3.5))
    assert faces.eyes_closed(_landmarks(h_left=1.0))


def test_ear_ignoriert_gedrehte_koepfe():
    # Ein Auge auf ein Drittel verkuerzt: das EAR sagt dann nichts ueber Blinzeln.
    assert not faces.eyes_closed(_landmarks(h_left=0.5, w_left=3, w_right=10))


def test_augenschaerfe_ist_helligkeitsunabhaengig():
    lm = _landmarks(h_left=3.5)
    lm[38], lm[92] = (100, 100), (160, 100)
    rng = np.random.default_rng(0)
    gray = rng.integers(0, 255, (200, 300)).astype(np.uint8)
    weich = np.full_like(gray, 128)
    assert faces.eye_sharpness(gray, lm) > faces.eye_sharpness(weich, lm) == 0.0
    assert faces.eye_sharpness(gray, np.zeros((10, 2))) is None


# ------------------------------------------------- Rechenwerk, Gewichte

def test_cpu_wird_erzwungen(monkeypatch):
    monkeypatch.setenv(device.ENV, "cpu")
    d = device.pick()
    assert d.torch == "cpu" and d.onnx == ("CPUExecutionProvider",)
    monkeypatch.setenv(device.ENV, "quatsch")
    with pytest.raises(ValueError):
        device.pick()


def test_gewichte_liegen_unter_dem_zustandsverzeichnis(tmp_path, monkeypatch):
    monkeypatch.delenv(weights.ENV, raising=False)
    assert weights.models_dir() == db.STATE / "models"
    assert weights.models_dir({"measure": {"models_dir": str(tmp_path / "m")}}) == tmp_path / "m"


def test_download_prueft_die_summe_und_laesst_nichts_liegen(tmp_path):
    quelle = tmp_path / "quelle.bin"
    quelle.write_bytes(b"gewichte")
    ziel = tmp_path / "m" / "w.bin"
    ok = weights.sha256_of(quelle)

    with pytest.raises(ValueError, match="Pruefsumme"):
        weights.download(quelle.as_uri(), ziel, "0" * 64)
    assert not ziel.exists() and not list(ziel.parent.glob("*.part"))

    weights.download(quelle.as_uri(), ziel, ok)
    assert ziel.read_bytes() == b"gewichte"


# ----------------------------------------------------------- bench, CLI

def test_bench_misst_je_durchgang_und_schreibt_nichts(previews, cfg):
    shoot, con, ids = previews
    a = fake("aesthetic", ("aesthetic",), lambda p: {"aesthetic": 5.0})
    kaputt = fake("faces", ("faces",), lambda p: {}, packages=(("gibt_es_nicht_xyz", "x"),))
    out = bench.run(shoot, con, cfg, n=3, names=["aesthetic", "faces", "unbekannt"],
                    registry=registry(a, kaputt))
    rows = {r["name"]: r for r in out["passes"]}
    assert rows["aesthetic"]["ms_per_image"] >= 0 and rows["aesthetic"]["images"] == 3
    assert "fehlt" in rows["faces"]["note"] and "unbekannt" in rows["unbekannt"]["note"]
    assert con.execute("SELECT COUNT(*) FROM measure").fetchone()[0] == 0
    # Anlauf (1 Bild) nicht gemessen, aber ausgefuehrt.
    assert sum(len(c) for c in a.calls) == 1 + 3


def test_bench_ohne_previews_sagt_es(tmp_path, shoot):
    con = db.connect(shoot)
    with pytest.raises(ValueError, match="scan"):
        bench.run(shoot, con, config.load(shoot), n=3, names=["tonal"])


def test_cli_models_zeigt_lizenzen_auch_ohne_pakete(capsys):
    from fotocull import cli
    assert cli.main(["models"]) == 0
    out = capsys.readouterr().out
    assert "Rechenwerk" in out and "nur nicht-kommerziell" in out and "Apache-2.0" in out
    for name in measure.REGISTRY:
        assert name in out


def test_cli_models_download_offline_verweigert(capsys):
    from fotocull import cli
    assert cli.main(["--offline", "models", "--download"]) == 1
    assert "offline" in capsys.readouterr().err


def test_cli_bench_und_measure(previews, monkeypatch, capsys):
    from fotocull import cli
    shoot, con, ids = previews
    con.close()
    assert cli.main(["bench", str(shoot), "-n", "2", "--passes", "tonal"]) == 0
    assert "tonal" in capsys.readouterr().out
    assert cli.main(["measure", str(shoot), "--passes", "tonal"]) == 0
    con = db.connect(shoot, create=False)
    assert con.execute("SELECT COUNT(*) FROM measure WHERE dynamic_range IS NOT NULL").fetchone()[0] == 4
    con.close()


# --------------------------------------------------------------- Server

def test_scan_job_misst_vor_dem_clustern_und_ueberspringt_fehlende_pakete(
        previews, monkeypatch):
    shoot, con, ids = previews
    con.close()
    reihenfolge = []
    a = fake("aesthetic", ("aesthetic",), lambda p: {"aesthetic": 5.0})
    kaputt = fake("faces", ("faces",), lambda p: {},
                  packages=(("gibt_es_nicht_xyz", "gibt-es-nicht"),))
    monkeypatch.setattr(measure, "REGISTRY", registry(a, kaputt))
    orig_load = a.load
    a.load = lambda self, dev: (reihenfolge.append("measure"), orig_load(self, dev))
    from fotocull import cluster
    orig = cluster.run
    monkeypatch.setattr(cluster, "run", lambda *x, **k: (reihenfolge.append("cluster"), orig(*x, **k))[1])

    s = server.Shoot(shoot)
    s.cfg["technical"]["faces"] = False
    s.cfg["measure"].update(enabled=True, passes=["faces", "aesthetic"])
    job = server.Job(id=1, stage="scan")
    server._run_job(job, s, {})
    assert job.state == "fertig", job.error
    assert reihenfolge.index("measure") < reihenfolge.index("cluster")
    assert any("faces" in n and "gibt-es-nicht" in n for n in job.notes)
    assert job.result["modelled"] > 0


def test_scan_job_ohne_aktivierung_misst_nicht(previews, monkeypatch):
    shoot, con, ids = previews
    con.close()
    a = fake("aesthetic", ("aesthetic",), lambda p: {"aesthetic": 5.0})
    monkeypatch.setattr(measure, "REGISTRY", registry(a))
    s = server.Shoot(shoot)
    s.cfg["technical"]["faces"] = False
    s.cfg["measure"]["enabled"] = False
    job = server.Job(id=1, stage="scan")
    server._run_job(job, s, {})
    assert a.calls == [] and job.result["modelled"] == 0


def test_measure_job(previews, monkeypatch):
    shoot, con, ids = previews
    con.close()
    a = fake("aesthetic", ("aesthetic",), lambda p: {"aesthetic": 5.0})
    monkeypatch.setattr(measure, "REGISTRY", registry(a))
    s = server.Shoot(shoot)
    s.cfg["measure"]["passes"] = ["aesthetic"]
    job = server.Job(id=2, stage="measure")
    server._run_job(job, s, {})
    assert job.state == "fertig" and job.result == {"modelled": 4}
