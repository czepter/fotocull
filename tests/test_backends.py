"""Die Zuordnung von Antworten - der Fehler, der still falsch sein kann."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from fotocull import backends
from fotocull.config import load


def test_json_aus_geschwaetziger_antwort():
    text = 'Gerne! Hier das Ergebnis:\n```json\n[{"file":"01.jpg","emotion":9}]\n```\nViel Erfolg.'
    assert backends.extract_json(text) == [{"file": "01.jpg", "emotion": 9}]
    assert backends.extract_json('{"picks": [{"id": "img-3"}]}')["picks"][0]["id"] == "img-3"
    assert backends.extract_json("gar kein JSON") is None


def test_schema_verstoss_wird_verworfen():
    assert backends.normalise({"emotion": 9, "moment": 4, "composition": 7,
                               "role": "detail", "tags": ["ring", "erfunden"]}) == {
        "emotion": 9, "moment": 4, "composition": 7, "role": "detail",
        "tags": ["ring"], "minors": None}
    # Eine erfundene oder fehlende Rolle kostet die Bewertung nicht.
    assert backends.normalise({"emotion": 9, "moment": 4, "composition": 7,
                               "role": "stimmungsbild"})["role"] == "anchor"
    assert backends.normalise({"emotion": 9, "moment": 4, "composition": 7})["role"] == "anchor"
    assert backends.normalise({"emotion": "viel"}) is None
    assert backends.normalise(["kein Objekt"]) is None
    assert backends.normalise({"emotion": 99, "moment": -3, "composition": 5})["emotion"] == 10


def test_minors_bleibt_offen_wenn_das_modell_schweigt():
    """Der Filter darf ein fehlendes Feld nicht als "keine Kinder" lesen -
    sonst laesst eine alte Bewertung stumm alles durch."""
    achsen = {"emotion": 5, "moment": 5, "composition": 5}
    assert backends.normalise(achsen)["minors"] is None
    assert backends.normalise({**achsen, "minors": True})["minors"] is True
    assert backends.normalise({**achsen, "minors": False})["minors"] is False
    # Kleine Modelle schreiben den Wert gern als Wort.
    assert backends.normalise({**achsen, "minors": "true"})["minors"] is True
    assert backends.normalise({**achsen, "minors": "nein"})["minors"] is False


@pytest.fixture(autouse=True)
def _kein_gemerktes_claude():
    """find_claude merkt sich den Fund. Fuer jeden Test neu suchen lassen."""
    backends._claude_cache.clear()
    yield
    backends._claude_cache.clear()


def _fake_claude(tmp_path: Path, result: str) -> Path:
    """Ein `claude`, das eine feste Antwort liefert - so laesst sich die
    Zuordnung pruefen, ohne das Abo zu belasten."""
    binary = tmp_path / "claude"
    envelope = json.dumps({"is_error": False, "result": result,
                           "total_cost_usd": 0.01,
                           "usage": {"input_tokens": 10, "output_tokens": 20,
                                     "cache_creation_input_tokens": 100}})
    # Nur Shell-Builtins: der Test ersetzt PATH komplett, `cat` gibt es dann nicht.
    binary.write_text("#!/bin/sh\nprintf '%s' '" + envelope.replace("'", "") + "'\n")
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)
    return binary


def _items(tmp_path: Path, n: int) -> list[backends.ScoreItem]:
    out = []
    for i in range(n):
        p = tmp_path / f"src{i}.jpg"
        from PIL import Image
        Image.new("RGB", (40, 30), (90, 80, 70)).save(p, format="JPEG")
        out.append(backends.ScoreItem(custom_id=f"img-{i+1}", image_path=p, filename=p.name))
    return out


def test_cli_ordnet_ueber_den_dateinamen_zu_nicht_ueber_die_position(tmp_path, monkeypatch):
    """Antworten in umgekehrter Reihenfolge muessen korrekt landen."""
    answer = json.dumps([
        {"file": "03.jpg", "emotion": 3, "moment": 3, "composition": 3, "tags": []},
        {"file": "01.jpg", "emotion": 1, "moment": 1, "composition": 1, "tags": []},
        {"file": "02.jpg", "emotion": 2, "moment": 2, "composition": 2, "tags": []},
    ])
    binary = _fake_claude(tmp_path, answer)

    cfg = load()
    cfg["score"]["claude_binary"] = str(binary)
    cfg["score"]["cli_batch"] = 3
    cfg["score"]["cli_workers"] = 1
    backend = backends.ClaudeCliBackend(cfg)

    got: dict[str, dict] = {}
    backend.score(_items(tmp_path, 3), lambda r: got.__setitem__(r.custom_id, r.data))
    assert got["img-1"]["emotion"] == 1
    assert got["img-2"]["emotion"] == 2
    assert got["img-3"]["emotion"] == 3


def test_cli_meldet_fehlende_antwort_statt_sie_zu_erfinden(tmp_path, monkeypatch):
    answer = json.dumps([{"file": "01.jpg", "emotion": 1, "moment": 1,
                          "composition": 1, "tags": []}])
    binary = _fake_claude(tmp_path, answer)
    cfg = load()
    cfg["score"]["claude_binary"] = str(binary)
    cfg["score"]["cli_batch"] = 2
    cfg["score"]["cli_workers"] = 1

    replies: list[backends.Reply] = []
    backends.ClaudeCliBackend(cfg).score(_items(tmp_path, 2), replies.append)
    fehler = [r for r in replies if r.error]
    assert len(fehler) == 1 and fehler[0].custom_id == "img-2"


def test_cli_zahlt_nicht_mit_dem_api_schluessel(tmp_path, monkeypatch):
    """Wer das Abo waehlt, soll keine Rechnung bekommen: der Schluessel darf
    nicht in die Umgebung des Unterprozesses."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-darf-nicht-durchkommen")
    binary = tmp_path / "claude"
    binary.write_text(
        "#!/bin/sh\n"
        "printf '{\"is_error\":false,\"result\":\"[]\",\"usage\":{},\"key\":\"%s\"}' \"$ANTHROPIC_API_KEY\"\n"
    )
    binary.chmod(binary.stat().st_mode | stat.S_IEXEC)

    cfg = load()
    cfg["score"]["claude_binary"] = str(binary)
    backend = backends.ClaudeCliBackend(cfg)
    text, envelope = backend._call("egal", tmp_path, "system")
    assert envelope["key"] == "", "ANTHROPIC_API_KEY darf im claude-cli-Backend nicht gesetzt sein"


