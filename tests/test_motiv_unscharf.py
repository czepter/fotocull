"""Motiv unscharf (Fokus daneben): das Urteil, die Vorauswahl, die Auswahl, der Filter, MCP.

Keine Modelle: die Messwerte stehen direkt in ``measure``. Das Muster des Falls aus der
Praxis: ein Paar, das nicht scharf ist, vor einem scharfen Umfeld. Die globale Schaerfe der
Technik (``technical.sharpness``) und die Perzentile bemerken das nicht.
"""

from __future__ import annotations

import json

import pytest

from fotocull import config, select, shortlist, wertung
from test_genres import add_image, con, client, cfg_for, one_series  # noqa: F401  (Hilfen und Fixtures)
from test_mcpserver import Pipe

# Ein Bild mit Gesicht in normaler Schaerfe, und eins, dessen Motiv und Augen daneben liegen.
SCHARF = dict(faces=2, face_ratio=0.02, subject_sharpness=1200.0, eye_sharpness=40.0,
              aesthetic=6.0, face_iqa=0.5, main_eyes_closed=0)
DANEBEN = dict(SCHARF, subject_sharpness=40.0, eye_sharpness=1.5)


def _shoot(con, n_scharf=12, daneben=(), **kw):
    """``n_scharf`` scharfe Bilder (1..n), dazu die Bilder ab 100 mit ``daneben`` ueberschriebenen Werten."""
    for i in range(1, n_scharf + 1):
        add_image(con, i, sec=i, **{**SCHARF, "subject_sharpness": 1000.0 + 50 * i, **kw})
    for k, werte in enumerate(daneben):
        add_image(con, 100 + k, sec=30 + k, **{**DANEBEN, **werte, **kw})
    con.commit()


def _urteil(con):
    return {r["image_id"]: (r["focus_miss"], r["focus_signal"])
            for r in con.execute("SELECT image_id, focus_miss, focus_signal FROM measure")}


# ------------------------------------------------------------------ das Urteil

def test_motiv_daneben_wird_markiert_scharfe_bilder_nicht(con, shoot):
    _shoot(con, daneben=[{}])
    wertung.refresh(con, cfg_for(shoot, "hochzeit"))
    u = _urteil(con)
    assert u[100][0] == 1 and u[100][1] < 0.15                  # Kennzahl: Anteil am Shooting-Median
    assert all(u[i][0] == 0 for i in range(1, 13))


def test_ohne_gesicht_oder_mit_winzigem_gesicht_kein_urteil(con, shoot):
    _shoot(con, daneben=[dict(faces=0, face_ratio=0.0), dict(face_ratio=0.0004)])
    wertung.refresh(con, cfg_for(shoot, "hochzeit"))
    u = _urteil(con)
    assert u[100] == (None, None) and u[101] == (None, None)      # nicht beurteilbar, nicht "in Ordnung"


def test_zu_wenig_bilder_fuer_den_vergleich_kein_urteil(con, shoot):
    _shoot(con, n_scharf=4, daneben=[{}])
    wertung.refresh(con, cfg_for(shoot, "hochzeit"))
    assert all(v == (None, None) for v in _urteil(con).values())


def test_landschaft_kennt_kein_motiv_unscharf(con, shoot):
    _shoot(con, daneben=[{}])
    wertung.refresh(con, cfg_for(shoot, "landschaft"))
    assert all(v == (None, None) for v in _urteil(con).values())
    wertung.refresh(con, cfg_for(shoot, "portrait"))               # Portrait gilt, wie die Hochzeit
    assert _urteil(con)[100][0] == 1


def test_faellt_die_maske_ins_scharfe_umfeld_haelt_die_augenschaerfe_dagegen(con, shoot):
    """BiRefNet nimmt bei einem unscharfen Paar gern den scharfen Hintergrund als Motiv."""
    _shoot(con, daneben=[dict(subject_sharpness=1500.0, eye_sharpness=0.8)])
    wertung.refresh(con, cfg_for(shoot, "hochzeit"))
    assert _urteil(con)[100][0] == 1


def test_urteil_haengt_am_shooting_nicht_an_einer_festen_zahl(con, shoot):
    """Ein dunkles, rauschfreies Shooting: alle Werte um den Faktor 30 kleiner, dasselbe Urteil."""
    _shoot(con, daneben=[{}])
    con.execute("UPDATE measure SET subject_sharpness = subject_sharpness / 30.0, "
                "eye_sharpness = eye_sharpness / 30.0")
    con.commit()
    wertung.refresh(con, cfg_for(shoot, "hochzeit"))
    u = _urteil(con)
    assert u[100][0] == 1 and all(u[i][0] == 0 for i in range(1, 13))


