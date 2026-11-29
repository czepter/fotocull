"""Der optionale Durchgang vlm_tags: strenges Lesen der Antwort, Vorrang vor dem Zero-Shot,
aus als Vorgabe. Das Modell ist eine Attrappe; die echte Messung steht in test_measure_real."""

from __future__ import annotations

import json

import pytest

from fotocull import config, installer, measure, zeroshot
from fotocull.measure import vlm_tags
from fotocull.measure.base import Pass
from test_genres import add_image, cfg_for, con  # noqa: F401
from test_zeroshot import bild, lege, prompt_set


# ------------------------------------------------------------ Antwort lesen

def test_gueltige_antwort():
    out = vlm_tags.parse_answer('{"tags": ["kiss", "couple"], "role": "anchor", "minors": false}')
    assert json.loads(out["vlm_tags"]) == ["kiss", "couple"]
    assert out["vlm_role"] == "anchor" and out["vlm_minors"] == 0


def test_unbekanntes_faellt_weg_und_wird_nicht_zurechtgebogen():
    out = vlm_tags.parse_answer(
        '{"tags": ["Kiss", "kisss", "wedding", "kiss", "ring", "cake", "hug"], '
        '"role": "bracket", "minors": "yes"}')
    # Gross/klein gilt, ein Tippfehler nicht; keine Dubletten; hoechstens drei.
    assert json.loads(out["vlm_tags"]) == ["kiss", "ring", "cake"]
    assert out["vlm_role"] is None and out["vlm_minors"] is None


def test_prosa_code_zaun_und_denkblock():
    assert vlm_tags.parse_answer("A lovely photo of a couple.") == {
        "vlm_tags": None, "vlm_role": None, "vlm_minors": None}
    assert vlm_tags.parse_answer("{kaputt") == {"vlm_tags": None, "vlm_role": None, "vlm_minors": None}
    fenced = '<think>hm</think>\n```json\n{"tags": ["child"], "role": "detail", "minors": true}\n```'
    out = vlm_tags.parse_answer(fenced)
    assert json.loads(out["vlm_tags"]) == ["child"] and out["vlm_role"] == "detail" and out["vlm_minors"] == 1
    # Kein Objekt, sondern eine Liste: nichts beantwortet.
    assert vlm_tags.parse_answer('["kiss"]')["vlm_tags"] is None


def test_drei_rollen_sind_erlaubt_bracket_ist_keine_antwort():
    for role in ("establisher", "anchor", "detail"):
        assert vlm_tags.parse_answer(f'{{"role": "{role}"}}')["vlm_role"] == role
    assert vlm_tags.parse_answer('{"role": "bracket"}')["vlm_role"] is None


# ------------------------------------------------------------ aus als Vorgabe

def test_der_durchgang_gehoert_zu_keiner_arbeitsweise_und_ist_optional():
    cfg = config.load()
    for genre in ("hochzeit", "portrait", "landschaft"):
        assert "vlm_tags" not in measure.passes_for(genre, cfg)
    assert measure.REGISTRY["vlm_tags"].optional is True
    cfg["measure"]["vlm_tags"] = True
    assert measure.passes_for("hochzeit", cfg)[-1] == "vlm_tags"
    # Der Prompt ist fuer Hochzeiten geschrieben: andere Arbeitsweisen lassen ihn aus.
    assert "vlm_tags" not in measure.passes_for("landschaft", cfg)
    assert "vlm_tags" not in measure.passes_for("portrait", cfg)


def test_installation_nimmt_ihn_nur_auf_ausdruecklichen_wunsch():
    assert "vlm_tags" not in installer.pass_names(None)
    assert installer.pass_names(["vlm_tags"]) == ["vlm_tags"]
    info = {r["name"]: r for r in measure.info(config.load())}
    assert info["vlm_tags"]["optional"] and info["vlm_tags"]["size_mb"] < 6000
    assert info["vlm_tags"]["licence"].startswith("Apache-2.0")


# ------------------------------------------------------------ Messung und Vorrang

ANTWORT = {"tags": ["kiss"], "role": "detail", "minors": True}


class FakeVlm(Pass):
    name = "vlm_tags"
    model_id = "fake-vlm"
    columns = ("vlm_tags", "vlm_role", "vlm_minors")
    optional = True
    batch = 1
    calls: list[str] = []
    answer = ANTWORT

    def load(self, dev):
        pass

    def run(self, images):
        type(self).calls += [p.name for p in images]
        return [vlm_tags.parse_answer(json.dumps(type(self).answer)) for _ in images]


