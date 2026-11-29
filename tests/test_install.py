"""Installation der lokalen Modelle aus der App, ohne Netz und ohne Modelle:
uv-Download mit Pruefsumme, Modus, Worker-Protokoll, Abbruch, Markierung, API."""

from __future__ import annotations

import hashlib
import io
import json
import os
import pathlib
import platform
import stat
import sys
import tarfile
import threading
import time

import pytest
from fastapi.testclient import TestClient

from conftest import make_exe, pid_alive
from fotocull import config, db, installer, measure, runtime, server
from fotocull.measure import remote

TESTS = str(pathlib.Path(__file__).parent)
ROOT = pathlib.Path(__file__).parent.parent


@pytest.fixture(autouse=True)
def leere_gewichte(monkeypatch):
    """Die Tests hier gehen von leeren Gewichten aus, auch wo ein Entwickler
    FOTOCULL_MODELS_DIR auf seine echten zeigt."""
    monkeypatch.delenv("FOTOCULL_MODELS_DIR", raising=False)


@pytest.fixture
def rt(tmp_path, monkeypatch):
    """Eine Laufzeit im tmp-Zustand; uv nur, wenn ein Test es hinlegt."""
    monkeypatch.setattr(runtime.shutil, "which", lambda name: None)
    return runtime.runtime_dir()


# ------------------------------------------------------- uv laden, pruefen

class _Resp(io.BytesIO):
    headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _uv_archive(target: str, payload: bytes = b"#!/bin/sh\necho uv\n") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo(f"uv-{target}/uv")
        info.size = len(payload)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


@pytest.fixture
def als_linux(monkeypatch):
    """Die tar.gz-Wege von ensure_uv sind die von macOS und Linux: auch unter Windows so pruefen."""
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")


def test_uv_mit_falscher_pruefsumme_wird_verworfen(rt, als_linux, monkeypatch):
    monkeypatch.setattr(runtime, "uv_target", lambda: "x86_64-unknown-linux-gnu")
    monkeypatch.setattr(runtime.urllib.request, "urlopen",
                        lambda req, timeout=0, **k: _Resp(_uv_archive("x86_64-unknown-linux-gnu", b"boese")))
    with pytest.raises(runtime.InstallError, match="Prüfsumme"):
        runtime.ensure_uv(lambda e: None, threading.Event())
    assert not (rt / "bin" / "uv").exists()
    assert not list(rt.rglob("*.part"))


def test_uv_mit_richtiger_pruefsumme_wird_entpackt(rt, als_linux, monkeypatch):
    import hashlib
    target = "x86_64-unknown-linux-gnu"
    data = _uv_archive(target)
    monkeypatch.setattr(runtime, "uv_target", lambda: target)
    monkeypatch.setitem(runtime.UV_SHA256, target, hashlib.sha256(data).hexdigest())
    seen = []
    monkeypatch.setattr(runtime.urllib.request, "urlopen", lambda req, timeout=0, **k: (
        seen.append(req.full_url), _Resp(data))[1])
    uv = runtime.ensure_uv(lambda e: None, threading.Event())
    assert uv == rt / "bin" / "uv" and (sys.platform == "win32" or uv.stat().st_mode & stat.S_IXUSR)
    assert seen == [f"https://github.com/astral-sh/uv/releases/download/{runtime.UV_VERSION}/uv-{target}.tar.gz"]


def test_ein_uv_aus_dem_path_zaehlt_nicht(rt, als_linux, monkeypatch):
    """Eine andere Fassung kann die Aufloesung (--torch-backend) aendern: es gilt nur das gepinnte."""
    monkeypatch.setattr(runtime.shutil, "which", lambda name: "/usr/bin/uv")
    assert runtime.find_uv() is None
    target = "x86_64-unknown-linux-gnu"
    data = _uv_archive(target)
    monkeypatch.setattr(runtime, "uv_target", lambda: target)
    monkeypatch.setitem(runtime.UV_SHA256, target, hashlib.sha256(data).hexdigest())
    seen = []
    monkeypatch.setattr(runtime.urllib.request, "urlopen", lambda req, timeout=0, **k: (
        seen.append(req.full_url), _Resp(data))[1])
    uv = runtime.ensure_uv(lambda e: None, threading.Event())
    assert uv == rt / "bin" / "uv" and len(seen) == 1                # geladen, nicht /usr/bin/uv
    assert runtime.ensure_uv(lambda e: None, threading.Event()) == uv and len(seen) == 1   # danach das eigene


