"""Plattformen: Intel-Mac, Windows, CUDA. Alles ohne die Hardware, mit vorgetaeuschtem
platform.system()/machine() und ohne Netz."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import pathlib
import platform
import re
import subprocess
import sys
import threading
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from fotocull import app as app_mod
from fotocull import config, installer, measure, runtime, server
from fotocull.measure import remote

ROOT = pathlib.Path(__file__).parent.parent


def pretend(monkeypatch, system: str, machine: str) -> None:
    monkeypatch.setattr(platform, "system", lambda: system)
    monkeypatch.setattr(platform, "machine", lambda: machine)


@pytest.fixture
def rt(monkeypatch):
    monkeypatch.setattr(runtime.shutil, "which", lambda name: None)
    return runtime.runtime_dir()


# --------------------------------------------------------------- uv-Ziel

@pytest.mark.parametrize("system,machine,target", [
    ("Darwin", "arm64", "aarch64-apple-darwin"),
    ("Darwin", "x86_64", "x86_64-apple-darwin"),
    ("Linux", "x86_64", "x86_64-unknown-linux-gnu"),
    ("Windows", "AMD64", "x86_64-pc-windows-msvc"),
    ("Windows", "x86_64", "x86_64-pc-windows-msvc"),
])
def test_uv_ziel_je_plattform(monkeypatch, system, machine, target):
    pretend(monkeypatch, system, machine)
    assert runtime.uv_target() == target and target in runtime.UV_SHA256


def test_windows_auf_arm_hat_kein_geprueftes_uv(monkeypatch):
    pretend(monkeypatch, "Windows", "ARM64")
    assert runtime.uv_target() is None


def _uv_zip(payload: bytes = b"MZ-uv") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("uv.exe", payload)
        z.writestr("uvw.exe", b"MZ-uvw")
        z.writestr("uvx.exe", b"MZ-uvx")
    return buf.getvalue()


class _Resp(io.BytesIO):
    headers: dict = {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_windows_uv_kommt_als_zip_und_wird_als_uv_exe_entpackt(rt, monkeypatch):
    pretend(monkeypatch, "Windows", "AMD64")
    target = "x86_64-pc-windows-msvc"
    data = _uv_zip()
    monkeypatch.setitem(runtime.UV_SHA256, target, hashlib.sha256(data).hexdigest())
    seen = []
    monkeypatch.setattr(runtime.urllib.request, "urlopen",
                        lambda req, timeout=0: (seen.append(req.full_url), _Resp(data))[1])
    uv = runtime.ensure_uv(lambda e: None, threading.Event())
    assert uv == rt / "bin" / "uv.exe" and uv.read_bytes() == b"MZ-uv"
    assert seen == [f"https://github.com/astral-sh/uv/releases/download/{runtime.UV_VERSION}/uv-{target}.zip"]
    assert not list(rt.rglob("*.zip"))                  # das Archiv ist wieder weg
    assert runtime.find_uv() == uv


def test_windows_zip_ohne_uv_exe_wird_abgelehnt(rt, monkeypatch):
    pretend(monkeypatch, "Windows", "AMD64")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("etwas.txt", b"x")
    data = buf.getvalue()
    monkeypatch.setitem(runtime.UV_SHA256, "x86_64-pc-windows-msvc", hashlib.sha256(data).hexdigest())
    monkeypatch.setattr(runtime.urllib.request, "urlopen", lambda req, timeout=0: _Resp(data))
    with pytest.raises(runtime.InstallError, match="Aufbau"):
        runtime.ensure_uv(lambda e: None, threading.Event())


def test_windows_pruefsumme_stimmt_mit_dem_release_ueberein():
    # Die .sha256-Datei des Release-Assets uv-x86_64-pc-windows-msvc.zip (0.13.10).
    assert runtime.UV_VERSION == "0.13.10"
    assert runtime.UV_SHA256["x86_64-pc-windows-msvc"] == (
        "297b3881fe1adfb922becc2c1613202abb41dc83ea5ff43d472aa087ca1f8683")


def test_windows_pfade_und_umgebung(rt, monkeypatch):
    pretend(monkeypatch, "Windows", "AMD64")
    assert runtime.venv_python() == rt / "venv" / "Scripts" / "python.exe"
    monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
    monkeypatch.setenv("USERPROFILE", r"C:\Users\x")
    for env in (runtime.worker_env(), runtime._uv_env()):
        assert env["SYSTEMROOT"] == r"C:\Windows" and env["USERPROFILE"] == r"C:\Users\x"
    assert runtime.worker_env()["PYTHONUTF8"] == "1"
    pretend(monkeypatch, "Linux", "x86_64")
    assert runtime.venv_python() == rt / "venv" / "bin" / "python"
    assert "SYSTEMROOT" not in runtime._uv_env()


def test_prozessgruppe_je_system(monkeypatch):
    pretend(monkeypatch, "Linux", "x86_64")
    assert runtime.group_kwargs() == {"start_new_session": True}
    pretend(monkeypatch, "Windows", "AMD64")
    flags = runtime.group_kwargs()["creationflags"]
    assert flags & 0x200 and flags & 0x08000000          # eigene Gruppe, kein Konsolenfenster


class _Proc:
    pid = 4242

    def __init__(self, dies_after_taskkill: bool = True):
        self.alive = True
        self.dies = dies_after_taskkill
        self.killed = False

    def poll(self):
        return None if self.alive else 0

    def wait(self, timeout=None):
        if self.alive and not self.killed:
            raise subprocess.TimeoutExpired("x", timeout)
        self.alive = False
        return 0

    def kill(self):
        self.killed = True
        self.alive = False

    def terminate(self):
        pytest.fail("unter Windows beendet taskkill den Baum, nicht terminate")


def test_kill_group_unter_windows_ruft_taskkill_fuer_den_baum(monkeypatch):
    pretend(monkeypatch, "Windows", "AMD64")
    proc = _Proc()
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        proc.alive = False
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(runtime.subprocess, "run", fake_run)
    monkeypatch.setattr(runtime.os, "killpg", lambda *a: pytest.fail("kein killpg unter Windows"),
                        raising=False)
    runtime.kill_group(proc)
    assert calls == [["taskkill", "/PID", "4242", "/T", "/F"]] and not proc.killed


def test_kill_group_unter_windows_faellt_auf_kill_zurueck(monkeypatch):
    pretend(monkeypatch, "Windows", "AMD64")
    proc = _Proc()

    def fake_run(cmd, **kw):
        raise FileNotFoundError("taskkill")

    monkeypatch.setattr(runtime.subprocess, "run", fake_run)
    runtime.kill_group(proc)
    assert proc.killed


def test_kill_group_eines_beendeten_prozesses_tut_nichts(monkeypatch):
    pretend(monkeypatch, "Windows", "AMD64")
    proc = _Proc()
    proc.alive = False
    monkeypatch.setattr(runtime.subprocess, "run", lambda *a, **k: pytest.fail("nichts zu beenden"))
    runtime.kill_group(proc)


# ------------------------------------------------- Requirements je Plattform

def test_requirements_dateien_je_plattform(monkeypatch):
    pretend(monkeypatch, "Darwin", "x86_64")
    assert runtime.requirements_path().name == "requirements-lokal-macos-x86_64.txt"
    assert runtime.overrides_path().name == "overrides-lokal-macos-x86_64.txt"
    intel_hash = runtime.requirements_hash()
    for system, machine in (("Darwin", "arm64"), ("Linux", "x86_64"), ("Windows", "AMD64")):
        pretend(monkeypatch, system, machine)
        assert runtime.requirements_path().name == "requirements-lokal.txt"
        assert runtime.overrides_path().name == "overrides-lokal.txt"
        assert runtime.requirements_hash() != intel_hash


def test_der_hash_deckt_die_pins_der_gewaehlten_dateien_ab(monkeypatch, tmp_path):
    pretend(monkeypatch, "Darwin", "x86_64")
    req, over = tmp_path / "requirements-x.txt", tmp_path / "overrides-x.txt"
    monkeypatch.setattr(runtime, "requirements_path", lambda: req)
    monkeypatch.setattr(runtime, "overrides_path", lambda: over)
    req.write_text("# Kopf\npillow==13.0.0\ntorch==2.2.2\n", "utf-8")
    over.write_text("transformers==4.57.6\n", "utf-8")
    base = runtime.requirements_hash()
    # nur Kommentare, Leerzeilen, Leerraum und Zeilenende: gleicher Hash
    req.write_text("# ganz anderer Kopf\n\n  pillow==13.0.0   # Bild\r\n\ntorch==2.2.2\n# Ende\n", "utf-8")
    over.write_text("\n# neu\ntransformers==4.57.6\n\n", "utf-8")
    assert runtime.requirements_hash() == base
    # ein Pin, ein Override oder eine Zeile mehr: anderer Hash
    req.write_text("pillow==13.0.1\ntorch==2.2.2\n", "utf-8")
    changed = runtime.requirements_hash()
    assert changed != base
    req.write_text("pillow==13.0.0\ntorch==2.2.2\n", "utf-8")
    over.write_text("transformers==4.57.7\n", "utf-8")
    assert runtime.requirements_hash() not in (base, changed)
    # dieselben Zeilen in der anderen Datei sind etwas anderes
    req.write_text("transformers==4.57.6\n", "utf-8")
    over.write_text("pillow==13.0.0\ntorch==2.2.2\n", "utf-8")
    assert runtime.requirements_hash() != base


def test_der_hash_der_echten_dateien_aendert_sich_nicht_durch_kommentare():
    """Die ausgelieferten Dateien: ein Kommentar mehr darf keine Aktualisierung ausloesen."""
    lines = runtime._requirement_lines(ROOT / "fotocull/measure/requirements-lokal-macos-x86_64.txt")
    assert lines and all(not ln.startswith("#") for ln in lines)
    assert "torch==2.2.2" in lines and "sentencepiece==0.2.2" in lines


def test_der_intel_satz_ist_gepinnt_und_hat_torch_2_2_mit_numpy_1():
    text = (ROOT / "fotocull/measure/requirements-lokal-macos-x86_64.txt").read_text("utf-8")
    pins = dict(ln.split("==") for ln in text.splitlines() if ln and not ln.startswith("#"))
    assert pins["torch"] == "2.2.2" and pins["torchvision"] == "0.17.2"
    assert pins["numpy"].startswith("1.") and pins["transformers"].startswith("4.")
    over = (ROOT / "fotocull/measure/overrides-lokal-macos-x86_64.txt").read_text("utf-8")
    assert f"transformers=={pins['transformers']}" in over          # pyiqa verlangt >=5
    assert 'opencv-python ; sys_platform == "never"' in over


def test_der_zustand_nennt_das_gemerkte_torch_backend(rt, monkeypatch):
    py = runtime.venv_python()                  # je nach System bin/python oder Scripts/python.exe
    py.parent.mkdir(parents=True)
    py.write_text("")
    runtime.marker_path().write_text(json.dumps({
        "requirements_sha256": runtime.requirements_hash(), "python": "3.12.1",
        "torch": "2.15.0+cu132", "torch_backend": "cu132"}))
    st = runtime.state()
    assert st["state"] == "ready" and st["torch_backend"] == "cu132" and st["torch"] == "2.15.0+cu132"


# --------------------------------------------------------- torch-Backend

@pytest.mark.parametrize("wert,erwartet", [
    ("cpu", "cpu"), ("cu132", "cu132"), (" CU132 ", "cu132"),
    # ohne Treffer in TORCH_BACKENDS: cpu. Die Liste kennt nur, was es fuer die gepinnten Pakete gibt
    # und was uv kennt: cu128 hat kein torch 2.15 im Index, cu134 kennt uv 0.13.10 nicht.
    ("cu128", "cpu"), ("cu134", "cpu"), ("cu999", "cpu"), ("rocm6.3", "cpu"), ("rocm7.0", "cpu"),
    ("xpu", "cpu"), ("auto", "cpu"), ("", "cpu"), (None, "cpu"),
])
def test_nur_die_gepruefte_liste_wird_angenommen(wert, erwartet):
    assert runtime.accept_backend(wert) == erwartet


def test_die_liste_der_backends_ist_klein_und_nennt_cpu_zuerst():
    assert runtime.TORCH_BACKENDS == ("cpu", "cu132")


def _uv_ruft(monkeypatch, stdout: str = "", exc: BaseException | None = None, seen: list | None = None):
    """Ersetzt ``runtime._run`` (der Weg jedes uv-Aufrufs): die Aufloesung liefert ``stdout``
    oder wirft ``exc``; alles andere gelingt still. ``seen`` sammelt (cmd, label, Rest)."""
    def fake(cmd, env, progress, cancel, label, **kw):
        if seen is not None:
            seen.append((cmd, label, kw))
        if cmd[1:3] == ["pip", "compile"]:
            if exc is not None:
                raise exc
            return stdout
        return ""

    monkeypatch.setattr(runtime, "_run", fake)


def _scheitert(tail: str) -> runtime.InstallError:
    err = runtime.InstallError(f"CUDA prüfen ist fehlgeschlagen (Code 2):\n{tail}")
    err.tail = tail
    return err


def _backend(monkeypatch, **kw):
    pretend(monkeypatch, "Linux", "x86_64")
    monkeypatch.delenv(runtime.TORCH_BACKEND_ENV, raising=False)
    return runtime.torch_backend(pathlib.Path("uv"), pathlib.Path("py"), {}, **kw)


@pytest.mark.parametrize("ausgabe,erwartet", [
    ("torch==2.15.0+cu132\ntorchvision==0.29.2+cu132\n", "cu132"),
    ("torch==2.15.0+cpu\n", "cpu"),
])
def test_das_backend_kommt_aus_der_aufloesung_von_uv(monkeypatch, ausgabe, erwartet):
    seen: list = []
    _uv_ruft(monkeypatch, ausgabe, seen=seen)
    assert _backend(monkeypatch) == (erwartet, "")
    cmd, label, kw = seen[0]
    assert cmd[:3] == ["uv", "pip", "compile"] and "--no-deps" in cmd and "--no-build" in cmd
    assert cmd[cmd.index("--torch-backend") + 1] == "auto"
    assert kw["timeout"] == 120 and label == "CUDA prüfen"
    pins = pathlib.Path(cmd[3]).name
    assert pins == "torch-pins.txt" and not (runtime.runtime_dir() / pins).exists()   # aufgeraeumt


def test_die_pins_der_aufloesung_sind_torch_und_torchvision(monkeypatch):
    got = {}

    def fake(cmd, env, progress, cancel, label, **kw):
        got["pins"] = pathlib.Path(cmd[3]).read_text("utf-8")
        return "torch==2.15.0+cpu\n"

    monkeypatch.setattr(runtime, "_run", fake)
    _backend(monkeypatch)
    assert got["pins"].split() == ["torch==2.15.0", "torchvision==0.29.2"]


@pytest.mark.parametrize("seen", ["rocm7.0", "xpu", "cu134", "cu128"])
def test_ein_ungeprueftes_ergebnis_von_uv_wird_cpu_mit_hinweis(monkeypatch, seen):
    _uv_ruft(monkeypatch, f"torch==2.15.0+{seen}\n")
    backend, note = _backend(monkeypatch)
    assert backend == "cpu" and f"uv wählte {seen}" in note and "Prozessor" in note


def test_scheitert_die_aufloesung_steht_es_im_hinweis_samt_ausgabe_von_uv(monkeypatch):
    _uv_ruft(monkeypatch, exc=_scheitert("error: No solution found\nnvidia-smi: Treiber/Bibliothek"))
    backend, note = _backend(monkeypatch)
    assert backend == "cpu"
    assert note.startswith("CUDA-Erkennung fehlgeschlagen, läuft auf dem Prozessor")
    assert "No solution found" in note and "nvidia-smi" in note        # das Ende der Ausgabe

    _uv_ruft(monkeypatch, exc=FileNotFoundError("uv"))                  # uv startet gar nicht
    backend, note = _backend(monkeypatch)
    assert backend == "cpu" and "CUDA-Erkennung fehlgeschlagen" in note and "FileNotFoundError" in note

    _uv_ruft(monkeypatch, "etwas ganz anderes\n")                        # keine torch-Zeile
    backend, note = _backend(monkeypatch)
    assert backend == "cpu" and "CUDA-Erkennung fehlgeschlagen" in note


def test_die_erkennung_meldet_fortschritt_und_ist_abbrechbar(monkeypatch):
    events: list = []
    _uv_ruft(monkeypatch, "torch==2.15.0+cpu\n")
    _backend(monkeypatch, progress=events.append)
    assert events and events[0]["label"] == "CUDA prüfen"
    _uv_ruft(monkeypatch, exc=runtime.Cancelled())
    with pytest.raises(runtime.Cancelled):                              # kein "cpu" nach dem Abbruch
        _backend(monkeypatch, cancel=threading.Event())


# Diese beiden starten echte Prozesse: mit vorgetaeuschtem Windows auf einem POSIX-Rechner
# (creationflags) gehen sie nicht, auf einem echten Windows schon.
echtes_system = pytest.mark.skipif(runtime.is_windows() != (os.name == "nt"),
                                   reason="startet echte Prozesse, das System ist nur vorgetaeuscht")


@echtes_system
def test_run_beendet_ein_haengendes_kommando_nach_der_zeitgrenze():
    hang = [sys.executable, "-c", "import time; time.sleep(60)"]
    t0 = time.monotonic()
    with pytest.raises(runtime.InstallError, match="nicht geantwortet") as exc:
        runtime._run(hang, dict(os.environ), lambda e: None, threading.Event(), "CUDA prüfen", timeout=1)
    assert time.monotonic() - t0 < 20 and exc.value.tail == ""


@echtes_system
def test_run_bricht_ab_und_gibt_das_ende_der_ausgabe_mit(monkeypatch):
    cancel = threading.Event()
    hang = [sys.executable, "-c", "import time; time.sleep(60)"]
    with pytest.raises(runtime.Cancelled):
        runtime._run(hang, dict(os.environ), lambda e: cancel.set(), cancel, "CUDA prüfen", timeout=30)
    fail = [sys.executable, "-c", "import sys; print('boese'); sys.exit(3)"]
    with pytest.raises(runtime.InstallError, match="Code 3") as exc:
        runtime._run(fail, dict(os.environ), lambda e: None, threading.Event(), "CUDA prüfen")
    assert "boese" in exc.value.tail


def test_auf_dem_mac_gibt_es_kein_backend_und_keinen_aufruf(monkeypatch):
    monkeypatch.setattr(runtime, "_run", lambda *a, **k: pytest.fail("kein uv-Aufruf"))
    for machine in ("arm64", "x86_64"):
        pretend(monkeypatch, "Darwin", machine)
        assert runtime.torch_backend(pathlib.Path("uv"), pathlib.Path("py"), {}) == (None, "")


def test_umgebungsvariable_erzwingt_das_backend(monkeypatch):
    pretend(monkeypatch, "Linux", "x86_64")
    monkeypatch.setattr(runtime, "_run", lambda *a, **k: pytest.fail("erzwungen: keine Aufloesung"))
    for wert, erwartet in (("cu132", "cu132"), (" CPU ", "cpu")):
        monkeypatch.setenv(runtime.TORCH_BACKEND_ENV, wert)
        assert runtime.torch_backend(pathlib.Path("uv"), pathlib.Path("py"), {}) == (erwartet, "")


@pytest.mark.parametrize("wert", ["cu128", "cu134", "cu999", "rocm6.4", "xpu", "auto"])
def test_ein_unbekanntes_erzwungenes_backend_ist_ein_deutscher_fehler(monkeypatch, wert):
    pretend(monkeypatch, "Linux", "x86_64")
    monkeypatch.setenv(runtime.TORCH_BACKEND_ENV, wert)
    with pytest.raises(runtime.InstallError, match=r"FOTOCULL_TORCH_BACKEND=.*nicht unterstützt.*cpu, cu132"):
        runtime.torch_backend(pathlib.Path("uv"), pathlib.Path("py"), {})


def test_ein_ungueltiges_erzwungenes_backend_scheitert_vor_dem_download(rt, monkeypatch):
    pretend(monkeypatch, "Windows", "AMD64")
    monkeypatch.setattr(runtime, "free_mb", lambda p: 1e6)
    monkeypatch.setattr(runtime, "ensure_uv", lambda *a: pytest.fail("kein Download vor der Pruefung"))
    monkeypatch.setenv(runtime.TORCH_BACKEND_ENV, "cu134")
    with pytest.raises(runtime.InstallError, match="cu134"):
        runtime.build(lambda e: None, threading.Event())
    assert not runtime.marker_path().exists()


class _Cmds(list):
    """Die Kommandozeilen von ``runtime._run`` und, parallel, ihre Fortschrittstexte."""

    def __init__(self):
        super().__init__()
        self.labels: list[str] = []


def _build(rt, monkeypatch, system, machine, compile_out, py_out="3.12.3\n2.15.0+cu132\n",
           compile_exc=None):
    """runtime.build mit falschem uv: nur die Kommandozeilen sind von Interesse."""
    pretend(monkeypatch, system, machine)
    monkeypatch.delenv(runtime.TORCH_BACKEND_ENV, raising=False)
    monkeypatch.setattr(runtime, "free_mb", lambda p: 1e6)
    monkeypatch.setattr(runtime, "ensure_uv", lambda progress, cancel: pathlib.Path("/x/uv"))
    py = runtime.venv_python()
    py.parent.mkdir(parents=True)
    py.write_text("")
    cmds = _Cmds()

    def fake_run(cmd, env, progress, cancel, label, **kw):
        cmds.append(cmd)
        cmds.labels.append(label)
        if cmd[1:3] == ["pip", "compile"]:
            if compile_exc is not None:
                raise compile_exc
            return compile_out
        return ""

    monkeypatch.setattr(runtime, "_run", fake_run)
    outs = [py_out] if isinstance(py_out, str) else list(py_out)      # je Importtest eine Antwort
    monkeypatch.setattr(runtime.subprocess, "run",              # der Importtest
                        lambda cmd, **kw: subprocess.CompletedProcess(
                            cmd, 0, outs.pop(0) if len(outs) > 1 else outs[0], ""))
    runtime.build(lambda e: None, threading.Event())
    return cmds


def test_cuda_backend_steht_in_jedem_installationsaufruf_und_in_der_markierung(rt, monkeypatch):
    cmds = _build(rt, monkeypatch, "Linux", "x86_64", "torch==2.15.0+cu132\n", "3.12.3\n2.15.0+cu132\n")
    installs = [c for c in cmds if c[1:3] == ["pip", "install"]]
    assert len(installs) == 1, cmds                    # stimmt die Fassung, bleibt es bei einem Aufruf
    assert installs[0][installs[0].index("--torch-backend") + 1] == "cu132"
    assert "-r" in installs[0] and "--override" in installs[0]
    assert "--reinstall-package" not in installs[0]
    marker = json.loads(runtime.marker_path().read_text())
    assert marker["torch_backend"] == "cu132" and marker["torch"] == "2.15.0+cu132"
    assert marker["python"] == "3.12.3"
    assert runtime.state()["torch_backend"] == "cu132"


def test_bleibt_ein_altes_cpu_torch_stehen_wird_es_neu_installiert(rt, monkeypatch):
    """uv haelt ``2.15.0+cpu`` fuer ``torch==2.15.0`` erfuellt ("Checked 1 package"), auch mit
    --torch-backend cu132. Der Importtest meldet die echte Fassung: erst +cpu, nach dem zweiten
    Aufruf +cu132. Die Markierung nennt, was installiert ist."""
    cmds = _build(rt, monkeypatch, "Linux", "x86_64", "torch==2.15.0+cu132\n",
                  ["3.12.3\n2.15.0+cpu\n", "3.12.3\n2.15.0+cu132\n"])
    installs = [c for c in cmds if c[1:3] == ["pip", "install"]]
    assert len(installs) == 2
    assert "--reinstall-package" not in installs[0]
    second = installs[1]
    assert [second[i + 1] for i, a in enumerate(second) if a == "--reinstall-package"] == ["torch", "torchvision"]
    assert second[second.index("--torch-backend") + 1] == "cu132"
    assert "-r" in second and "--no-build" in second
    assert any("umstellen" in lb for lb in cmds.labels)
    marker = json.loads(runtime.marker_path().read_text())
    assert marker["torch_backend"] == "cu132" and marker["torch"] == "2.15.0+cu132"
    assert marker["torch_backend_note"] == ""


def test_die_markierung_nennt_das_installierte_backend_nicht_das_verlangte(rt, monkeypatch):
    """Auch nach der Neuinstallation noch +cpu (etwa, weil der Index nichts anderes hergab): die
    Markierung sagt cpu, damit die Oberflaeche nicht NVIDIA CUDA verspricht; der Hinweis erklaert."""
    _build(rt, monkeypatch, "Linux", "x86_64", "torch==2.15.0+cu132\n", "3.12.3\n2.15.0+cpu\n")
    marker = json.loads(runtime.marker_path().read_text())
    assert marker["torch_backend"] == "cpu" and marker["torch"] == "2.15.0+cpu"
    assert "Angefordert war cu132" in marker["torch_backend_note"]
    assert "2.15.0+cpu" in marker["torch_backend_note"]
    st = runtime.state()
    assert st["torch_backend"] == "cpu" and "Angefordert" in st["torch_backend_note"]
    monkeypatch.setattr(measure, "mode", lambda: "runtime")
    assert measure.device_words() == "Die Modelle rechnen auf dem Prozessor."        # nicht NVIDIA


def test_verlangt_cpu_und_steht_cuda_da_wird_auch_umgestellt(rt, monkeypatch):
    cmds = _build(rt, monkeypatch, "Windows", "AMD64", "torch==2.15.0+cpu\n",
                  ["3.12.3\n2.15.0+cu132\n", "3.12.3\n2.15.0+cpu\n"])
    installs = [c for c in cmds if c[1:3] == ["pip", "install"]]
    assert len(installs) == 2 and "--reinstall-package" in installs[1]
    assert installs[1][installs[1].index("--torch-backend") + 1] == "cpu"
    assert json.loads(runtime.marker_path().read_text())["torch_backend"] == "cpu"


def test_der_mac_prueft_das_backend_nicht(rt, monkeypatch):
    """PyPI-torch ohne lokalen Zusatz: kein --torch-backend, also nichts anzugleichen."""
    cmds = _build(rt, monkeypatch, "Darwin", "arm64", "", "3.12.3\n2.15.0\n")
    assert len([c for c in cmds if c[1:3] == ["pip", "install"]]) == 1
    assert json.loads(runtime.marker_path().read_text())["torch_backend"] == "pypi"


@pytest.mark.parametrize("version,erwartet", [
    ("2.15.0+cu132", "cu132"), ("2.15.0+cpu", "cpu"), ("2.15.0+CU132", "cu132"),
    ("2.15.0+rocm7.0", "rocm7.0"), ("2.2.2", "pypi"), ("2.15.0", "pypi"),
])
def test_das_installierte_backend_kommt_aus_dem_lokalen_zusatz(version, erwartet):
    assert runtime.installed_backend(version) == erwartet


def test_ohne_gpu_wird_cpu_gebaut_auch_unter_windows(rt, monkeypatch):
    cmds = _build(rt, monkeypatch, "Windows", "AMD64", "torch==2.15.0+cpu\n", "3.12.3\n2.15.0+cpu\n")
    for cmd in (c for c in cmds if c[1:3] == ["pip", "install"]):
        assert cmd[cmd.index("--torch-backend") + 1] == "cpu"
    assert json.loads(runtime.marker_path().read_text())["torch_backend"] == "cpu"


def test_scheitert_die_cuda_erkennung_steht_es_in_markierung_zustand_und_oberflaeche(rt, monkeypatch):
    cmds = _build(rt, monkeypatch, "Linux", "x86_64", "", "3.12.3\n2.15.0+cpu\n",
                  compile_exc=_scheitert("error: nvidia-smi hat sich aufgehaengt"))
    installs = [c for c in cmds if c[1:3] == ["pip", "install"]]
    assert installs and all(c[c.index("--torch-backend") + 1] == "cpu" for c in installs)
    assert any("CUDA-Erkennung fehlgeschlagen, läuft auf dem Prozessor" in lb for lb in cmds.labels)
    marker = json.loads(runtime.marker_path().read_text())
    assert marker["torch_backend"] == "cpu"
    assert marker["torch_backend_note"].startswith("CUDA-Erkennung fehlgeschlagen, läuft auf dem Prozessor")
    assert "nvidia-smi hat sich aufgehaengt" in marker["torch_backend_note"]     # die Ausgabe von uv
    assert runtime.state()["torch_backend_note"] == marker["torch_backend_note"]
    models = TestClient(server.app).get("/api/models").json()
    assert "CUDA-Erkennung fehlgeschlagen" in models["runtime"]["torch_backend_note"]
    index = (ROOT / "fotocull/static/index.html").read_text("utf-8")
    assert "m.runtime.torch_backend_note" in index                          # die Karte zeigt ihn


def test_ohne_probleme_ist_der_hinweis_leer(rt, monkeypatch):
    _build(rt, monkeypatch, "Linux", "x86_64", "torch==2.15.0+cpu\n", "3.12.3\n2.15.0+cpu\n")
    assert json.loads(runtime.marker_path().read_text())["torch_backend_note"] == ""
    assert runtime.state()["torch_backend_note"] == ""


def test_mac_bekommt_kein_torch_backend(rt, monkeypatch):
    for machine in ("arm64", "x86_64"):
        runtime.remove()
        cmds = _build(rt, monkeypatch, "Darwin", machine, "", "3.12.3\n2.2.2\n")
        installs = [c for c in cmds if c[1:3] == ["pip", "install"]]
        assert installs and all("--torch-backend" not in c for c in installs)
        want = "requirements-lokal-macos-x86_64.txt" if machine == "x86_64" else "requirements-lokal.txt"
        assert pathlib.Path(installs[-1][installs[-1].index("-r") + 1]).name == want
        assert json.loads(runtime.marker_path().read_text())["torch_backend"] == "pypi"


@pytest.mark.parametrize("system,machine", [("Darwin", "arm64"), ("Darwin", "x86_64"),
                                            ("Linux", "x86_64"), ("Windows", "AMD64")])
def test_jeder_installationsaufruf_nimmt_nur_fertige_raeder(rt, monkeypatch, system, machine):
    """--no-build auf jeder Plattform: fehlt ein Rad, weicht der Aufloeser aus, statt zu bauen."""
    cmds = _build(rt, monkeypatch, system, machine, "torch==2.15.0+cpu\n", "3.12.3\n2.15.0+cpu\n")
    installs = [c for c in cmds if c[1:3] == ["pip", "install"]]
    assert installs and all("--no-build" in c for c in installs)


def test_der_alte_nvidia_smi_weg_ist_weg():
    assert not hasattr(runtime, "wants_cpu_torch")
    assert "--index-url" not in (ROOT / "fotocull/runtime.py").read_text("utf-8")


# ------------------------------------------------------ Rechenwerk in Worten

def test_rechenwerk_in_worten_je_plattform(rt, monkeypatch):
    monkeypatch.setattr(measure, "mode", lambda: "runtime")
    pretend(monkeypatch, "Darwin", "arm64")
    assert "Metal" in measure.device_words()
    pretend(monkeypatch, "Darwin", "x86_64")
    assert "dem Prozessor" in measure.device_words() and "Metal" not in measure.device_words()
    pretend(monkeypatch, "Linux", "x86_64")
    monkeypatch.setattr(runtime, "state", lambda: {"state": "ready", "torch_backend": "cu132"})
    assert "NVIDIA" in measure.device_words()
    monkeypatch.setattr(runtime, "state", lambda: {"state": "ready", "torch_backend": "cpu"})
    assert "auf dem Prozessor." in measure.device_words()


# -------------------------------------------- Intel-Mac: was nicht laeuft

def test_bildbeschreibung_ist_auf_dem_intel_mac_nicht_verfuegbar(monkeypatch):
    pretend(monkeypatch, "Darwin", "x86_64")
    assert "Qwen3.5" in measure.REGISTRY["vlm_tags"].unsupported()
    row = next(r for r in measure.info(config.load()) if r["name"] == "vlm_tags")
    assert row["unsupported"] and "nicht verfügbar" in row["unsupported"]
    assert all(not r["unsupported"] for r in measure.info(config.load()) if r["name"] != "vlm_tags")
    for system, machine in (("Darwin", "arm64"), ("Linux", "x86_64"), ("Windows", "AMD64")):
        pretend(monkeypatch, system, machine)
        assert measure.REGISTRY["vlm_tags"].unsupported() == ""


def test_installation_der_bildbeschreibung_wird_auf_dem_intel_mac_abgelehnt(monkeypatch):
    pretend(monkeypatch, "Darwin", "x86_64")
    cfg = config.load()
    with pytest.raises(ValueError, match="nicht verfügbar"):
        installer.plan(cfg, ["vlm_tags"])
    # ohne Auswahl: alle ausser den optionalen, also nichts Falsches
    assert "vlm_tags" not in installer.plan(cfg)["passes"]


def test_ein_lauf_ueberspringt_vlm_tags_mit_hinweis_statt_abzustuerzen(previews, monkeypatch):
    shoot, con, ids = previews
    pretend(monkeypatch, "Darwin", "x86_64")
    cfg = config.load(shoot)
    cfg["measure"]["passes"] = ["vlm_tags"]
    got, notes = measure.run(shoot, con, cfg, allow_download=False)
    assert got == 0 and any("vlm_tags übersprungen" in n and "Intel-Mac" in n for n in notes)


def test_der_zusatz_wird_nicht_in_die_passes_eingeschaltet(monkeypatch):
    cfg = config.load()
    cfg["measure"]["vlm_tags"] = True
    pretend(monkeypatch, "Linux", "x86_64")
    assert "vlm_tags" in measure.passes_for("hochzeit", cfg)
    pretend(monkeypatch, "Darwin", "x86_64")
    assert "vlm_tags" not in measure.passes_for("hochzeit", cfg)


def test_api_nennt_plattform_und_lehnt_den_schalter_auf_dem_intel_mac_ab(monkeypatch):
    pretend(monkeypatch, "Darwin", "x86_64")
    client = TestClient(server.app)
    models = client.get("/api/models").json()
    assert models["platform"]["intel_mac"] and "torch 2.2" in models["platform"]["note"]
    vlm = next(p for p in models["passes"] if p["name"] == "vlm_tags")
    assert vlm["unsupported"]
    assert client.post("/api/models/vlm", json={"enabled": True}).status_code == 400
    pretend(monkeypatch, "Linux", "x86_64")
    assert client.get("/api/models").json()["platform"]["note"] == ""


def test_torch_2_2_bekommt_die_kleine_nachruestung_fuer_den_bildprozessor():
    from fotocull.measure import embedding

    class Compiler:
        pass

    class Torch:
        compiler = Compiler()

    embedding._torch_compat(Torch)
    assert Torch.compiler.is_compiling() is False
    called = []

    class Neu:
        class compiler:
            @staticmethod
            def is_compiling():
                called.append(1)
                return True

    embedding._torch_compat(Neu)
    assert Neu.compiler.is_compiling() is True            # ein vorhandenes bleibt, wie es ist


# ------------------------------------------------- Fenster oder Browser

def _app_vorbereiten(monkeypatch):
    monkeypatch.setattr(server, "migrate_recent", lambda: None)
    monkeypatch.setattr(server, "restore", lambda shoot: None)

    class T:
        def __init__(self, *a, **k):
            pass

        def start(self):
            pass

    monkeypatch.setattr(app_mod.threading, "Thread", T)
    seen: list = []
    monkeypatch.setattr(app_mod, "_browser", lambda port, grund, *a: seen.append((port, grund)))
    return seen


def test_ohne_pywebview_geht_die_oberflaeche_im_browser_auf(monkeypatch):
    seen = _app_vorbereiten(monkeypatch)
    monkeypatch.setitem(sys.modules, "webview", None)           # import webview -> ImportError
    app_mod.run(None, 8421)
    assert seen and seen[0][0] == 8421 and "pywebview" in seen[0][1]


def test_ohne_gtk_oder_qt_geht_die_oberflaeche_im_browser_auf(monkeypatch):
    seen = _app_vorbereiten(monkeypatch)

    class Fake:
        FOLDER_DIALOG = 20

        @staticmethod
        def create_window(*a, **k):
            return object()

        @staticmethod
        def start():
            raise RuntimeError("You must have either QT or GTK with Python extensions installed")

    monkeypatch.setitem(sys.modules, "webview", Fake)
    app_mod.run(None, 8422)
    assert seen and seen[0][0] == 8422 and "GTK" in seen[0][1]


def test_mit_fenster_wird_der_browser_nicht_geoeffnet(monkeypatch):
    seen = _app_vorbereiten(monkeypatch)
    started = []

    class Fake:
        @staticmethod
        def create_window(*a, **k):
            return object()

        @staticmethod
        def start():
            started.append(1)

    monkeypatch.setitem(sys.modules, "webview", Fake)
    app_mod.run(None, 8423)
    assert started and not seen


class _Srv:
    """Ein uvicorn.Server, der nach ``nach`` Abfragen als gestartet gilt (``nach=None``: nie)."""

    def __init__(self, nach: int | None = 0):
        self.nach, self.n, self.should_exit = nach, 0, False

    @property
    def started(self) -> bool:
        self.n += 1
        return self.nach is not None and self.n > self.nach


class _Thread:
    def __init__(self, alive=True):
        self.alive = alive

    def is_alive(self):
        if callable(self.alive):
            return self.alive()
        return self.alive

    def join(self, timeout=None):
        pass


def test_der_browser_oeffnet_erst_wenn_der_server_lauscht(monkeypatch, capsys):
    srv, thread = _Srv(nach=3), _Thread()
    order: list = []
    monkeypatch.setattr(app_mod, "_browser_oeffnen", lambda url: (
        order.append(("auf", srv.started, url)), server.quit_hook()))
    app_mod._browser(8420, "Grund.", srv, thread)
    assert order == [("auf", True, "http://127.0.0.1:8420/")]
    assert server.quit_hook is None                     # aufgeraeumt
    assert srv.should_exit                              # uvicorn faehrt herunter
    assert "http://127.0.0.1:8420/" in capsys.readouterr().out


def test_stirbt_der_server_vor_dem_start_gibt_es_eine_deutsche_meldung(monkeypatch):
    monkeypatch.setattr(app_mod, "_browser_oeffnen", lambda url: pytest.fail("kein Browser ohne Server"))
    with pytest.raises(SystemExit) as exc:
        app_mod._browser(8420, "Das Fenster lässt sich nicht öffnen.", _Srv(nach=None), _Thread(alive=False))
    text = str(exc.value)
    assert "Port 8420" in text and "belegt" in text and "--port 8421" in text and "Das Fenster" in text


def test_stirbt_der_server_im_betrieb_endet_der_browserbetrieb(monkeypatch):
    monkeypatch.setattr(app_mod, "_browser_oeffnen", lambda url: None)
    antworten = iter([True, True, False])               # Start, ein Lauf, dann tot
    with pytest.raises(SystemExit, match="unerwartet beendet"):
        app_mod._browser(8420, "x", _Srv(), _Thread(alive=lambda: next(antworten)))
    assert server.quit_hook is None


def test_strg_c_beendet_den_browserbetrieb(monkeypatch):
    monkeypatch.setattr(app_mod, "_browser_oeffnen", lambda url: None)
    calls = iter([True, "strg-c"])

    def alive():
        wert = next(calls)
        if wert == "strg-c":
            raise KeyboardInterrupt
        return wert

    srv = _Srv()
    app_mod._browser(8420, "x", srv, _Thread(alive=alive))          # kehrt zurueck, ohne Fehler
    assert srv.should_exit and server.quit_hook is None


def test_warten_gibt_nach_der_zeitgrenze_auf():
    assert app_mod._warten_bis_er_lauscht(_Srv(nach=None), _Thread(), timeout=0.2) is False
    assert app_mod._warten_bis_er_lauscht(_Srv(nach=0), _Thread()) is True


def test_der_browser_bekommt_die_bibliothekspfade_des_systems_zurueck():
    env = {"LD_LIBRARY_PATH": "/bundle/_internal", "LD_LIBRARY_PATH_ORIG": "/usr/lib/x", "PATH": "/bin"}
    assert app_mod._env_fuer_kinder(env, True)["LD_LIBRARY_PATH"] == "/usr/lib/x"
    assert "LD_LIBRARY_PATH" not in app_mod._env_fuer_kinder(
        {"LD_LIBRARY_PATH": "/bundle/_internal", "PATH": "/bin"}, True)      # war vorher leer
    assert app_mod._env_fuer_kinder(env, False) == env                      # aus dem Quellbaum nichts aendern
    assert env["LD_LIBRARY_PATH"] == "/bundle/_internal"                    # die Eingabe bleibt heil


def test_browser_oeffnen_aendert_die_umgebung_nur_fuer_den_aufruf(monkeypatch):
    import webbrowser

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/bundle/_internal")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/lib/x")
    seen: list = []
    monkeypatch.setattr(webbrowser, "open", lambda url: seen.append((url, os.environ.get("LD_LIBRARY_PATH"))))
    app_mod._browser_oeffnen("http://127.0.0.1:1/")
    assert seen == [("http://127.0.0.1:1/", "/usr/lib/x")]
    assert os.environ["LD_LIBRARY_PATH"] == "/bundle/_internal"            # danach wie vorher

    def boom(url):
        raise RuntimeError("kein Browser")

    monkeypatch.setattr(webbrowser, "open", boom)
    app_mod._browser_oeffnen("http://127.0.0.1:1/")                         # kein Absturz
    assert os.environ["LD_LIBRARY_PATH"] == "/bundle/_internal"


def _freier_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _in_thread(fn, timeout=30):
    """``fn`` in einem Thread, mit Zeitgrenze (ein haengender Server soll den Lauf nicht blockieren)."""
    out: dict = {}

    def go():
        try:
            fn()
        except BaseException as exc:          # noqa: BLE001
            out["exc"] = exc

    t = threading.Thread(target=go, daemon=True)
    t.start()
    t.join(timeout)
    assert not t.is_alive(), "haengt"
    return out.get("exc")


def test_ohne_fenster_laeuft_der_server_und_der_beenden_knopf_stoppt_ihn(monkeypatch):
    """Ganz echt: uvicorn startet, der Browser wird erst danach geoeffnet, ``POST /api/quit`` beendet."""
    import urllib.request

    monkeypatch.setattr(server, "migrate_recent", lambda: None)
    monkeypatch.setattr(server, "restore", lambda shoot: None)
    monkeypatch.setitem(sys.modules, "webview", None)
    port = _freier_port()
    antworten: dict = {}

    def oeffnen(url):
        with urllib.request.urlopen(url + "api/app", timeout=10) as r:      # der Server antwortet schon
            antworten["app"] = json.loads(r.read())
        req = urllib.request.Request(url + "api/quit", data=b"", method="POST",
                                     headers={"x-fotocull": "quit"})
        with urllib.request.urlopen(req, timeout=10) as r:
            antworten["quit"] = json.loads(r.read())

    monkeypatch.setattr(app_mod, "_browser_oeffnen", oeffnen)
    assert _in_thread(lambda: app_mod.run(None, port)) is None
    assert antworten == {"app": {"can_quit": True}, "quit": {"ok": True}}
    assert server.quit_hook is None


@pytest.mark.skipif(os.name == "nt", reason="Windows laesst einen zweiten Socket auf demselben Port zu")
def test_ist_der_port_belegt_endet_der_start_mit_einer_meldung(monkeypatch):
    import socket

    monkeypatch.setattr(server, "migrate_recent", lambda: None)
    monkeypatch.setattr(server, "restore", lambda shoot: None)
    monkeypatch.setitem(sys.modules, "webview", None)
    monkeypatch.setattr(app_mod, "_browser_oeffnen", lambda url: pytest.fail("kein Browser"))
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        exc = _in_thread(lambda: app_mod.run(None, port))
    assert isinstance(exc, SystemExit) and f"Port {port}" in str(exc) and "belegt" in str(exc)


def test_die_beenden_route_ist_nur_im_browserbetrieb_und_nur_fuer_die_eigene_seite(monkeypatch):
    client = TestClient(server.app, base_url="http://127.0.0.1:8420")
    called: list = []
    monkeypatch.setattr(server, "quit_hook", None)
    assert client.get("/api/app").json() == {"can_quit": False}
    assert client.post("/api/quit", headers={"x-fotocull": "quit"}).status_code == 404
    monkeypatch.setattr(server, "quit_hook", lambda: called.append(1))
    assert client.get("/api/app").json() == {"can_quit": True}
    assert client.post("/api/quit").status_code == 403                      # kein Header: fremde Seite
    assert client.post("/api/quit", headers={"x-fotocull": "ja"}).status_code == 403
    fremd = TestClient(server.app, base_url="http://evil.example:8420")     # DNS-Rebinding
    assert fremd.post("/api/quit", headers={"x-fotocull": "quit"}).status_code == 403
    assert not called
    assert client.post("/api/quit", headers={"x-fotocull": "quit"}).json() == {"ok": True} and called == [1]


# ---------------------------------------------------------- Einstieg, Spec

def _einstieg():
    spec = importlib.util.spec_from_file_location("fotocull_app", ROOT / "packaging" / "fotocull_app.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_einstieg_mit_argumenten_ist_die_kommandozeile(monkeypatch):
    from fotocull import cli

    mod = _einstieg()
    got = []
    monkeypatch.setattr(cli, "main", lambda argv: got.append(argv) or 0)
    monkeypatch.setattr(app_mod, "run", lambda *a: pytest.fail("kein Fenster mit Argumenten"))
    monkeypatch.setattr(sys, "argv", ["fotocull", "mcp"])
    assert mod.main() == 0
    monkeypatch.setattr(sys, "argv", ["fotocull", "--help"])
    mod.main()
    monkeypatch.setattr(sys, "argv", ["fotocull", "-psn_0_12345"])       # alter Finder-Start: Fenster
    monkeypatch.setattr(app_mod, "run", lambda *a: got.append("fenster"))
    mod.main()
    assert got == [["mcp"], ["--help"], "fenster"]


def test_ein_ordner_als_argument_oeffnet_das_fenster_mit_diesem_shooting(monkeypatch, tmp_path):
    from fotocull import cli

    mod = _einstieg()
    monkeypatch.setattr(cli, "main", lambda argv: pytest.fail("kein CLI fuer einen Ordner"))
    opened: list = []
    monkeypatch.setattr(app_mod, "run", lambda shoot=None, port=None: opened.append(shoot))
    shoot = tmp_path / "2026 Hochzeit"
    shoot.mkdir()
    monkeypatch.setattr(sys, "argv", ["fotocull", str(shoot)])
    mod.main()
    monkeypatch.setattr(sys, "argv", ["fotocull", "-psn_0_42", str(shoot)])      # alter Finder-Start
    mod.main()
    assert opened == [shoot, shoot]


def test_alles_andere_geht_an_die_kommandozeile(monkeypatch, tmp_path):
    from fotocull import cli

    mod = _einstieg()
    got: list = []
    monkeypatch.setattr(cli, "main", lambda argv: got.append(argv) or 0)
    monkeypatch.setattr(app_mod, "run", lambda *a, **k: pytest.fail("kein Fenster"))
    (tmp_path / "mcp").mkdir()
    datei = tmp_path / "bild.ARW"
    datei.write_bytes(b"x")
    monkeypatch.chdir(tmp_path)                        # ein Ordner namens "mcp" neben dem Aufrufer
    for argv in (["mcp"], ["ui"], ["index", str(tmp_path)], [str(tmp_path / "gibt-es-nicht")],
                 [str(datei)], [str(tmp_path), str(tmp_path)], ["--help"]):
        monkeypatch.setattr(sys, "argv", ["fotocull", *argv])
        mod.main()
    assert got == [["mcp"], ["ui"], ["index", str(tmp_path)], [str(tmp_path / "gibt-es-nicht")],
                   [str(datei)], [str(tmp_path), str(tmp_path)], ["--help"]]


def test_die_konsolen_exe_nimmt_auch_einen_ordner_als_kommandozeile(monkeypatch, tmp_path):
    from fotocull import cli

    mod = _einstieg()
    got: list = []
    monkeypatch.setattr(cli, "main", lambda argv: got.append(argv) or 0)
    monkeypatch.setattr(app_mod, "run", lambda *a, **k: pytest.fail("die Konsolen-Exe oeffnet kein Fenster"))
    monkeypatch.setattr(sys, "executable", r"C:\fotocull\fotocull-cli.exe")
    monkeypatch.setattr(sys, "argv", ["fotocull-cli", str(tmp_path)])
    mod.main()
    assert got == [[str(tmp_path)]]


def test_die_konsolen_exe_zeigt_ohne_argumente_die_hilfe(monkeypatch):
    from fotocull import cli

    mod = _einstieg()
    got = []
    monkeypatch.setattr(cli, "main", lambda argv: got.append(argv) or 0)
    monkeypatch.setattr(app_mod, "run", lambda *a: pytest.fail("die Konsolen-Exe oeffnet kein Fenster"))
    monkeypatch.setattr(sys, "executable", r"C:\fotocull\fotocull-cli.exe")
    monkeypatch.setattr(sys, "argv", ["fotocull-cli"])
    mod.main()
    monkeypatch.setattr(sys, "argv", ["fotocull-cli", "mcp"])
    mod.main()
    assert got == [["--help"], ["mcp"]]


def test_die_spec_ist_plattformuebergreifend():
    spec = (ROOT / "packaging" / "fotocull.spec").read_text("utf-8")
    assert "FOTOCULL_ARCH" in spec and "target_arch=ARCH" in spec
    assert spec.count("BUNDLE(") == 1 and "\nif MAC:\n    app = BUNDLE(" in spec      # nur auf macOS
    assert 'name="fotocull-cli"' in spec and "console=True" in spec
    assert '"objc"' in spec.split("if MAC:")[1].split("if WINDOWS")[0]       # pyobjc nur auf dem Mac
    for name in ("torch", "transformers", "onnxruntime"):
        assert f'"{name}"' in spec.split("excludes=")[1]
    for datei in ("requirements-lokal-macos-x86_64.txt", "overrides-lokal-macos-x86_64.txt"):
        assert datei in spec


def test_die_bauskripte_benennen_ihre_artefakte():
    dmg = (ROOT / "packaging/build-dmg.sh").read_text("utf-8")
    assert "fotocull-$VERSION-macos-$ARCH.dmg" in dmg and 'FOTOCULL_ARCH="$ARCH"' in dmg
    assert "fotocull-$VERSION-linux-$ARCH.tar.gz" in (ROOT / "packaging/build-linux.sh").read_text("utf-8")
    ps = (ROOT / "packaging/build-windows.ps1").read_text("utf-8")
    assert "fotocull-$Version-windows-x64.zip" in ps and "app.css" in ps


def test_der_workflow_passt_runner_architektur_und_actions_zusammen():
    wf = (ROOT / ".github/workflows/build.yml").read_text("utf-8")
    rows = re.findall(r"- name: (.+)\n\s+runner: (\S+).*\n\s+os: (\S+)\n\s+arch: (\S+)", wf)
    assert {r[0]: r[1:] for r in rows} == {
        "macOS Apple Silicon": ("macos-15", "macos", "arm64"),
        "macOS Intel": ("macos-15-intel", "macos", "x86_64"),
        "Windows x64": ("windows-2025", "windows", "x64"),
        "Linux x64": ("ubuntu-22.04", "linux", "x64"),          # glibc 2.35, nicht 2.39 von 24.04
    }
    # Die Python-Architektur: arm64 nur fuer arm64, alles andere x64 (auch das Linux-x64 des Runners).
    expr = re.search(r"architecture: \$\{\{ (.+?) \}\}", wf).group(1)
    assert expr == "matrix.arch == 'arm64' && 'arm64' || 'x64'"
    erwartet = {"macOS Apple Silicon": "arm64", "macOS Intel": "x64", "Windows x64": "x64", "Linux x64": "x64"}
    for name, _runner, _os, arch in rows:                         # den Ausdruck je Zeile auswerten
        gewaehlt = eval(expr.replace("matrix.arch", "arch").replace("&&", " and ").replace("||", " or "),
                        {"arch": arch})
        assert gewaehlt == erwartet[name], name
    for action in ("checkout", "setup-python", "setup-node", "upload-artifact"):
        assert f"actions/{action}@v7" in wf


def test_die_bauskripte_lesen_die_version_ohne_den_pfad_in_python_zu_kleben():
    for name in ("build-linux.sh", "build-dmg.sh", "build-windows.ps1"):
        text = (ROOT / "packaging" / name).read_text("utf-8")
        assert "sys.path.insert(0, sys.argv[1])" in text and "r'$Root'" not in text, name
    ps = (ROOT / "packaging/build-windows.ps1").read_text("utf-8")
    assert "IsNullOrWhiteSpace($Version)" in ps and "throw" in ps.split("IsNullOrWhiteSpace")[1][:200]


def test_worker_wird_ueber_die_gruppenargumente_gestartet(monkeypatch):
    """remote._spawn nimmt group_kwargs (unter Windows eine Prozessgruppe, sonst eine Sitzung)."""
    seen = {}

    class P:
        def __init__(self, cmd, **kw):
            seen.update(kw)

    monkeypatch.setattr(runtime, "venv_python", lambda: pathlib.Path(sys.executable))
    monkeypatch.setattr(remote.subprocess, "Popen", P)
    pretend(monkeypatch, "Windows", "AMD64")
    remote._spawn("run")
    assert seen["creationflags"] and seen["encoding"] == "utf-8" and "start_new_session" not in seen
    pretend(monkeypatch, "Linux", "x86_64")
    seen.clear()
    remote._spawn("run")
    assert seen["start_new_session"] is True and "creationflags" not in seen