def test_messung_ist_idempotent_und_hat_einen_eigenen_passes_eintrag(previews):
    shoot, con, ids = previews
    FakeVlm.calls = []
    cfg = config.load(shoot)
    cfg["measure"].update(enabled=True, passes=["vlm_tags"])
    cfg["technical"]["faces"] = False
    n, _ = measure.run(shoot, con, cfg, registry={"vlm_tags": FakeVlm}, device=measure.device_mod.Device())
    assert n == 4 and len(FakeVlm.calls) == 4
    row = measure.measures(con)[ids[0]]
    assert row["passes"] == {"vlm_tags": "fake-vlm"}
    assert json.loads(row["vlm_tags"]) == ["kiss"] and row["vlm_role"] == "detail" and row["vlm_minors"] == 1
    n, _ = measure.run(shoot, con, cfg, registry={"vlm_tags": FakeVlm}, device=measure.device_mod.Device())
    assert n == 0 and len(FakeVlm.calls) == 4


def vlm_zeile(con, i, tags, role, minors):
    con.execute("UPDATE measure SET passes = ?, vlm_tags = ?, vlm_role = ?, vlm_minors = ? WHERE image_id = ?",
                ('{"aesthetic": "fake", "vlm_tags": "fake-vlm"}',
                 None if tags is None else json.dumps(tags), role, minors, i))


def test_vlm_tags_und_rolle_gehen_vor_minderjaehrige_werden_verodert(con, shoot):
    cfg = cfg_for(shoot, "hochzeit")
    # Zero-Shot sieht einen Kuss ohne Kind; das Modell sagt Ring, Detail und Kind.
    lege(con, 1, bild("tag:kiss"), faces=2, face_ratio=0.1, aesthetic=5.0)
    # Das Modell hat nichts Gueltiges geantwortet: Zero-Shot gilt weiter.
    lege(con, 2, bild("tag:kiss"), faces=2, face_ratio=0.1, aesthetic=5.0)
    # Zero-Shot sieht ein Kind, das Modell sagt "nein": das ODER laesst das Kind stehen.
    lege(con, 3, bild("child+"), faces=0, face_ratio=0.0, aesthetic=5.0)
    # Ohne den Durchgang: unveraendert.
    lege(con, 4, bild("tag:kiss"), faces=2, face_ratio=0.1, aesthetic=5.0)
    vlm_zeile(con, 1, ["ring"], "detail", 1)
    vlm_zeile(con, 2, None, None, None)
    vlm_zeile(con, 3, [], "establisher", 0)
    con.commit()
    out = zeroshot.analyse(con, cfg, prompt_set())
    assert out[1]["tags"] == ["ring"] and out[1]["role"] == "detail" and out[1]["minors"] is True
    assert out[2]["tags"] == ["kiss"] and out[2]["role"] == "anchor" and out[2]["minors"] is False
    assert out[3]["tags"] == [] and out[3]["role"] == "establisher" and out[3]["minors"] is True
    assert out[4]["tags"] == ["kiss"] and out[4]["role"] == "anchor" and out[4]["minors"] is False


def test_neue_vlm_antwort_macht_die_bewertung_veraltet(con, shoot):
    from fotocull import score

    lege(con, 1, bild("tag:kiss"), faces=1, face_ratio=0.1, aesthetic=5.0)
    con.commit()
    vorher = score.bases(con)[1]
    vlm_zeile(con, 1, ["ring"], "detail", 1)
    con.commit()
    mit = score.bases(con)[1]
    assert mit != vorher
    vlm_zeile(con, 1, ["cake"], "detail", 1)
    assert score.bases(con)[1] != mit


def test_bracket_bleibt_entscheidung_der_regel(con, shoot, monkeypatch):
    cfg = cfg_for(shoot, "hochzeit")
    lege(con, 1, bild("tag:cake"), faces=0, face_ratio=0.0, aesthetic=5.0)
    lege(con, 2, bild("tag:cake"), faces=0, face_ratio=0.0, aesthetic=5.0)
    vlm_zeile(con, 1, ["cake"], "anchor", 0)       # das Modell sagt anchor, die Regel bracket
    vlm_zeile(con, 2, ["cake"], "detail", 0)
    con.commit()
    monkeypatch.setattr(zeroshot, "brackets", lambda *a, **k: {1})
    out = zeroshot.analyse(con, cfg, prompt_set())
    assert out[1]["role"] == "bracket" and out[2]["role"] == "detail"