def test_unbekannte_plattform_bekommt_kein_ungeprueftes_binary(rt, monkeypatch):
    monkeypatch.setattr(runtime, "uv_target", lambda: None)
    monkeypatch.setattr(runtime.urllib.request, "urlopen", lambda *a, **k: pytest.fail("kein Download"))
    with pytest.raises(runtime.InstallError, match="kein geprüftes uv"):
        runtime.ensure_uv(lambda e: None, threading.Event())


def test_fuer_jede_unterstuetzte_plattform_steht_eine_pruefsumme_im_code():
    assert set(runtime.UV_TARGETS.values()) == set(runtime.UV_SHA256)
    assert all(len(v) == 64 for v in runtime.UV_SHA256.values())


# ----------------------------------------------------------------- Modus

def test_modus_inprocess_runtime_missing(rt, monkeypatch):
    import importlib.util as iu
    monkeypatch.delenv("FOTOCULL_WORKER", raising=False)
    monkeypatch.setattr(iu, "find_spec", lambda name, *a: None)
    assert measure.mode() == "missing"
    monkeypatch.setattr(runtime, "usable", lambda: True)
    assert measure.mode() == "runtime"
    monkeypatch.setattr(iu, "find_spec", lambda name, *a: object())
    assert measure.mode() == "inprocess"
    # Der Worker selbst rechnet immer im Prozess, sonst riefe er sich selbst.
    monkeypatch.setattr(iu, "find_spec", lambda name, *a: None)
    monkeypatch.setenv("FOTOCULL_WORKER", "1")
    assert measure.mode() == "inprocess"


def test_in_der_laufzeit_gelten_pakete_als_da_und_enabled_auto_folgt(rt, monkeypatch):
    monkeypatch.setattr(measure, "mode", lambda: "runtime")
    cfg = config.load()
    assert measure.is_enabled(cfg) is True
    assert all(r["missing"] == [] for r in measure.info(cfg))
    monkeypatch.setattr(measure, "mode", lambda: "missing")
    assert measure.is_enabled(cfg) is False


# ----------------------------------------------------- Markierung, Hash

def _fake_venv(rt, sha):
    runtime.venv_python().parent.mkdir(parents=True)
    runtime.venv_python().write_text("")
    runtime.marker_path().write_text(json.dumps({"requirements_sha256": sha, "python": "3.12.1"}))


def test_geaenderter_requirements_hash_heisst_aktualisieren_nicht_kaputt(rt):
    assert runtime.state()["state"] == "none"
    _fake_venv(rt, runtime.requirements_hash())
    assert runtime.state()["state"] == "ready"
    runtime.marker_path().write_text(json.dumps({"requirements_sha256": "alt", "python": "3.12.1"}))
    assert runtime.state()["state"] == "update" and runtime.usable()
    runtime.marker_path().unlink()
    assert runtime.state()["state"] == "incomplete" and not runtime.usable()


def test_requirements_sind_gepinnt_und_headless():
    text = runtime.requirements_path().read_text("utf-8")
    pins = [ln for ln in text.splitlines() if ln and not ln.startswith("#")]
    assert pins and all("==" in ln for ln in pins)
    assert any(ln.startswith("opencv-python-headless==") for ln in pins)
    assert 'opencv-python ; sys_platform == "never"' in runtime.overrides_path().read_text("utf-8")


# --------------------------------------------------- Abbruch, Platz, offline

def _fake_uv(rt, python_source: str):
    """Ein uv, das nur Python-Quelltext ausfuehrt. Unter Windows heisst es uv.exe, ist aber ein
    .cmd (find_uv sucht uv.exe): darum dort ein Wrapper, den CreateProcess unter dem Namen
    uv.exe nicht startet; der Test laeuft dort mit einem eigenen find_uv."""
    uv = rt / "bin" / "uv"
    uv.parent.mkdir(parents=True)
    return make_exe(uv, python_source)


