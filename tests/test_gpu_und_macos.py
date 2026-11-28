"""NVIDIA-Treiber unter 580 (CPU-torch trotz Karte) und Apple Silicon mit zu altem macOS."""

from __future__ import annotations

import platform
import subprocess
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fotocull import cli, config, installer, measure, runtime, server

ROOT = Path(__file__).resolve().parent.parent


def pretend(monkeypatch, system: str, machine: str, mac: str = "") -> None:
    monkeypatch.setattr(platform, "system", lambda: system)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    monkeypatch.setattr(platform, "mac_ver", lambda: (mac, ("", "", ""), machine))


def smi(monkeypatch, stdout: str | None, code: int = 0):
    """``nvidia-smi`` mit festem Ergebnis; ``None``: nicht vorhanden."""
    runtime._gpu_cache.clear()
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if stdout is None:
            raise FileNotFoundError("nvidia-smi")
        return subprocess.CompletedProcess(cmd, code, stdout, "")

    monkeypatch.setattr(runtime.subprocess, "run", run)
    return calls


# ------------------------------------------------------------------ NVIDIA

def test_karte_und_treiber_werden_gelesen(monkeypatch):
    pretend(monkeypatch, "Linux", "x86_64")
    calls = smi(monkeypatch, "NVIDIA GeForce RTX 3060, 535.183.01\n")
    assert runtime.nvidia_gpu() == {"name": "NVIDIA GeForce RTX 3060", "driver": "535.183.01",
                                    "driver_major": 535}
    assert calls[0][:2] == ["nvidia-smi", "--query-gpu=name,driver_version"]
    for out, code in ((None, 0), ("", 0), ("Fehler", 9), ("keine Karte", 0)):
        smi(monkeypatch, out, code)
        assert runtime.nvidia_gpu() is None, (out, code)


def test_alter_treiber_mit_cpu_torch_bekommt_einen_deutschen_hinweis(monkeypatch):
    pretend(monkeypatch, "Linux", "x86_64")
    smi(monkeypatch, "NVIDIA GeForce RTX 3060, 535.183.01\n")
    note = runtime.gpu_note("cpu")
    assert "RTX 3060" in note and "535.183.01" in note and "580" in note and "Prozessor" in note
    assert runtime.gpu_note(None) == note              # noch nichts gebaut: Vorhersage nach dem Treiber
    assert runtime.gpu_note("cu132") == ""             # CUDA gewaehlt: nichts zu melden


def test_neuer_treiber_oder_keine_karte_kein_hinweis(monkeypatch):
    pretend(monkeypatch, "Linux", "x86_64")
    smi(monkeypatch, "NVIDIA GeForce RTX 5090, 581.15\n")
    assert runtime.gpu_note(None) == "" and runtime.gpu_note("cpu") == ""
    smi(monkeypatch, None)
    assert runtime.gpu_note("cpu") == ""
    pretend(monkeypatch, "Darwin", "arm64", "15.1")
    smi(monkeypatch, "NVIDIA X, 100.1\n")
    assert measure.gpu_note() == ""                    # macOS: nie


def test_api_und_kommandozeile_zeigen_den_hinweis(monkeypatch, capsys):
    pretend(monkeypatch, "Linux", "x86_64")
    smi(monkeypatch, "NVIDIA GeForce GTX 1080, 470.256.02\n")
    monkeypatch.setattr(measure, "mode", lambda: "runtime")
    monkeypatch.setattr(runtime, "state", lambda: {"state": "ready", "torch_backend": "cpu"})
    client = TestClient(server.app)
    models = client.get("/api/models").json()
    assert "GTX 1080" in models["gpu_note"] and "580" in models["gpu_note"]
    # Die Messung selbst aendert das nicht.
    assert models["device"].startswith("Die Modelle rechnen auf dem Prozessor")

    monkeypatch.setattr(measure.device, "pick", lambda: measure.device.Device())
    assert cli.main(["models"]) == 0
    assert "Hinweis:" in capsys.readouterr().out
    from fotocull import mcpserver

    status = mcpserver.t_models_status(mcpserver.Call(1, False, None), {})
    assert "GTX 1080" in status["gpu_note"]