def test_offline_laesst_jeden_netzaufruf_fehlschlagen():
    cfg = load()
    cfg["offline"] = True
    with pytest.raises(backends.BackendError):
        backends.make(cfg, "score")


def test_auto_nimmt_das_abo_wenn_kein_schluessel_da_ist(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    binary = _fake_claude(tmp_path, "[]")
    cfg = load()
    cfg["score"]["claude_binary"] = str(binary)
    assert backends.make(cfg, "score").name == "claude-cli"


def test_claude_wird_auch_ohne_pfad_in_der_umgebung_gefunden(tmp_path, monkeypatch):
    """Ein Prozess aus dem Finder erbt den PATH der Login-Shell nicht. Ohne
    diese Suche findet das App-Bundle `claude` nie."""
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr(backends, "CLAUDE_ORTE", (str(tmp_path / "claude"),))
    _fake_claude(tmp_path, "[]")
    assert backends.find_claude() == str(tmp_path / "claude")


def test_doppelte_tags_fliegen_raus():
    """Ein kleines Modell wiederholt denselben Tag, bis die Liste voll ist."""
    data = backends.normalise({"emotion": 5, "moment": 5, "composition": 5,
                               "tags": ["speech", "speech", "candid"]})
    assert data["tags"] == ["speech", "candid"]


def _fake_modell(tmp_path: Path, monkeypatch, name: str = "Fake-1.5B") -> None:
    ordner = tmp_path / name
    ordner.mkdir()
    (ordner / "config.json").write_text("{}")
    monkeypatch.setattr(backends, "LOCAL_MODELS", tmp_path)


def test_lokales_modell_laeuft_auch_mit_offline(tmp_path, monkeypatch):
    """--offline meint das Netz. Ein Modell auf diesem Rechner ist kein Netz."""
    pytest.importorskip("mlx_vlm")
    _fake_modell(tmp_path, monkeypatch)
    cfg = load()
    cfg["offline"] = True
    cfg["score"]["local_model"] = "Fake-1.5B"
    assert backends.make(cfg, "score", "fastvlm").name == "fastvlm"


def test_auto_nimmt_das_lokale_modell_nie_von_selbst(tmp_path, monkeypatch):
    """Sonst bewertet ein 1,5-Mrd.-Modell eine Hochzeit, nur weil gerade kein
    Schluessel gesetzt war."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(backends, "find_claude", lambda explicit=None: None)
    _fake_modell(tmp_path, monkeypatch)
    with pytest.raises(backends.BackendError):
        backends.make(load(), "score")


def test_lokales_modell_lehnt_stufe_4_ab(tmp_path, monkeypatch):
    pytest.importorskip("mlx_vlm")
    _fake_modell(tmp_path, monkeypatch)
    cfg = load()
    cfg["score"]["local_model"] = "Fake-1.5B"
    with pytest.raises(backends.BackendError, match="Stufe 3"):
        backends.make(cfg, "select", "fastvlm")


def test_fehlendes_modell_nennt_den_umwandlungsbefehl(tmp_path, monkeypatch):
    pytest.importorskip("mlx_vlm")
    monkeypatch.setattr(backends, "LOCAL_MODELS", tmp_path)
    cfg = load()
    cfg["score"]["local_model"] = "gibt-es-nicht"
    with pytest.raises(backends.BackendError, match="mlx_vlm convert"):
        backends.make(cfg, "score", "fastvlm")