def test_abbruch_beendet_uv_und_hinterlaesst_keine_markierung(rt, monkeypatch):
    pidfile = rt.parent / "uv.pid"
    fake = _fake_uv(rt, f"import os, time\nopen({str(pidfile)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n")
    monkeypatch.setattr(runtime, "find_uv", lambda: fake)
    monkeypatch.setattr(runtime, "free_mb", lambda p: 1e6)
    _fake_venv(rt, runtime.requirements_hash())          # eine fertige Laufzeit, die aktualisiert wird
    runtime.venv_python().unlink()                       # venv fehlt: uv venv laeuft (und haengt)
    cancel = threading.Event()
    err: list = []

    def go():
        try:
            runtime.build(lambda e: None, cancel)
        except BaseException as exc:                      # noqa: BLE001
            err.append(exc)

    t = threading.Thread(target=go)
    t.start()
    for _ in range(100):
        if pidfile.exists():
            break
        time.sleep(0.05)
    assert pidfile.exists() and not runtime.marker_path().exists()   # schon beim Start entfernt
    cancel.set()
    t.join(15)
    assert not t.is_alive() and isinstance(err[0], runtime.Cancelled)
    assert not runtime.marker_path().exists()
    pid = int(pidfile.read_text())
    for _ in range(100):                                   # uv ist weg
        if not pid_alive(pid):
            break
        time.sleep(0.05)
    assert not pid_alive(pid)
    assert runtime.state()["state"] != "ready"


def test_zu_wenig_platz_wird_vorher_abgelehnt(rt, monkeypatch):
    monkeypatch.setattr(runtime, "free_mb", lambda p: 500.0)
    with pytest.raises(runtime.InstallError, match="Zu wenig freier Platz"):
        runtime.build(lambda e: None, threading.Event(), weights_mb=870)
    assert not (rt / "bin").exists()


def test_offline_verweigert_die_installation(rt, monkeypatch):
    with pytest.raises(runtime.InstallError, match="offline"):
        runtime.build(lambda e: None, threading.Event(), offline=True)
    cfg = config.load()
    cfg["offline"] = True
    with pytest.raises(runtime.InstallError, match="offline"):
        installer.run(None, cfg, lambda e: None, threading.Event())


def test_uv_laeuft_mit_sauberer_umgebung(rt):
    env = runtime._uv_env()
    assert env["UV_NO_CONFIG"] == "1" and env["UV_PYTHON_PREFERENCE"] == "only-managed"
    assert env["UV_CACHE_DIR"].startswith(str(rt)) and env["UV_PYTHON_INSTALL_DIR"].startswith(str(rt))
    assert "PYTHONPATH" not in env and "VIRTUAL_ENV" not in env


def test_plan_nennt_laufzeit_nur_wo_sie_gebraucht_wird(rt, monkeypatch):
    cfg = config.load()
    monkeypatch.setattr(measure, "mode", lambda: "missing")
    p = installer.plan(cfg, ["tonal", "aesthetic"])
    assert p["passes"] == ["aesthetic"] and p["needs_runtime"] and p["download_mb"] == 870 + runtime.PACKAGES_MB
    monkeypatch.setattr(measure, "mode", lambda: "inprocess")
    p = installer.plan(cfg, ["aesthetic"])
    assert not p["needs_runtime"] and p["download_mb"] == 870
    with pytest.raises(ValueError):
        installer.plan(cfg, ["quatsch"])


# ----------------------------------------------- Worker (echter Prozess)

@pytest.fixture
def worker(monkeypatch):
    """Der echte Worker-Prozess mit dem Python dieses venv und der Attrappen-Registry."""
    orig = runtime.worker_env

    def env(extra=None):
        e = orig(extra)
        e["PYTHONPATH"] = os.pathsep.join([e["PYTHONPATH"], TESTS])
        e["FOTOCULL_WORKER_ALLOW_REGISTRY"] = "1"
        return e

    monkeypatch.setattr(runtime, "worker_env", env)
    monkeypatch.setattr(runtime, "venv_python", lambda: pathlib.Path(sys.executable))


def test_worker_misst_in_einem_unterprozess_und_schreibt_in_die_datenbank(previews, worker):
    shoot, con, ids = previews
    con.close()
    cfg = config.load(shoot)
    cfg["measure"]["passes"] = ["aesthetic"]
    events = []
    out = remote.run_worker("run", {"shoot": str(shoot), "cfg": cfg,
                                    "registry": "fake_registry:REG"}, events.append)
    assert out["measured"] == 4 and out["notes"] == []
    progress = [e for e in events if e["event"] == "progress"]
    assert progress[-1]["done"] == progress[-1]["total"] == 4 and "aesthetic" in progress[-1]["current"]
    c = db.connect(shoot, create=False)                    # der Elternprozess liest, was der Worker schrieb
    rows = c.execute("SELECT aesthetic, passes FROM measure").fetchall()
    assert len(rows) == 4 and all(r["aesthetic"] == 7.0 for r in rows)
    assert json.loads(rows[0]["passes"]) == {"aesthetic": "fake-worker"}
    c.close()