def test_ohne_karte_ist_der_hinweis_leer(monkeypatch):
    pretend(monkeypatch, "Linux", "x86_64")
    smi(monkeypatch, None)
    assert TestClient(server.app).get("/api/models").json()["gpu_note"] == ""


# ------------------------------------------------------------------ macOS

@pytest.mark.parametrize("mac,blocked", [("13.6.1", True), ("14.5", True), ("15.0", False),
                                         ("26.1", False), ("10.16", False), ("", False)])
def test_apple_silicon_unter_macos_15_wird_vorab_abgelehnt(monkeypatch, mac, blocked):
    pretend(monkeypatch, "Darwin", "arm64", mac)
    text = runtime.install_block()
    assert bool(text) is blocked
    if blocked:
        assert f"macOS {mac.rsplit('.', 1)[0] if mac.count('.') > 1 else mac}" in text
        assert "macOS 15" in text and "torch" in text.lower() or "PyTorch" in text


def test_intel_mac_und_andere_systeme_sind_nicht_betroffen(monkeypatch):
    for system, machine, mac in (("Darwin", "x86_64", "13.0"), ("Linux", "x86_64", ""),
                                 ("Windows", "AMD64", "")):
        pretend(monkeypatch, system, machine, mac)
        assert runtime.install_block() == "", system


def test_die_raeder_der_pins_haben_die_gemerkte_mindestversion():
    """Wechseln die Pins, muss die Mindestversion neu gegen PyPI geprueft werden (Python 3.12,
    kleinstes ``macosx_N_0_arm64`` je Paket)."""
    pins = {}
    for line in (ROOT / "fotocull" / "measure" / "requirements-lokal.txt").read_text("utf-8").splitlines():
        if "==" in line and not line.startswith("#"):
            name, _, version = line.partition("==")
            pins[name.strip()] = version.strip()
    for name, (version, _need) in runtime.MAC_ARM_WHEELS.items():
        assert pins[name] == version, f"{name} wurde auf {pins[name]} gesetzt: MAC_ARM_MIN pruefen"
    assert runtime.MAC_ARM_MIN == 15
    # Der Intel-Satz hat seine Mindestversion im Bundle selbst.
    assert '"LSMinimumSystemVersion": "13.0"' in (ROOT / "packaging" / "fotocull.spec").read_text("utf-8")
    assert runtime.MAC_INTEL_MIN == 13


def test_installation_wird_vorab_abgelehnt_nicht_als_aufloesungsfehler(monkeypatch):
    pretend(monkeypatch, "Darwin", "arm64", "14.5")
    monkeypatch.setattr(measure, "mode", lambda: "missing")
    monkeypatch.setattr(runtime, "state", lambda: {"state": "none"})
    started = []
    monkeypatch.setattr(runtime, "ensure_uv", lambda *a, **k: started.append("uv"))
    client = TestClient(server.app)
    models = client.get("/api/models").json()
    assert "macOS 15" in models["platform"]["blocked"]
    reply = client.post("/api/models/install", json={"accept_licence": True})
    assert reply.status_code == 400 and "macOS 15" in reply.json()["detail"]
    assert not started
    # Auch wer den Installer direkt ruft, bekommt den Text (kein uv, kein Netz).
    with pytest.raises(runtime.InstallError, match="macOS 15"):
        installer.run(None, config.load(), lambda e: None, threading.Event())
    with pytest.raises(runtime.InstallError, match="macOS 15"):
        runtime.build(lambda e: None, threading.Event())
    assert not started
    # Auf macOS 15 geht es durch bis zum Bau.
    pretend(monkeypatch, "Darwin", "arm64", "15.2")
    assert client.get("/api/models").json()["platform"]["blocked"] == ""


def test_kommandozeile_nennt_den_grund(monkeypatch, capsys):
    pretend(monkeypatch, "Darwin", "arm64", "13.0")
    monkeypatch.setattr(measure.device, "pick", lambda: measure.device.Device())
    assert cli.main(["models"]) == 0
    assert "macOS 15" in capsys.readouterr().out