def test_urteil_wird_mit_jeder_wertung_neu_gerechnet_ohne_neue_messung(con, shoot):
    """Ein Shooting von vorgestern hat die Spalten leer und bekommt das Urteil beim naechsten Lauf."""
    _shoot(con, daneben=[{}])
    assert all(v == (None, None) for v in _urteil(con).values())
    wertung.refresh(con, cfg_for(shoot, "hochzeit"))
    assert _urteil(con)[100][0] == 1


# ------------------------------------------------------------------ Vorauswahl

def test_in_der_serie_kommt_das_unscharfe_motiv_nach_den_scharfen(con, shoot):
    # Das unscharfe Bild (1) hat die besten Augen- und Aesthetikwerte der Serie; ohne das Urteil stuende es vorn.
    cfg = cfg_for(shoot, "hochzeit")
    rows = [dict(id=1, focus_miss=1, eye_sharpness=99.0, face_iqa=0.9, aesthetic=9.0),
            dict(id=2, focus_miss=0, eye_sharpness=10.0, face_iqa=0.3, aesthetic=4.0),
            dict(id=3, focus_miss=0, eye_sharpness=5.0, face_iqa=0.2, aesthetic=3.0)]
    assert shortlist.local_order(rows, cfg) == [2, 3, 1]
    # Wie geschlossene Augen: davor stehen sie nicht, danach bleibt es bei der Burst-Regel.
    rows[0]["focus_miss"] = 0
    assert shortlist.local_order(rows, cfg)[0] == 1


def test_unscharfes_motiv_steht_in_der_vorauswahl_vor_geschlossenen_augen_zuletzt(con, shoot):
    cfg = cfg_for(shoot, "hochzeit")
    rows = [dict(id=1, focus_miss=1, main_eyes_closed=0, eye_sharpness=50.0),
            dict(id=2, focus_miss=0, main_eyes_closed=1, eye_sharpness=50.0),
            dict(id=3, focus_miss=0, main_eyes_closed=0, eye_sharpness=1.0)]
    assert shortlist.local_order(rows, cfg) == [3, 2, 1]


# ------------------------------------------------------------------ Auswahl

def _bewerte(con, ids):
    for n, i in enumerate(ids):
        con.execute("INSERT INTO score (image_id, model, emotion, moment, composition, tags, scored_at) "
                    "VALUES (?, 'test', ?, ?, 7, '[]', '2026-09-01')", (i, 10 - n % 3, 10 - n % 3))


def _tiers(con):
    return {r["image_id"]: (r["tier"], r["source"]) for r in con.execute("SELECT * FROM decision")}


def test_einzelbild_ohne_serie_kommt_nicht_in_die_auswahl(con, shoot):
    """Die Praxis: 'Einzelbild, keine Serie', hohe Emotion, Motiv daneben."""
    _shoot(con, daneben=[{}])
    one_series(con, [100])                                       # eine Serie aus einem Bild
    for i in range(1, 13):
        one_series(con, [i])
    _bewerte(con, [*range(1, 13), 100])
    con.execute("UPDATE score SET emotion = 10, moment = 10 WHERE image_id = 100")   # das beste Bild von allen
    con.commit()
    cfg = cfg_for(shoot, "hochzeit")
    erg = select.run(shoot, con, cfg, highlights=5, full=10)
    d = _tiers(con)
    assert d[100][0] == "out" and erg["focus_missed"] == 1
    assert sum(1 for t, _s in d.values() if t == "highlight") == 5
    assert 100 not in {i for i, (t, _s) in d.items() if t in ("highlight", "full")}


def test_ein_erneuter_lauf_der_auswahl_wirft_das_bild_aus_einer_alten_auswahl(con, shoot):
    """Ein Shooting, das schon ausgewaehlt ist (das Bild war Highlight), ohne neue Messung."""
    _shoot(con, daneben=[{}])
    for i in [*range(1, 13), 100]:
        one_series(con, [i])
    _bewerte(con, [*range(1, 13), 100])
    con.execute("INSERT INTO decision (image_id, tier, source, rank) VALUES (100, 'highlight', 'model', 1)")
    con.commit()
    select.run(shoot, con, cfg_for(shoot, "hochzeit"), highlights=3, full=8)
    assert _tiers(con)[100] == ("out", "model")


def test_entscheidung_von_hand_geht_vor(con, shoot):
    _shoot(con, daneben=[{}, {}])
    for i in [*range(1, 13), 100, 101]:
        one_series(con, [i])
    _bewerte(con, [*range(1, 13), 100, 101])
    con.execute("INSERT INTO decision (image_id, tier, source, rank) VALUES (100, 'highlight', 'human', 1)")
    con.execute("INSERT INTO decision (image_id, tier, source) VALUES (101, 'full', 'human')")
    con.commit()
    select.run(shoot, con, cfg_for(shoot, "hochzeit"), highlights=3, full=8)
    d = _tiers(con)
    assert d[100] == ("highlight", "human") and d[101] == ("full", "human")
    assert sum(1 for t, _s in d.values() if t == "highlight") == 3          # das Hand-Highlight zaehlt dazu


