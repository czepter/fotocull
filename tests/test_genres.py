"""Arbeitsweisen: Wertung, Serien mit Embeddings, Ampel, Backend `lokal`, Stufe 4.
Keine Modelle: die Messwerte werden direkt in die Tabellen geschrieben."""

from __future__ import annotations

import numpy as np
import pytest
from fastapi.testclient import TestClient

from fotocull import backends, cluster, config, db, measure, score, select, server, shortlist, wertung
from fotocull.measure.base import Pass


# ------------------------------------------------------------- Aufbau

def unit(*v):
    a = np.asarray(v, dtype=np.float32)
    return a / np.linalg.norm(a)


def add_image(con, i, *, t="2026-07-12T14:22:%02d", sec=0, phase="01 Trauung", sharp=500.0,
              exposure=0.5, clipping=0.0, face_count=1, phash=None, **m):
    """Ein Bild mit Technik und Messung. ``m``: Spalten von measure, dazu
    ``vec`` (Embedding) und ``cluster``."""
    vec = m.pop("vec", None)
    con.execute("INSERT INTO image (id, rel_path, filename, phase, captured_at, preview_sha1) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (i, f"IMG_{i}.ARW", f"IMG_{i}.ARW", phase, t % sec, f"sha{i}"))
    con.execute("INSERT INTO technical (image_id, sharpness, exposure, clipping, face_count, "
                "face_quality, phash, verdict) VALUES (?, ?, ?, ?, ?, 0.9, ?, 'ok')",
                (i, sharp, exposure, clipping, face_count, phash or f"{i:016x}"))
    if m:
        cols = ", ".join(m)
        # Wie die Messung selbst: der Durchgang steht in passes, sonst gilt das Bild
        # nicht als von einem Modell gemessen.
        passes = '{"aesthetic": "fake"}' if m.get("aesthetic") is not None else "{}"
        con.execute(f"INSERT INTO measure (image_id, {cols}, passes) VALUES (?, {', '.join('?' * len(m))}, '{passes}')",
                    (i, *m.values()))
    if vec is not None:
        con.execute("INSERT INTO embedding (image_id, model, vector) VALUES (?, ?, ?)",
                    (i, measure.Embedding.model_id, np.asarray(vec, np.float16).tobytes()))


def one_series(con, ids, rep=None, picked=True):
    cur = con.execute("INSERT INTO cluster (representative) VALUES (?)", (rep or ids[0],))
    # Alle sind aus der Vorauswahl (Stufe 2.5) weitergekommen.
    con.executemany("INSERT INTO cluster_member (cluster_id, image_id, pick_rank) VALUES (?, ?, ?)",
                    [(cur.lastrowid, i, n if picked else None)
                     for n, i in enumerate(ids, start=1)])
    return cur.lastrowid


@pytest.fixture
def con(shoot):
    c = db.connect(shoot)
    yield c
    c.close()


def cfg_for(shoot, genre):
    cfg = config.load(shoot)
    cfg["shoot"]["genre"] = genre
    return cfg


# ---------------------------------------------------- Perzentilrang, Gewichte

def test_perzentilrang_haengt_nicht_von_der_skala_ab():
    roh = {1: 3.1, 2: 7.4, 3: 5.0, 4: 9.9}
    a = wertung.percentile_ranks(roh)
    skaliert = wertung.percentile_ranks({k: v * 1000 + 17 for k, v in roh.items()})
    gestaucht = wertung.percentile_ranks({k: float(np.exp(v)) for k, v in roh.items()})
    assert a == skaliert == gestaucht
    assert a[1] == 0.0 and a[4] == 1.0 and a[3] < a[2]


def test_gleiche_werte_teilen_sich_den_rang_und_none_bekommt_keinen():
    r = wertung.percentile_ranks({1: 5.0, 2: 5.0, 3: 1.0, 4: 9.0, 5: None})
    assert r[1] == r[2] == 0.5 and 5 not in r
    assert wertung.percentile_ranks({1: 4.2}) == {1: 0.5}
    assert wertung.percentile_ranks({}) == {}


def test_fehlendes_mass_legt_sein_gewicht_auf_die_uebrigen_um():
    w = {"a": 0.5, "b": 0.3, "c": 0.2}
    assert wertung.weighted({"a": 1.0, "b": 1.0, "c": 1.0}, w) == pytest.approx(1.0)
    # Fehlt c, zaehlen a und b zusammen 1: ein perfektes Bild bleibt perfekt,
    # statt mit 0 fuer c auf 0,8 zu fallen.
    assert wertung.weighted({"a": 1.0, "b": 1.0, "c": None}, w) == pytest.approx(1.0)
    assert wertung.weighted({"a": 1.0, "b": 0.0, "c": None}, w) == pytest.approx(0.5 / 0.8)
    assert wertung.weighted({"a": None, "b": None, "c": None}, w) is None


def test_landschaft_ohne_augen_und_gesicht_wird_nicht_bestraft(con, shoot):
    # Zwei Bilder, gleich in allem; eines hat zusaetzlich ein Motiv gemessen.
    add_image(con, 1, aesthetic=6.0, quality=3.0, composition=3.0, dynamic_range=0.5, contrast=0.4)
    add_image(con, 2, aesthetic=6.0, quality=3.0, composition=3.0, dynamic_range=0.5, contrast=0.4,
              subject_sharpness=100.0)
    add_image(con, 3, aesthetic=2.0, quality=1.0, composition=1.0, dynamic_range=0.1, contrast=0.1,
              subject_sharpness=10.0)
    cfg = cfg_for(shoot, "landschaft")
    s = wertung.scores(wertung.load_rows(con), "landschaft", cfg)
    assert s[1] is not None and s[1] > s[3]
    assert s[2] == pytest.approx(s[1], abs=0.2)


def test_exposure_ok_folgt_den_schwellen_der_ampel():
    cfg = config.load()
    assert wertung.exposure_ok(0.5, 0.0, cfg) == 1.0
    assert wertung.exposure_ok(0.05, 0.0, cfg) < 0.5
    assert wertung.exposure_ok(0.5, 0.5, cfg) < 0.1
    assert wertung.exposure_ok(None, 0.0, cfg) is None


def test_portrait_wertung_nutzt_exposure_aus_der_technik(con, shoot):
    gleich = dict(aesthetic=5.0, eye_sharpness=1.0, face_iqa=0.5, composition=3.0, quality=3.0,
                  contrast=0.4)
    add_image(con, 1, exposure=0.5, **gleich)
    add_image(con, 2, exposure=0.03, **gleich)
    s = wertung.scores(wertung.load_rows(con), "portrait", cfg_for(shoot, "portrait"))
    assert s[1] > s[2]


# ------------------------------------------------------------ Serien

def test_embedding_regel_verbindet_nur_innerhalb_von_scene_seconds():
    v = unit(1, 0, 0)
    rows = [{"id": i, "captured_at": f"2026-07-12T14:22:{sec:02d}", "phash": f"{h:016x}"}
            for i, sec, h in ((1, 0, 0), (2, 10, 2**63 - 1), (3, 45, 2**62 - 1))]
    vec = {1: v, 2: v, 3: v}
    ids = sorted(map(sorted, cluster.group(rows, 3.0, 8, vec, 20.0, 0.93)))
    # 1 und 2: 10 s, gleicher Vektor, aber ganz verschiedener Hash -> nur die neue Regel.
    # 3 ist 35 s spaeter: ausserhalb von scene_seconds, trotz identischem Vektor.
    assert ids == [[1, 2], [3]]
    # Ohne Vektoren rechnet die Stufe wie bisher: drei Einzelbilder.
    assert len(cluster.group(rows, 3.0, 8)) == 3
    # Ein anderer Vektor (Kosinus unter der Schwelle) verbindet nicht.
    vec[2] = unit(0, 1, 0)
    assert len(cluster.group(rows, 3.0, 8, vec, 20.0, 0.93)) == 3


def test_embedding_regel_ersetzt_die_hashregel_nicht():
    rows = [{"id": 1, "captured_at": "2026-07-12T14:22:07", "phash": "ffff0000ffff0000"},
            {"id": 2, "captured_at": "2026-07-12T14:22:08", "phash": "ffff0000ffff0001"}]
    vec = {1: unit(1, 0), 2: unit(0, 1)}
    assert cluster.group(rows, 3.0, 8, vec, 20.0, 0.93) == [[1, 2]]


def test_repraesentant_folgt_der_wertung_wenn_gemessen(shoot):
    cfg = cfg_for(shoot, "portrait")
    members = [{"id": 1, "sharpness": 900.0, "face_quality": 0.9, "face_count": 1, "score": 0.2},
               {"id": 2, "sharpness": 100.0, "face_quality": 0.1, "face_count": 1, "score": 0.8}]
    assert cluster.pick_representative(members, cfg) == 2


def test_landschaft_repraesentant_ist_der_groesste_dynamikumfang_ohne_clipping(shoot):
    cfg = cfg_for(shoot, "landschaft")
    members = [{"id": 1, "dynamic_range": 0.95, "clipping": 0.30, "score": 0.9},   # frisst aus
               {"id": 2, "dynamic_range": 0.80, "clipping": 0.01, "score": 0.1},
               {"id": 3, "dynamic_range": 0.60, "clipping": 0.0, "score": 0.9}]
    assert cluster.pick_representative(members, cfg) == 2
    # Frisst jeder aus, gewinnt der, der am wenigsten ausfrisst.
    allin = [{**m, "clipping": 0.3 + m["id"] / 10} for m in members]
    assert cluster.pick_representative(allin, cfg) == 1


def test_run_nutzt_embeddings_und_wertung(con, shoot):
    cfg = cfg_for(shoot, "portrait")
    v = unit(1, 0, 0)
    add_image(con, 1, sec=0, phash=f"{0:016x}", aesthetic=3.0, vec=v)
    add_image(con, 2, sec=10, phash=f"{2**63 - 1:016x}", aesthetic=8.0, vec=v)
    add_image(con, 3, sec=50, phash=f"{2**62 - 1:016x}", aesthetic=5.0, vec=v)
    con.commit()
    assert cluster.run(con, cfg) == (3, 2)
    reps = sorted(r[0] for r in con.execute("SELECT representative FROM cluster"))
    assert reps == [2, 3]            # Bild 2 hat die bessere Wertung als Bild 1


# ------------------------------------------------------------- Ampel

def test_augen_zu_beim_hauptgesicht_oder_ueber_einem_drittel():
    assert wertung.eyes_closed(1, 1, 1)
    assert wertung.eyes_closed(3, 1, 1)              # Hauptgesicht
    assert wertung.eyes_closed(2, 1, 0)              # 1 von 2 = 50 %
    assert wertung.eyes_closed(6, 3, 0)
    assert not wertung.eyes_closed(3, 1, 0)          # genau ein Drittel ist nicht mehr als ein Drittel
    assert not wertung.eyes_closed(5, 1, 0)
    assert not wertung.eyes_closed(0, 0, 0) and not wertung.eyes_closed(None, None, None)


def test_ampel_sagt_augen_zu_und_in_der_landschaft_nie_kein_gesicht(con, shoot):
    # face_count 0: Apple Vision lief nicht. Was InsightFace sieht, zaehlt.
    add_image(con, 1, face_count=0, faces=1, main_eyes_closed=1, eyes_closed=1)
    add_image(con, 2, face_count=0, faces=4, main_eyes_closed=0, eyes_closed=2)   # 50 % der Gruppe
    add_image(con, 3, face_count=0, faces=3, main_eyes_closed=0, eyes_closed=1)   # genau ein Drittel
    con.commit()
    wertung.refresh(con, cfg_for(shoot, "hochzeit"))
    v = {r[0]: r[1] for r in con.execute("SELECT image_id, verdict FROM technical")}
    assert v == {1: "eyes", 2: "eyes", 3: "ok"}

    add_image(con, 5, face_count=0, faces=0, main_eyes_closed=0, eyes_closed=0)
    con.commit()
    wertung.refresh(con, cfg_for(shoot, "hochzeit"))
    assert con.execute("SELECT verdict FROM technical WHERE image_id = 5").fetchone()[0] == "noface"
    wertung.refresh(con, cfg_for(shoot, "landschaft"))
    assert con.execute("SELECT verdict FROM technical WHERE image_id = 5").fetchone()[0] == "ok"


# ---------------------------------------------------- Stufe 2.5 und lokal

class _Boom:
    """Ein Backend, das nie aufgerufen werden darf."""


def test_vorauswahl_portrait_waehlt_nach_wertung_ohne_modellaufruf(con, shoot, monkeypatch):
    cfg = cfg_for(shoot, "portrait")
    cfg["shortlist"]["max_picks"] = 2
    add_image(con, 1, aesthetic=3.0, main_eyes_closed=0)
    add_image(con, 2, aesthetic=9.0, main_eyes_closed=1)       # beste Wertung, aber Augen zu
    add_image(con, 3, aesthetic=7.0, main_eyes_closed=0)
    add_image(con, 4, aesthetic=5.0, main_eyes_closed=0)
    one_series(con, [1, 2, 3, 4], picked=False)
    con.commit()
    monkeypatch.setattr(backends, "make", lambda *a, **k: pytest.fail("kein Modellaufruf"))
    out = shortlist.run(shoot, con, cfg)
    assert out["backend"] == "lokal"
    ranks = {r[0]: r[1] for r in con.execute(
        "SELECT image_id, pick_rank FROM cluster_member WHERE pick_rank IS NOT NULL")}
    assert ranks == {3: 1, 4: 2}


def test_lokal_ist_kein_netz_und_wird_nie_fuer_hochzeiten_gewaehlt(shoot, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    cfg = cfg_for(shoot, "hochzeit")
    cfg["offline"] = True
    assert isinstance(backends.make(cfg, "score", "lokal", True), backends.LokalBackend)
    cfg["offline"] = False
    assert not isinstance(backends.make(cfg, "score", None, True), backends.LokalBackend)
    for genre in ("portrait", "landschaft"):
        cfg = cfg_for(shoot, genre)
        assert isinstance(backends.make(cfg, "score", None, True), backends.LokalBackend)
        # Ohne Messung gibt es nichts zu lesen: dann die uebliche Wahl.
        assert not isinstance(backends.make(cfg, "score", None, False), backends.LokalBackend)
    assert "lokal" in backends.available(True) and "lokal" not in backends.available(False)


def test_score_lokal_schreibt_bewertungen_unter_offline(con, shoot):
    cfg = cfg_for(shoot, "portrait")
    cfg["offline"] = True
    for i, c in ((1, 1.0), (2, 5.0)):
        add_image(con, i, aesthetic=5.0, composition=c)
        one_series(con, [i])
    con.commit()
    out = score.run(shoot, con, cfg, "lokal")
    assert out["scored"] == 2 and out["backend"] == "lokal" and out["billed"] is False
    rows = {r["image_id"]: dict(r) for r in con.execute("SELECT * FROM score")}
    assert rows[1]["model"] == "measure"
    assert rows[1]["emotion"] is None and rows[1]["moment"] is None
    assert rows[1]["composition"] == 0 and rows[2]["composition"] == 10
    assert score.run(shoot, con, cfg, "lokal")["pending"] == 0


# ------------------------------------------------------------ Stufe 4

def _portrait(con, shoot, bilder):
    """bilder: (id, aesthetic, vec, main_eyes_closed, serie)"""
    series: dict[int, list[int]] = {}
    for i, a, vec, closed, serie in bilder:
        add_image(con, i, aesthetic=a, vec=vec, main_eyes_closed=closed, face_iqa=0.5,
                  eye_sharpness=1.0, quality=3.0, composition=3.0, contrast=0.4)
        series.setdefault(serie, []).append(i)
    for ids in series.values():
        one_series(con, ids)
    con.commit()


def test_mmr_nimmt_von_zwei_fast_gleichen_bildern_nur_eines():
    rows = [{"id": 1, "total": 0.95}, {"id": 2, "total": 0.94}, {"id": 3, "total": 0.60}]
    vec = {1: unit(1, 0, 0), 2: unit(1, 0.01, 0), 3: unit(0, 1, 0)}
    assert select.mmr(rows, vec, 2, 0.7) == [1, 3]
    # Mit lambda 1 zaehlt nur die Wertung: die Dublette kommt mit.
    assert select.mmr(rows, vec, 2, 1.0) == [1, 2]
    # Ein von Hand gesetztes Highlight zaehlt als gewaehlt: seine Szene kommt nicht nochmal.
    assert select.mmr(rows, vec, 1, 0.7, fixed=[2]) == [3]
    # Ohne Vektoren faellt es auf die Wertung zurueck.
    assert select.mmr(rows, {}, 2, 0.7) == [1, 2]


def test_portrait_highlights_per_mmr_ohne_sprachmodell(con, shoot, monkeypatch):
    cfg = cfg_for(shoot, "portrait")
    monkeypatch.setattr(backends, "make", lambda *a, **k: pytest.fail("kein Sprachmodell"))
    a, b = unit(1, 0, 0), unit(0, 1, 0)
    _portrait(con, shoot, [(1, 9.0, a, 0, 1), (2, 8.9, a, 0, 2), (3, 6.0, b, 0, 3), (4, 1.0, b, 0, 4)])
    out = select.run(shoot, con, cfg, highlights=2, full=3)
    hl = {r[0] for r in con.execute("SELECT image_id FROM decision WHERE tier = 'highlight'")}
    assert out["backend"] == "lokal" and len(hl) == 2
    assert 1 in hl and 3 in hl and 2 not in hl            # Dublette von 1 fliegt raus


def test_augen_zu_ist_nie_highlight_und_in_der_vollauswahl_nur_ohne_alternative(con, shoot):
    cfg = cfg_for(shoot, "portrait")
    a = unit(1, 0, 0)
    _portrait(con, shoot, [
        (1, 9.9, a, 1, 1),      # beste Wertung, Augen zu, aber Serie 1 hat ein offenes Bild
        (2, 5.0, unit(0, 1, 0), 0, 1),
        (3, 8.0, unit(0, 0, 1), 1, 2),     # Augen zu, einzige in Serie 2
    ])
    select.run(shoot, con, cfg, highlights=3, full=3)
    tier = {r[0]: r[1] for r in con.execute("SELECT image_id, tier FROM decision")}
    assert tier[1] == "out"                 # offene Alternative in der Serie
    assert tier[3] == "full"                # einzige der Serie: bleibt in der Galerie
    assert tier[2] == "highlight"
    assert tier[3] != "highlight"


def test_menschliche_entscheidung_schlaegt_die_augen_regel(con, shoot):
    cfg = cfg_for(shoot, "portrait")
    _portrait(con, shoot, [(1, 9.9, unit(1, 0, 0), 1, 1), (2, 5.0, unit(0, 1, 0), 0, 1)])
    con.execute("INSERT INTO decision (image_id, tier, source, rank, decided_at) "
                "VALUES (1, 'highlight', 'human', 1, 'x')")
    con.commit()
    select.run(shoot, con, cfg, highlights=2, full=2)
    row = con.execute("SELECT tier, source FROM decision WHERE image_id = 1").fetchone()
    assert (row["tier"], row["source"]) == ("highlight", "human")


def test_hochzeit_nutzt_die_messung_als_vierten_summanden_und_faellt_ohne_sie_zurueck(shoot):
    cfg = cfg_for(shoot, "hochzeit")
    ohne = {"emotion": 8, "moment": 6, "composition": 7, "sharpness": 100.0, "face_quality": 0.8}
    alt = select.total_score(ohne, cfg, 100.0)
    s = cfg["select"]
    assert alt == pytest.approx(s["weight_emotion"] * 0.8 + s["weight_moment"] * 0.6
                                + s["weight_composition"] * 0.7 + s["weight_technical"] * 0.9)
    mit = select.total_score({**ohne, "measure_score": 0.5}, cfg, 100.0)
    assert mit == pytest.approx(0.35 * 0.8 + 0.25 * 0.6 + 0.15 * 0.7 + 0.25 * 0.5)


def test_hochzeit_highlights_gehen_weiter_an_das_modell(con, shoot, monkeypatch):
    cfg = cfg_for(shoot, "hochzeit")
    add_image(con, 1, aesthetic=5.0)
    one_series(con, [1])
    con.execute("INSERT INTO score (image_id, emotion, moment, composition, tags) VALUES (1, 9, 9, 9, '[]')")
    con.commit()
    gerufen = []

    class Fake:
        name = "fake"

        def select(self, table, n, fixed, images):
            gerufen.append(n)
            return [{"id": "img-1"}], backends.RunStats(backend="fake", model="f")

    monkeypatch.setattr(backends, "make", lambda *a, **k: Fake())
    select.run(shoot, con, cfg, highlights=1, full=1)
    assert gerufen == [1]


# --------------------------------------- Menschen ueberleben 1b bis 4

class _Messung(Pass):
    columns = ("aesthetic", "main_eyes_closed", "faces", "eyes_closed", "eye_sharpness",
               "face_iqa", "quality", "composition", "contrast")
    name = "aesthetic"
    model_id = "fake"
    batch = 4

    def load(self, device):
        pass

    def run(self, images):
        return [{"aesthetic": 1.0 + (i * 7) % 9, "main_eyes_closed": int(i % 4 == 0), "faces": 1,
                 "eyes_closed": 0, "eye_sharpness": float(i), "face_iqa": 0.5, "quality": 3.0,
                 "composition": 2.0 + i % 3, "contrast": 0.4}
                for i, _ in enumerate(images)]


@pytest.mark.parametrize("genre", ["portrait", "landschaft"])
def test_menschliche_entscheidung_ueberlebt_den_ganzen_lauf(previews, genre):
    shoot, con, ids = previews
    cfg = cfg_for(shoot, genre)
    cfg["measure"]["passes"] = ["aesthetic"]
    cfg["technical"]["faces"] = False
    con.execute("INSERT INTO decision (image_id, tier, source, rank, decided_at) "
                "VALUES (?, 'out', 'human', NULL, 'x')", (ids[0],))
    con.execute("INSERT INTO decision (image_id, tier, source, rank, decided_at) "
                "VALUES (?, 'highlight', 'human', 1, 'x')", (ids[1],))
    for i in ids:
        con.execute("INSERT INTO technical (image_id, sharpness, exposure, clipping, face_count, phash, verdict) "
                    "VALUES (?, 300, 0.5, 0, 0, ?, 'ok')", (i, f"{i:016x}"))
    con.commit()
    for _ in range(2):                                         # zweimal: auch der Neulauf
        measure.run(shoot, con, cfg, registry={"aesthetic": _Messung})
        cluster.run(con, cfg)
        shortlist.run(shoot, con, cfg)
        score.run(shoot, con, cfg, "lokal")
        select.run(shoot, con, cfg, highlights=2, full=3)
    d = {r["image_id"]: (r["tier"], r["source"]) for r in con.execute("SELECT * FROM decision")}
    assert d[ids[0]] == ("out", "human")
    assert d[ids[1]] == ("highlight", "human")
    assert any(src == "model" for _t, src in d.values())


# ----------------------------------------------------- Server, Suche

@pytest.fixture
def client(shoot, tmp_path, monkeypatch):
    monkeypatch.setattr(server, "RECENT", tmp_path / "recent.json")
    monkeypatch.setattr(server, "OPEN", tmp_path / "open.json")
    server.state.shoots.clear()
    c = TestClient(server.app)
    assert c.post("/api/shoot/open", json={"path": str(shoot)}).status_code == 200
    return c


def _embedded(shoot):
    con = db.connect(shoot)
    add_image(con, 1, aesthetic=5.0, vec=unit(1, 0, 0), main_eyes_closed=0)
    add_image(con, 2, aesthetic=6.0, vec=unit(0.9, 0.1, 0), main_eyes_closed=1)
    add_image(con, 3, aesthetic=7.0, vec=unit(0, 1, 0), main_eyes_closed=0)
    con.commit()
    con.close()


def test_aehnliche_sortiert_nach_kosinus_ohne_das_bild_selbst(client, shoot):
    _embedded(shoot)
    got = client.get("/api/images/1/similar").json()
    assert [t["id"] for t in got] == [2, 3]
    assert got[0]["similarity"] > got[1]["similarity"]
    assert client.get("/api/images/99/similar").status_code == 404


def test_suche_rechnet_den_text_und_sortiert(client, shoot, monkeypatch):
    _embedded(shoot)
    seen = []

    def fake_text(texts, models_dir=None, device=None, offline=False):
        seen.append(texts)
        return np.stack([unit(0, 1, 0)])

    monkeypatch.setattr(measure.embedding, "encode_text", fake_text)
    monkeypatch.setattr(measure.Embedding, "cached", lambda self: True)
    got = client.get("/api/search", params={"q": "Ringtausch"}).json()
    assert seen == [["Ringtausch"]] and got[0]["id"] == 3


def test_suche_und_aehnliche_ohne_vektoren_sagen_warum(client):
    assert client.get("/api/search", params={"q": "x"}).status_code == 409
    assert client.get("/api/images/1/similar").status_code == 409


def test_suche_ohne_gewichte_sagt_wie_man_sie_holt(client, shoot, monkeypatch):
    _embedded(shoot)
    monkeypatch.setattr(measure.Embedding, "cached", lambda self: False)
    r = client.get("/api/search", params={"q": "x"})
    assert r.status_code == 503 and "Lokale Modelle" in r.json()["detail"]


def test_arbeitsweise_wird_pro_shooting_gemerkt(client, shoot):
    assert client.get("/api/shoot").json()["genre_set"] is False
    assert client.post("/api/shoot/genre", json={"genre": "quatsch"}).status_code == 400
    assert client.post("/api/shoot/genre", json={"genre": "portrait"}).status_code == 200
    info = client.get("/api/shoot").json()
    assert info["genre"] == "portrait" and info["genre_set"] is True
    assert "composition" in info["measure"]["passes"]
    assert config.read_table(shoot / "fotocull.toml", "shoot") == {"genre": "portrait"}
    assert config.load(shoot)["shoot"]["genre"] == "portrait"


def test_augen_zu_filter_und_messwerte_im_detail(client, shoot):
    _embedded(shoot)
    got = client.get("/api/images", params={"eyes_closed": "true"}).json()
    assert [t["id"] for t in got] == [2]
    detail = client.get("/api/images/2").json()
    assert detail["aesthetic"] == 6.0 and detail["main_eyes_closed"] == 1
    assert "measure_score" in detail


def test_lokal_steht_in_der_auswahl_wenn_gemessen_wurde(client, shoot):
    assert "lokal" not in client.get("/api/shoot").json()["backends"]
    _embedded(shoot)
    assert "lokal" in client.get("/api/shoot").json()["backends"]
    assert "lokal" in client.get("/api/config").json()["backend_names"]


# ------------------------------------------------------ Konfiguration

def test_measure_enabled_auto_folgt_den_paketen(monkeypatch):
    import importlib.util
    cfg = config.load()
    assert cfg["measure"]["enabled"] == "auto"
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None)
    assert measure.is_enabled(cfg) is False
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: object())
    assert measure.is_enabled(cfg) is True
    cfg["measure"]["enabled"] = False
    assert measure.is_enabled(cfg) is False


