"""Zertifikate fuer HTTPS (netz.py), das Protokoll der Installation und die Fehleranzeige.

Hintergrund: im DMG zeigte das OpenSSL des Bau-Pythons auf einen Ordner des Baurechners; jeder
Download der Installation scheiterte, und die Oberflaeche zeigte hoechstens einen Toast.
"""

from __future__ import annotations

import io
import json
import ssl
import sys
import threading
import time
import urllib.error
from pathlib import Path

import certifi
import pytest
from fastapi.testclient import TestClient

from fotocull import cli, config, installer, installlog, measure, netz, runtime, server
from fotocull.measure import weights

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def ohne_nutzerzertifikate(monkeypatch):
    for name in ("SSL_CERT_FILE", "SSL_CERT_DIR", "FOTOCULL_MODELS_DIR"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def bundle(tmp_path) -> str:
    p = tmp_path / "ca.pem"
    p.write_text("-----BEGIN CERTIFICATE-----\nx\n-----END CERTIFICATE-----\n")
    return str(p)


# ----------------------------------------------------------------- ssl_context

def test_ssl_context_nimmt_das_bundle_von_certifi(monkeypatch):
    seen = {}

    def fake(purpose=ssl.Purpose.SERVER_AUTH, *, cafile=None, **k):
        seen["cafile"] = cafile
        return "kontext"

    monkeypatch.setattr(ssl, "create_default_context", fake)
    assert netz.ssl_context() == "kontext"
    assert seen["cafile"] == certifi.where()


def test_ssl_context_ohne_certifi_nimmt_die_standardorte(monkeypatch):
    monkeypatch.setattr(netz, "cafile", lambda: None)
    seen = {}
    monkeypatch.setattr(ssl, "create_default_context",
                        lambda *a, **k: seen.update(a=a, k=k) or "standard")
    assert netz.ssl_context() == "standard"
    assert not seen["k"].get("cafile")


def test_ssl_context_prueft_gegen_certifi_auch_wenn_die_systemorte_leer_sind(monkeypatch, tmp_path):
    """Der Kern des Fehlers: SSL_CERT_FILE/DIR zeigen ins Leere, der Kontext hat trotzdem Wurzeln."""
    leer = tmp_path / "leer.pem"
    leer.write_text("")
    monkeypatch.setenv("SSL_CERT_FILE", str(leer))
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
    assert netz.ssl_context().cert_store_stats()["x509_ca"] > 50


def test_cafile_findet_certifi_im_bundle(monkeypatch, tmp_path):
    pem = tmp_path / "certifi" / "cacert.pem"
    pem.parent.mkdir()
    pem.write_text("x")
    monkeypatch.setitem(sys.modules, "certifi", None)          # import certifi schlaegt fehl
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert netz.cafile() == str(pem)


# ----------------------------------------------------------------- Umgebung

def test_ca_env_setzt_nur_was_der_benutzer_nicht_gesetzt_hat(bundle, tmp_path):
    assert netz.with_ca_env({"PATH": "x"}, bundle)["SSL_CERT_FILE"] == bundle
    eigen = tmp_path / "firma.pem"
    eigen.write_text("firma")
    assert netz.with_ca_env({"SSL_CERT_FILE": str(eigen)}, bundle)["SSL_CERT_FILE"] == str(eigen)


def test_ca_env_ersetzt_eine_angabe_die_auf_nichts_zeigt(bundle, tmp_path):
    """uv 0.13 ersetzt mit SSL_CERT_FILE seine Wurzeln: eine leere oder fehlende Datei hiesse
    UnknownIssuer bei jedem Server."""
    assert netz.with_ca_env({"SSL_CERT_FILE": str(tmp_path / "gibtsnicht")}, bundle)["SSL_CERT_FILE"] == bundle
    leer = tmp_path / "leer.pem"
    leer.write_text("")
    assert netz.with_ca_env({"SSL_CERT_FILE": str(leer)}, bundle)["SSL_CERT_FILE"] == bundle
    ohne = netz.with_ca_env({"SSL_CERT_FILE": str(leer)}, str(tmp_path / "nein"))
    assert "SSL_CERT_FILE" not in ohne


def test_uv_env_gibt_certifi_weiter_und_laesst_eine_eigene_angabe_stehen(monkeypatch, tmp_path):
    assert runtime._uv_env()["SSL_CERT_FILE"] == certifi.where()
    eigen = tmp_path / "firma.pem"
    eigen.write_text("firma")
    monkeypatch.setenv("SSL_CERT_FILE", str(eigen))
    assert runtime._uv_env()["SSL_CERT_FILE"] == str(eigen)


def _venv_mit_certifi(root: Path) -> Path:
    pem = root / "venv" / "lib" / "python3.12" / "site-packages" / "certifi" / "cacert.pem"
    pem.parent.mkdir(parents=True)
    pem.write_text("venv-certifi")
    return pem


def test_worker_env_nimmt_certifi_des_venv(monkeypatch, tmp_path):
    pem = _venv_mit_certifi(runtime.runtime_dir())
    assert runtime.worker_env()["SSL_CERT_FILE"] == str(pem)
    eigen = tmp_path / "firma.pem"
    eigen.write_text("firma")
    monkeypatch.setenv("SSL_CERT_FILE", str(eigen))
    assert runtime.worker_env()["SSL_CERT_FILE"] == str(eigen)         # kommt durch, wird nicht ueberschrieben


def test_worker_env_ohne_certifi_im_venv_setzt_nichts():
    assert "SSL_CERT_FILE" not in runtime.worker_env()


def test_venv_cafile_kennt_auch_das_windows_layout(tmp_path):
    pem = tmp_path / "Lib" / "site-packages" / "certifi" / "cacert.pem"
    pem.parent.mkdir(parents=True)
    pem.write_text("x")
    assert netz.venv_cafile(tmp_path) == str(pem)


# ----------------------------------------------------------------- Downloads

class _Resp(io.BytesIO):
    headers: dict = {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_download_der_laufzeit_nutzt_den_kontext_der_app(monkeypatch, tmp_path):
    import hashlib

    seen = {}

    def fake(req, timeout=0, context=None):
        seen["context"] = context
        return _Resp(b"daten")

    monkeypatch.setattr(runtime.urllib.request, "urlopen", fake)
    sentinel = object()
    monkeypatch.setattr(netz, "ssl_context", lambda: sentinel)
    runtime._download("https://x/y", tmp_path / "y", hashlib.sha256(b"daten").hexdigest(),
                      lambda e: None, threading.Event(), "uv")
    assert seen["context"] is sentinel


def test_gewichte_download_nutzt_den_kontext_der_app(monkeypatch, tmp_path):
    seen = {}

    def fake(url, timeout=0, context=None):
        seen["context"] = context
        return _Resp(b"daten")

    monkeypatch.setattr(weights.urllib.request, "urlopen", fake)
    sentinel = object()
    monkeypatch.setattr(netz, "ssl_context", lambda: sentinel)
    weights.download("https://x/y", tmp_path / "y")
    assert seen["context"] is sentinel


def test_zertifikatsfehler_beim_download_wird_lesbar(monkeypatch, tmp_path):
    def fake(*a, **k):
        raise urllib.error.URLError(ssl.SSLCertVerificationError("CERTIFICATE_VERIFY_FAILED unable to get local issuer"))

    monkeypatch.setattr(runtime.urllib.request, "urlopen", fake)
    with pytest.raises(runtime.InstallError) as ei:
        runtime._download("https://github.com/uv.tar.gz", tmp_path / "uv", "0", lambda e: None,
                          threading.Event(), "Laufzeit laden: uv")
    text = str(ei.value)
    assert "Laufzeit laden: uv" in text and "github.com" in text and "Zertifikate" in text
    assert "CERTIFICATE_VERIFY_FAILED" in text


def test_http_fehler_beim_download_nennt_den_status(monkeypatch, tmp_path):
    def fake(*a, **k):
        raise urllib.error.HTTPError("https://x", 404, "Not Found", {}, None)

    monkeypatch.setattr(runtime.urllib.request, "urlopen", fake)
    with pytest.raises(runtime.InstallError, match="404"):
        runtime._download("https://x", tmp_path / "x", "0", lambda e: None, threading.Event(), "uv")


# ----------------------------------------------------------------- Protokoll

def test_protokoll_haelt_kopf_schritte_und_fehler_mit_traceback():
    installlog.start(["aesthetic"], {"zertifikate": "certifi"})
    installlog.step({"step": "runtime", "label": "Laufzeit laden: uv 3/9 MB"})
    installlog.step({"step": "runtime", "label": "Laufzeit laden: uv 5/9 MB"})   # gleiche Bezeichnung: einmal
    try:
        raise runtime.InstallError("kaputt")
    except runtime.InstallError as exc:
        exc.tail = "uv: invalid peer certificate"
        installlog.error(exc)
    text = installlog.path().read_text("utf-8")
    assert installlog.path() == runtime.runtime_dir() / "install.log"
    assert "Installation gestartet" in text and "aesthetic" in text and "zertifikate: certifi" in text
    assert text.count("Laufzeit laden: uv") == 1
    assert "FEHLER: InstallError: kaputt" in text and "Traceback" in text
    assert "invalid peer certificate" in text
    import re
    assert re.search(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d  ", text, re.M)


def test_protokoll_wird_angehaengt_nicht_ersetzt():
    installlog.start(None)
    installlog.finish("fertig")
    installlog.start(None)
    assert installlog.path().read_text("utf-8").count("Installation gestartet") == 2


def test_protokoll_schreibfehler_kippen_nichts(monkeypatch):
    monkeypatch.setattr(installlog, "path", lambda: Path("/proc/gibt/es/nicht/install.log"))
    installlog.write("x")
    installlog.start(None)
    installlog.error(ValueError("x"))


def test_protokoll_allein_ist_kein_rest_der_laufzeit_und_ueberlebt_entfernen():
    installlog.write("eine Zeile")
    assert runtime.state()["state"] == "none"
    (runtime.runtime_dir() / "venv").mkdir()
    assert runtime.state()["state"] == "incomplete"
    runtime.remove()
    assert installlog.path().is_file() and not (runtime.runtime_dir() / "venv").exists()


def test_fehlgeschlagenes_kommando_landet_mit_ausgabe_im_protokoll(tmp_path):
    from conftest import make_exe

    exe = make_exe(tmp_path / "fake-uv", "import sys\nprint('error: invalid peer certificate: UnknownIssuer')\nsys.exit(2)\n")
    with pytest.raises(runtime.InstallError):
        runtime._run([str(exe)], {}, lambda e: None, threading.Event(), "Pakete installieren")
    text = installlog.path().read_text("utf-8")
    assert "Pakete installieren" in text and "UnknownIssuer" in text and "Code 2" in text


# ----------------------------------------------------------------- API und Zustand

@pytest.fixture
def api():
    server.state.shoots.clear()
    server.state.install = None
    c = TestClient(server.app)
    yield c
    inst = server.state.install
    if inst:
        inst.cancel.set()
    server.state.install = None


def _wait(wanted, timeout=5):
    t = time.time()
    while time.time() - t < timeout:
        i = server.state.install
        if i and i.state in wanted:
            return i
        time.sleep(0.02)
    raise AssertionError(f"{wanted} nicht erreicht: {server.state.install and server.state.install.state}")


BODY = {"accept_licence": True}


def test_fehler_der_installation_stehen_in_der_antwort_und_im_protokoll(api, monkeypatch):
    def fake(passes, cfg, progress, cancel):
        progress({"step": "runtime", "label": "Laufzeit laden: uv", "done": 0, "total": None})
        raise runtime.InstallError("Laufzeit laden: uv: Kein Download möglich (CERTIFICATE_VERIFY_FAILED)")

    monkeypatch.setattr(installer, "run", fake)
    assert api.post("/api/models/install", json=BODY).status_code == 200
    _wait({"fehler"})
    models = api.get("/api/models").json()
    assert models["install"]["state"] == "fehler"
    assert "CERTIFICATE_VERIFY_FAILED" in models["install"]["error"]
    assert models["install"]["log"] == str(installlog.path())
    assert models["install_log"] == str(installlog.path())
    text = installlog.path().read_text("utf-8")
    assert "Laufzeit laden: uv" in text and "CERTIFICATE_VERIFY_FAILED" in text and "Traceback" in text
    assert "Installation beendet: fehler" in text
    assert "zertifikate:" in text and "ssl_standard:" in text           # Kopf mit der Lage der Zertifikate


def test_sofortiger_fehler_kommt_ueber_den_ereignisstrom_an(api, monkeypatch):
    """Scheitert die Installation, bevor die Oberflaeche sich verbindet, liefert der Strom beim Verbinden
    den Endstand (und endet): wer sich nach dem Klick sofort anhaengt, verpasst nichts."""
    def fake(*a):
        raise runtime.InstallError("sofort kaputt")

    monkeypatch.setattr(installer, "run", fake)
    api.post("/api/models/install", json=BODY)
    _wait({"fehler"})
    with api.stream("GET", "/api/models/install/events") as s:
        events = [json.loads(ln[5:]) for ln in s.iter_lines() if ln.startswith("data:")]
    assert len(events) == 1 and events[0]["state"] == "fehler" and events[0]["error"] == "sofort kaputt"


def test_unerwartete_ausnahmen_enden_als_fehler_nicht_als_laeuft(api, monkeypatch):
    for exc in (KeyError("x"), MemoryError(), SystemExit(3)):
        def fake(*a, exc=exc):
            raise exc

        monkeypatch.setattr(installer, "run", fake)
        server.state.install = None
        api.post("/api/models/install", json=BODY)
        i = _wait({"fehler"})
        assert i.error and type(exc).__name__ in i.error
        events_state = api.get("/api/models").json()["install"]["state"]
        assert events_state == "fehler"
    assert "Traceback" in installlog.path().read_text("utf-8")


def test_fehler_ohne_text_zeigt_wenigstens_den_typ(api, monkeypatch):
    monkeypatch.setattr(installer, "run", lambda *a: (_ for _ in ()).throw(ValueError()))
    api.post("/api/models/install", json=BODY)
    assert _wait({"fehler"}).error == "ValueError"


def test_abgelehnte_installation_steht_im_protokoll(api, monkeypatch):
    r = api.post("/api/models/install", json={"accept_licence": False})
    assert r.status_code == 400
    monkeypatch.setattr(installer, "run", lambda p, c, progress, cancel: cancel.wait(5) or {})
    assert api.post("/api/models/install", json=BODY).status_code == 200
    r = api.post("/api/models/install", json=BODY)
    assert r.status_code == 409 and "läuft schon" in r.json()["detail"]
    text = installlog.path().read_text("utf-8")
    assert "abgelehnt (400)" in text and "abgelehnt (409)" in text


def test_vorbereitung_die_scheitert_ist_ein_text_kein_nackter_500er(api, monkeypatch):
    monkeypatch.setattr(installer, "pass_names", lambda p: (_ for _ in ()).throw(OSError("Platte weg")))
    r = api.post("/api/models/install", json=BODY)
    assert r.status_code == 500 and "Platte weg" in r.json()["detail"]
    assert "Platte weg" in installlog.path().read_text("utf-8")


# ----------------------------------------------------------------- Oberflaeche

HTML = (ROOT / "fotocull" / "static" / "index.html").read_text("utf-8")


def test_oberflaeche_haengt_sich_nach_dem_start_sofort_an_den_strom():
    start = HTML.index("veil.querySelector('#iStart').onclick")
    block = HTML[start:HTML.index("// ---", start)]
    post = block.index("'/api/models/install', {method:'POST'")
    assert block.index("folgeInstallation();", post) < block.index("setTimeout(", post)


def test_oberflaeche_zeigt_fehler_dauerhaft_in_karte_und_dialog():
    assert 'id="installFehler"' in HTML and "m.install.error" in HTML and "m.install.log" in HTML
    assert 'id="iFehler"' in HTML
    catch = HTML[HTML.index("// Abgelehnt (400/409)"):]
    assert "box.textContent = e.message" in catch.split("return;")[0]


def test_stromabriss_ist_nicht_still():
    onerror = HTML[HTML.index("src.onerror"):]
    onerror = onerror[:onerror.index("};")]
    assert "ladeModelle()" in onerror and "toast(" in onerror


# ----------------------------------------------------------------- fotocull diag

def test_diag_nennt_zertifikatspfade_uv_und_laufzeit(capsys, monkeypatch):
    installlog.write("Probezeile")
    assert cli.main(["diag"]) == 0
    out = capsys.readouterr().out
    for key in ("openssl_cafile:", "openssl_cafile_exists:", "certifi_cafile:", "uv_target:",
                "laufzeit:", "install_log:", "frozen:", "Probezeile"):
        assert key in out


def test_diag_https_meldet_zertifikatsfehler_mit_exit_code(capsys, monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen",
                        lambda *a, **k: (_ for _ in ()).throw(ssl.SSLCertVerificationError("CERTIFICATE_VERIFY_FAILED")))
    assert cli.main(["diag", "--https", "https://x.example/"]) == 1
    assert "FEHLER SSLCertVerificationError" in capsys.readouterr().out