def test_die_serie_waehlt_ein_scharfes_bild_statt_des_unscharfen(con, shoot):
    """Serie aus zwei Bildern: das unscharfe hat den hoeheren Wert und ist der Vertreter."""
    _shoot(con, daneben=[{}])
    add_image(con, 200, sec=40, **SCHARF)
    one_series(con, [100, 200], rep=100)
    for i in range(1, 13):
        one_series(con, [i])
    _bewerte(con, [*range(1, 13), 100, 200])
    select.run(shoot, con, cfg_for(shoot, "hochzeit"), highlights=0, full=12)
    d = _tiers(con)
    assert d[100][0] == "out" and d[200][0] == "full"


def test_unscharf_ohne_arbeitsweise_mit_menschen_gilt_nichts(con, shoot):
    _shoot(con, daneben=[{}])
    for i in [*range(1, 13), 100]:
        one_series(con, [i])
    _bewerte(con, [*range(1, 13), 100])
    erg = select.run(shoot, con, cfg_for(shoot, "landschaft"), highlights=0, full=13)
    assert erg["focus_missed"] == 0 and _tiers(con)[100][0] == "full"


# ------------------------------------------------------------------ Filter, Oberflaeche, MCP

def _ids(client, **params):
    return sorted(r["id"] for r in client.get("/api/images", params=params).json())


def _seed_api(con, shoot):
    _shoot(con, daneben=[{}])
    wertung.refresh(con, cfg_for(shoot, "hochzeit"))


def test_api_filter_motiv_unscharf(client, con, shoot):
    _seed_api(con, shoot)
    assert _ids(client, focus_miss="true") == [100]
    assert _ids(client, focus_miss="false") == list(range(1, 13))
    kachel = client.get("/api/images", params={"focus_miss": "true"}).json()[0]
    assert kachel["focus_miss"] == 1


def test_api_einzelbild_zeigt_urteil_und_kennzahl(client, con, shoot):
    _seed_api(con, shoot)
    d = client.get("/api/images/100").json()
    assert d["focus_miss"] == 1 and 0 < d["focus_signal"] < 0.15
    assert client.get("/api/images/1").json()["focus_miss"] == 0


def test_bewertet_nicht_gewaehlt_bleibt_stimmig(client, con, shoot):
    """Das unscharfe Bild ist bewertet und 'out': es steht in der Legende unter 'bewertet, nicht gewaehlt'."""
    _shoot(con, daneben=[{}])
    for i in [*range(1, 13), 100]:
        one_series(con, [i])
    _bewerte(con, [*range(1, 13), 100])
    con.commit()
    select.run(shoot, con, cfg_for(shoot, "hochzeit"), highlights=2, full=6)
    assert 100 in _ids(client, tier="none", scored="true")
    c = client.get("/api/shoot").json()["counts"]
    assert c["scored"] - c["highlight"] - c["full"] == len(_ids(client, tier="none", scored="true"))


def test_mcp_list_images_und_get_image(client, con, shoot):
    _seed_api(con, shoot)
    con.close()
    schema = {t["name"]: t for t in Pipe().send("tools/list")[0]["result"]["tools"]}["list_images"]
    assert schema["inputSchema"]["properties"]["focus_miss"]["type"] == "boolean"

    def call(name, **args):
        reply, = Pipe().send("tools/call", {"name": name, "arguments": {"shoot": str(shoot), **args}})
        assert not reply["result"]["isError"], reply
        return json.loads(reply["result"]["content"][0]["text"])

    out = call("list_images", focus_miss=True)
    assert out["total"] == 1 and out["images"][0]["id"] == 100 and out["images"][0]["focus_miss"] == 1
    assert call("list_images", focus_miss=False)["total"] == 12
    bild = call("get_image", image_id=100)
    assert bild["focus_miss"] == 1 and bild["focus_signal"] < 0.15


def test_alter_index_bekommt_die_spalten(shoot):
    from fotocull import db
    con = db.connect(shoot)
    con.executescript("DROP TABLE measure; CREATE TABLE measure (image_id INTEGER PRIMARY KEY, faces INTEGER, passes TEXT);")
    con.commit()
    con.close()
    con = db.connect(shoot)
    cols = {r["name"] for r in con.execute("PRAGMA table_info(measure)")}
    assert {"focus_miss", "focus_signal"} <= cols
    con.close()


def test_vertreter_der_serie_ist_nicht_das_unscharfe_motiv():
    from fotocull import cluster
    cfg = config.load()
    mitglieder = [dict(id=1, score=0.9, focus_miss=1), dict(id=2, score=0.4, focus_miss=0),
                  dict(id=3, score=0.5, focus_miss=None)]
    assert cluster.pick_representative(mitglieder, cfg) == 3
    assert cluster.pick_representative(mitglieder[:1], cfg) == 1          # allein bleibt es Vertreter