def test_worker_meldet_fehler_als_ereignis(previews, worker):
    shoot, con, ids = previews
    con.close()
    with pytest.raises(remote.RemoteError, match="FileNotFoundError|Kein Index"):
        remote.run_worker("run", {"shoot": str(shoot.parent / "nirgends"), "cfg": {}})
    with pytest.raises(remote.RemoteError, match="unbekannter Befehl"):
        remote.run_worker("quatsch", {})


def test_worker_wird_beim_abbruch_beendet(previews, worker):
    shoot, con, ids = previews
    con.close()
    cfg = config.load(shoot)
    cfg["measure"]["passes"] = ["aesthetic"]

    def abbrechen(ev):
        if ev.get("event") == "progress":
            raise KeyboardInterrupt("abgebrochen")      # wie Job.progress bei Abbruch

    with pytest.raises(KeyboardInterrupt):
        remote.run_worker("run", {"shoot": str(shoot), "cfg": cfg, "registry": "fake_registry:REG"},
                          abbrechen)


def test_registry_aus_der_anfrage_gilt_nur_mit_ausdruecklicher_freigabe(monkeypatch):
    from fotocull.measure import worker as w
    monkeypatch.delenv("FOTOCULL_WORKER_ALLOW_REGISTRY", raising=False)
    assert w._registry("fake_registry:REG") is None


def test_messen_in_der_laufzeit_ruft_den_worker_mit_gewichteordner(previews, monkeypatch):
    shoot, con, ids = previews
    seen = {}
    monkeypatch.setattr(measure, "mode", lambda: "runtime")
    monkeypatch.setattr(remote, "stop_text", lambda: seen.setdefault("stopped", True))

    def fake(cmd, request, on_event=None, cancel=None):
        seen.update(cmd=cmd, request=request)
        on_event({"event": "progress", "done": 1, "total": 2, "current": "x"})
        return {"measured": 5, "notes": ["n"]}

    monkeypatch.setattr(remote, "run_worker", fake)
    calls = []
    out = measure.run(shoot, con, config.load(shoot), lambda *a: calls.append(a), genre="portrait")
    assert out == (5, ["n"]) and calls == [(1, 2, "x")]
    assert seen["cmd"] == "run" and seen["stopped"] and seen["request"]["genre"] == "portrait"
    assert seen["request"]["cfg"]["measure"]["models_dir"] == str(measure.weights.models_dir())


def test_download_und_bench_laufen_in_der_laufzeit_durch_den_worker(previews, monkeypatch):
    shoot, con, ids = previews
    monkeypatch.setattr(measure, "mode", lambda: "runtime")
    gesehen = []
    monkeypatch.setattr(remote, "run_worker", lambda cmd, req, on_event=None, cancel=None: (
        gesehen.append((cmd, req)), {"notes": ["ok"], "device": "x", "passes": []})[1])
    assert measure.download(config.load(), passes=["aesthetic"]) == ["ok"]
    from fotocull.measure import bench
    bench.run(shoot, con, config.load(shoot), 2, ["tonal"])
    assert [g[0] for g in gesehen] == ["download", "bench"]
    assert gesehen[0][1]["passes"] == ["aesthetic"]


# ----------------------------------------- Textworker (langlebig)

FAKE_SERVE = """
import sys
import numpy as np
import fotocull.measure.embedding as e
e.encode_prompts = lambda texts, models_dir=None, offline=False: (np.stack(
    [np.array([len(t), 1.0, 0.0]) for t in texts]), 10.0, -5.0)
if "BOOM" in sys.argv:
    e.encode_prompts = lambda *a, **k: (_ for _ in ()).throw(ValueError("kaputt"))
from fotocull.measure import worker
raise SystemExit(worker.main(["w", "serve"]))
"""