def test_gewichte_je_arbeitsweise_stehen_in_der_konfiguration():
    g = config.load()["genre"]
    assert sum(g["hochzeit"]["weights"].values()) == pytest.approx(1.0)
    assert sum(g["hochzeit"]["messung"].values()) == pytest.approx(1.0)
    assert sum(g["portrait"]["weights"].values()) == pytest.approx(1.0)
    assert sum(g["landschaft"]["weights"].values()) == pytest.approx(1.0)
    c = config.load()
    assert c["cluster"]["scene_seconds"] == 20 and c["cluster"]["min_cosine"] == 0.93


def test_fehlende_gewichte_werden_nicht_still_geladen(previews):
    shoot, con, ids = previews
    cfg = config.load(shoot)
    cfg["measure"]["passes"] = ["aesthetic"]

    class Fake(_Messung):
        def cached(self):
            return False

    n, notes = measure.run(shoot, con, cfg, registry={"aesthetic": Fake})
    assert n == 0 and "Gewichte fehlen" in notes[0]
    n, notes = measure.run(shoot, con, cfg, registry={"aesthetic": Fake}, allow_download=True)
    assert n == 4 and notes == []


def test_saliency_aufloesung_ist_teil_der_modellkennung(tmp_path):
    from fotocull.measure.saliency import Saliency
    a, b = Saliency(tmp_path), Saliency(tmp_path, {"saliency_px": 512})
    assert a.model_id == "birefnet-dynamic@1024" and b.model_id == "birefnet-dynamic@512"


def test_alter_index_bekommt_die_neuen_messspalten(tmp_path, shoot):
    con = db.connect(shoot)
    con.execute("DROP TABLE measure")
    con.execute("CREATE TABLE measure (image_id INTEGER PRIMARY KEY, faces INTEGER, passes TEXT)")
    con.commit()
    con.close()
    con = db.connect(shoot)
    cols = {r["name"] for r in con.execute("PRAGMA table_info(measure)")}
    assert {"main_eyes_closed", "score", "score_genre"} <= cols
    con.close()