def test_textworker_antwortet_zeilenweise_und_startet_nach_einem_tod_neu(monkeypatch):
    import subprocess

    def spawn(cmd):
        return subprocess.Popen([sys.executable, "-c", FAKE_SERVE], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                env={**os.environ, "PYTHONPATH": str(ROOT)}, start_new_session=True)

    monkeypatch.setattr(remote, "_spawn", spawn)
    w = remote._TextWorker()
    try:
        assert w.encode(["ab", "abc"], None, False) == [[2, 1, 0], [3, 1, 0]]
        first = w.proc.pid
        w.proc.kill()
        w.proc.wait()
        assert w.encode(["x"], None, False) == [[1, 1, 0]]       # neu gestartet, ohne Fehler
        assert w.proc.pid != first
    finally:
        w.stop()


def test_textworker_fehler_des_modells_ist_ein_remote_error(monkeypatch):
    import subprocess

    def spawn(cmd):
        return subprocess.Popen([sys.executable, "-c", FAKE_SERVE, "BOOM"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                env={**os.environ, "PYTHONPATH": str(ROOT)}, start_new_session=True)

    monkeypatch.setattr(remote, "_spawn", spawn)
    w = remote._TextWorker()
    try:
        with pytest.raises(remote.RemoteError, match="kaputt"):
            w.encode(["x"], None, False)
        assert w._alive()                                       # ein Fehler beendet den Worker nicht
    finally:
        w.stop()


def test_encode_text_nimmt_in_der_laufzeit_den_worker_hinter_dem_schloss(monkeypatch):
    from fotocull.measure import embedding
    monkeypatch.setattr(measure, "mode", lambda: "runtime")
    owned = []
    monkeypatch.setattr(remote, "encode_text", lambda texts, md, off: (
        owned.append(embedding._lock._is_owned()), [[1.0, 0.0]] * len(texts))[1])
    out = embedding.encode_text(["Ringtausch"])
    assert out.shape == (1, 2) and owned == [True]


# ------------------------------------------------------------------- API

@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "RECENT", tmp_path / "recent.json")
    monkeypatch.setattr(server, "OPEN", tmp_path / "open.json")
    server.state.shoots.clear()
    server.state.install = None
    c = TestClient(server.app)
    yield c
    inst = server.state.install
    if inst:
        inst.cancel.set()
    server.state.install = None


def _wait(api, wanted, timeout=5):
    t = time.time()
    while time.time() - t < timeout:
        i = server.state.install
        if i and i.state in wanted:
            return i
        time.sleep(0.02)
    raise AssertionError(f"Zustand {wanted} nicht erreicht: {server.state.install and server.state.install.state}")


def test_api_models_beschreibt_modus_pakete_gewichte_und_lizenz(api, monkeypatch):
    monkeypatch.setattr(measure, "mode", lambda: "missing")
    d = api.get("/api/models").json()
    assert d["mode"] == "missing" and d["runtime"]["state"] == "none"
    names = [p["name"] for p in d["passes"]]
    assert "tonal" not in names and "aesthetic" in names
    aes = next(p for p in d["passes"] if p["name"] == "aesthetic")
    assert aes["size_mb"] == 870 and aes["commercial_ok"] is False and aes["cached"] is False
    emb = next(p for p in d["passes"] if p["name"] == "embedding")
    assert emb["commercial_ok"] is True
    assert d["plan"]["needs_runtime"] and d["plan"]["download_mb"] >= d["total_mb"]
    assert "Prozessor" in d["device"] or "Grafik" in d["device"]


def test_installation_braucht_die_lizenzbestaetigung(api):
    assert api.post("/api/models/install", json={"passes": ["aesthetic"]}).status_code == 400
    assert api.post("/api/models/install", json={"accept_licence": True, "passes": ["x"]}).status_code == 400


def test_installation_laeuft_meldet_fortschritt_und_endet(api, monkeypatch):
    def fake(passes, cfg, progress, cancel):
        progress({"step": "runtime", "label": "Laufzeit laden: uv", "done": 1, "total": 2, "unit": "MB"})
        progress({"step": "weights", "label": "Gewichte: aesthetic", "done": 340, "total": 870, "unit": "MB"})
        return {"mode": "runtime", "installed": passes, "notes": []}

    monkeypatch.setattr(installer, "run", fake)
    r = api.post("/api/models/install", json={"passes": ["aesthetic"], "accept_licence": True})
    assert r.status_code == 200
    _wait(api, {"fertig"})
    with api.stream("GET", "/api/models/install/events") as s:
        events = [json.loads(ln[5:]) for ln in s.iter_lines() if ln.startswith("data:")]
    assert events[-1]["state"] == "fertig" and events[-1]["result"]["installed"] == ["aesthetic"]
    assert api.get("/api/models").json()["install"]["state"] == "fertig"


def test_nur_eine_installation_zugleich_und_abbruch_ueber_delete(api, monkeypatch):
    def fake(passes, cfg, progress, cancel):
        while not cancel.is_set():
            time.sleep(0.02)
        raise runtime.Cancelled()

    monkeypatch.setattr(installer, "run", fake)
    body = {"accept_licence": True}
    assert api.post("/api/models/install", json=body).status_code == 200
    assert api.post("/api/models/install", json=body).status_code == 409
    assert api.delete("/api/models/runtime").status_code == 409        # nicht waehrend der Installation
    assert api.delete("/api/models/install").status_code == 200
    assert _wait(api, {"abgebrochen"}).state == "abgebrochen"
    assert api.delete("/api/models/install").status_code == 404


def test_fehler_der_installation_kommen_als_text_an(api, monkeypatch):
    def fake(*a):
        raise runtime.InstallError("Zu wenig freier Platz: 1.0 GB frei")

    monkeypatch.setattr(installer, "run", fake)
    api.post("/api/models/install", json={"accept_licence": True})
    i = _wait(api, {"fehler"})
    assert "Zu wenig freier Platz" in i.error


def test_keine_installation_waehrend_gemessen_wird(api, monkeypatch):
    monkeypatch.setattr(installer, "run", lambda *a: pytest.fail("darf nicht laufen"))
    with measure.exclusive():
        r = api.post("/api/models/install", json={"accept_licence": True})
        assert r.status_code == 409 and "Messung" in r.json()["detail"]
        assert api.delete("/api/models/runtime").status_code == 409


def test_installation_unter_offline_wird_abgelehnt(api, monkeypatch):
    real = config.load
    monkeypatch.setattr(config, "load", lambda *a, **k: {**real(*a, **k), "offline": True})
    r = api.post("/api/models/install", json={"accept_licence": True})
    assert r.status_code == 400 and "offline" in r.json()["detail"]


def test_laufzeit_entfernen_loescht_sie_und_laesst_die_gewichte(api, rt):
    (rt / "venv").mkdir(parents=True)
    (rt / "venv" / "x").write_text("x")
    models = db.STATE / "models"
    models.mkdir(parents=True)
    (models / "w.bin").write_text("w")
    assert api.delete("/api/models/runtime").status_code == 200
    assert not rt.exists() and (models / "w.bin").exists()


def test_der_installer_ruft_die_gewichte_ueber_den_worker_wenn_die_laufzeit_steht(rt, monkeypatch):
    cfg = config.load()
    monkeypatch.setattr(runtime, "usable", lambda: True)
    monkeypatch.setattr(runtime, "state", lambda: {"state": "ready"})
    monkeypatch.setattr(measure, "mode", lambda: "runtime")
    monkeypatch.setattr(runtime, "free_mb", lambda p: 1e6)
    monkeypatch.setattr(runtime, "build", lambda *a, **k: pytest.fail("Laufzeit steht schon"))
    gesehen = []
    monkeypatch.setattr(remote, "run_worker", lambda cmd, req, on_event=None, cancel=None: (
        on_event({"event": "step", "label": "aesthetic: lade x"}), gesehen.append((cmd, req)),
        {"notes": []})[2])
    out = installer.run(["aesthetic"], cfg, lambda e: None, threading.Event())
    assert out == {"mode": "runtime", "installed": ["aesthetic"], "notes": []}
    assert gesehen[0][0] == "download" and gesehen[0][1]["passes"] == ["aesthetic"]


# ------------------------------------------- Bundle bleibt schlank

def test_das_bundle_schliesst_torch_weiter_aus_und_bringt_die_quellen_mit():
    spec = (ROOT / "packaging" / "fotocull.spec").read_text("utf-8")
    for name in ("torch", "transformers", "timm", "pyiqa", "insightface", "onnxruntime"):
        assert f'"{name}"' in spec.split("excludes=")[1]
    assert "fotocull-src" in spec and "requirements-lokal.txt" in spec


def test_die_oberflaeche_nennt_keine_shell_befehle_fuer_die_installation():
    html = (ROOT / "fotocull/static/index.html").read_text("utf-8")
    assert "models --download" not in html and "pip install" not in html
    for datei in ("server.py", "wertung.py"):
        assert "models --download" not in (ROOT / "fotocull" / datei).read_text("utf-8")
