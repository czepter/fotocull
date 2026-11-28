"""Windows-Besonderheiten, soweit sie sich ohne Windows pruefen lassen (``sys.platform`` und
Bausteine vorgetaeuscht) und, wo sie echt laufen, auf Windows selbst."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from conftest import build_arw, make_jpeg
from fotocull import config, db, dng, export, index, mcpserver, pathutil, plattform, runtime, server

WIN = sys.platform == "win32"


def als_windows(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")


# ------------------------------------------------------------ Pfade

def test_pfadschluessel_ist_auf_posix_die_aufgeloeste_schreibweise(tmp_path):
    a = tmp_path / "Shoot"
    a.mkdir()
    assert pathutil.canonical(a) == a.resolve()
    assert pathutil.path_key(a) == str(a.resolve()) or WIN
    assert pathutil.same_path(a, a / ".." / "Shoot")


@pytest.mark.skipif(not WIN, reason="Schreibweise zaehlt nur auf einem Dateisystem, das sie ignoriert")
def test_unter_windows_ist_die_schreibweise_egal_und_laufwerke_bleiben(tmp_path):
    a = tmp_path / "Shoot"
    a.mkdir()
    assert pathutil.same_path(str(a).upper(), str(a).lower())
    assert pathutil.canonical(a).drive == a.drive                # kein Umweg ueber UNC
    assert db.shoot_id(a) == db.shoot_id(Path(str(a).upper()))


def test_kennung_des_shootings_folgt_dem_schluessel(tmp_path, monkeypatch):
    a = tmp_path / "S"
    a.mkdir()
    monkeypatch.setattr(pathutil.os.path, "normcase", lambda p: p.lower())     # wie unter Windows
    assert db.shoot_id(a) == db.shoot_id(Path(str(a).upper().replace("/TMP", "/tmp")))


def test_rel_path_ist_immer_mit_schraegstrich(shoot):
    con = db.connect(shoot)
    index.run(shoot, con, config.load(shoot))
    paths = [r[0] for r in con.execute("SELECT rel_path FROM image")]
    assert paths and all("\\" not in p for p in paths)
    assert any(p.startswith("01 Trauung/") for p in paths)


def test_phase_und_skip_ohne_beachtung_der_schreibweise(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "name_key", lambda s: s.lower())                  # wie unter Windows
    cfg = config.load()
    first = cfg["index"]["phaseless_folders"][0]
    assert index.phase_of(Path(first.upper()) / "x.ARW", cfg) is None
    skip = cfg["index"]["skip_folder_prefixes"][0]
    root = tmp_path / "s"
    (root / (skip.upper() + "alt")).mkdir(parents=True)
    build_arw(root / (skip.upper() + "alt") / "A.ARW", make_jpeg(seed=1))
    build_arw(root / "B.ARW", make_jpeg(seed=2))
    assert [p.name for p in index.find_raws(root, cfg)] == ["B.ARW"]


def test_gross_und_kleinbuchstaben_der_endung_zaehlen_ein_raw_nur_einmal(tmp_path):
    root = tmp_path / "s"
    root.mkdir()
    build_arw(root / "A.ARW", make_jpeg(seed=1))
    build_arw(root / "b.arw", make_jpeg(seed=2))
    build_arw(root / "C.Arw", make_jpeg(seed=3))
    assert sorted(p.name for p in index.find_raws(root, config.load())) == ["A.ARW", "C.Arw", "b.arw"]


def test_offenes_shooting_wird_ohne_beachtung_der_schreibweise_gefunden(shoot, monkeypatch):
    monkeypatch.setattr(pathutil.os.path, "normcase", lambda p: p.lower())
    state = server.State()
    first = state.open(shoot)
    assert state.open(Path(str(shoot).upper().replace("/TMP", "/tmp"))) is first
    assert len(state.shoots) == 1


# ------------------------------------------------------------ replace_file

def test_replace_wiederholt_unter_windows_bis_das_ziel_frei_ist(tmp_path, monkeypatch):
    als_windows(monkeypatch)
    monkeypatch.setattr(pathutil, "REPLACE_RETRY_STEP", 0.01)
    src, dst = tmp_path / "a.tmp", tmp_path / "a.xmp"
    src.write_text("neu")
    real, calls = os.replace, []

    def flaky(a, b):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("in Benutzung")
        real(a, b)

    monkeypatch.setattr(os, "replace", flaky)
    pathutil.replace_file(src, dst)
    assert len(calls) == 3 and dst.read_text() == "neu"


def test_replace_gibt_nach_der_frist_eine_klare_meldung(tmp_path, monkeypatch):
    als_windows(monkeypatch)
    monkeypatch.setattr(pathutil, "REPLACE_RETRY_SECONDS", 0.05)
    monkeypatch.setattr(pathutil, "REPLACE_RETRY_STEP", 0.01)
    monkeypatch.setattr(os, "replace", lambda a, b: (_ for _ in ()).throw(PermissionError("x")))
    with pytest.raises(pathutil.FileBusy, match="A.xmp ist in Benutzung.*Lightroom"):
        pathutil.replace_file(tmp_path / "t", tmp_path / "A.xmp")


def test_replace_wiederholt_auf_posix_nicht(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(os, "replace", lambda a, b: (calls.append(1), (_ for _ in ()).throw(PermissionError("x")))[1])
    with pytest.raises(PermissionError):
        pathutil.replace_file(tmp_path / "t", tmp_path / "u")
    assert calls == [1] or WIN


def test_export_ueberspringt_eine_von_lightroom_gehaltene_sidecar_mit_hinweis(shoot, monkeypatch):
    from test_sperren import BESTEHEND, _decide

    con = _decide(shoot, ["A.ARW"])
    (shoot / "A.xmp").write_text(BESTEHEND)

    def busy(src, dst):
        raise pathutil.FileBusy(f"{Path(dst).name} ist in Benutzung durch ein anderes Programm")

    monkeypatch.setattr(export, "replace_file", busy)
    result = export.run(shoot, con, dry_run=False)
    assert result.written == [] and result.merged == []
    assert result.skipped and "in Benutzung" in result.skipped[0][1]


def test_xmp_wird_ohne_wagenruecklauf_geschrieben(tmp_path):
    target = tmp_path / "A.xmp"
    export.write_atomic(target, "<a>\n<b/>\n</a>\n")
    assert b"\r" not in target.read_bytes()


# ------------------------------------------------------------ Konfiguration

def test_windows_pfade_ueberleben_das_zurueckschreiben_der_konfiguration(tmp_path):
    path = tmp_path / "fotocull.toml"
    exe = r"C:\Program Files\Adobe\Adobe DNG Converter\Adobe DNG Converter.exe"
    config.save(path, "dng", {"converter": exe})
    assert config.read_table(path, "dng")["converter"] == exe
    unc = r"\\nas\freigabe\Ärger \"x\""
    config.save(path, "dng", {"converter": unc})
    assert config.read_table(path, "dng")["converter"] == unc
    config.save(path, "dng", {"batch": 8, "flag": True})
    assert config.read_table(path, "dng")["converter"] == unc


# ------------------------------------------------------------ Konsole und Kanaele

def test_utf8_konsole_stellt_beide_ausgaben_um_nur_unter_windows(monkeypatch):
    class Stream:
        def __init__(self):
            self.got = None

        def reconfigure(self, **kw):
            self.got = kw

    out, err = Stream(), Stream()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    plattform.utf8_console()
    assert out.got is None and err.got is None or WIN                     # POSIX: nichts anfassen
    als_windows(monkeypatch)
    plattform.utf8_console()
    assert out.got == {"encoding": "utf-8", "errors": "replace"} and err.got == out.got
    monkeypatch.setattr(sys, "stdout", None)                              # GUI-Exe ohne Konsole
    plattform.utf8_console()


def test_binaermodus_wird_unter_windows_auf_beide_kanaele_gesetzt(monkeypatch):
    seen = []
    fake = types.ModuleType("msvcrt")
    fake.setmode = lambda fd, mode: seen.append((fd, mode)) or 0
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    plattform.binary_fd(1)
    assert seen == [] or WIN
    als_windows(monkeypatch)
    plattform.binary_fd(0)
    plattform.binary_fd(7)
    binary = getattr(os, "O_BINARY", 0x8000)
    assert seen[-2:] == [(0, binary), (7, binary)] or WIN


def test_mcp_main_setzt_den_binaermodus_vor_dem_verdoppeln(monkeypatch):
    calls = []
    monkeypatch.setattr(plattform, "binary_fd", lambda fd: calls.append(fd))
    monkeypatch.setattr(mcpserver, "_install_signals", lambda s: None)
    monkeypatch.setattr(mcpserver.McpServer, "serve", lambda self, src: 0)
    monkeypatch.setattr(os, "dup2", lambda a, b: None)
    real_dup, dups = os.dup, []
    monkeypatch.setattr(os, "dup", lambda fd: dups.append(fd) or real_dup(fd))
    monkeypatch.setattr(os, "fdopen", lambda fd, mode: io.BytesIO())
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    saved = sys.stdout
    try:
        assert mcpserver.main(stdin=None) == 0
    finally:
        sys.stdout = saved
    assert calls[:2] == [0, 1] and len(calls) == 4                      # 0, 1, dup(1), dup(0)


def test_mcp_ohne_stderr_schreibt_das_log_ins_leere(monkeypatch):
    opened = []
    monkeypatch.setattr(plattform, "binary_fd", lambda fd: None)
    monkeypatch.setattr(mcpserver, "_install_signals", lambda s: None)
    monkeypatch.setattr(mcpserver.McpServer, "serve", lambda self, src: 0)
    real_dup2 = os.dup2

    def dup2(a, b):
        if (a, b) == (2, 1):
            raise OSError("fd 2 ist zu")
        opened.append((a, b))

    monkeypatch.setattr(os, "dup2", dup2)
    monkeypatch.setattr(os, "fdopen", lambda fd, mode: io.BytesIO())
    saved = sys.stdout
    try:
        assert mcpserver.main(stdin=io.BytesIO()) == 0
    finally:
        sys.stdout = saved
    assert any(b == 1 for _a, b in opened)                                # fd 1 zeigt auf os.devnull
    assert real_dup2 is not None


# ------------------------------------------------------------ Explorer, WebView2

def test_ordner_zeigen_je_system(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: seen.append((cmd, kw)))
    monkeypatch.setattr(sys, "platform", "darwin")
    plattform.reveal(tmp_path)
    assert seen[-1][0] == ["open", "-R", str(tmp_path)]
    als_windows(monkeypatch)
    plattform.reveal(tmp_path)
    cmd, kw = seen[-1]
    assert cmd[0] == "explorer" and cmd[1].startswith("/select,") and cmd[1].endswith(os.path.normpath(tmp_path))
    assert kw["check"] is False                                           # explorer meldet auch Erfolg mit 1
    monkeypatch.setattr(sys, "platform", "linux")
    plattform.reveal(tmp_path)
    assert seen[-1][0][0] == "xdg-open"


def test_webview2_wird_nur_unter_windows_gesucht(monkeypatch):
    assert plattform.webview2_installed() is True or WIN
    als_windows(monkeypatch)
    keys = {}
    fake = types.ModuleType("winreg")
    fake.HKEY_LOCAL_MACHINE, fake.HKEY_CURRENT_USER = "HKLM", "HKCU"

    class Handle:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def open_key(hive, key):
        if (hive, key.split("\\")[0]) not in keys:
            raise FileNotFoundError(key)
        return Handle()

    fake.OpenKey = open_key
    fake.QueryValueEx = lambda handle, name: (keys["version"], 1)
    monkeypatch.setitem(sys.modules, "winreg", fake)
    keys["version"] = "130.0.2849.80"
    assert plattform.webview2_installed() is False                        # kein Schluessel
    keys[("HKLM", "SOFTWARE")] = True
    assert plattform.webview2_installed() is True
    keys["version"] = "0.0.0.0"
    assert plattform.webview2_installed() is False                        # Eintrag ohne Version


def test_ohne_webview2_oeffnet_sich_der_browser_mit_hinweis(monkeypatch):
    from fotocull import app as app_mod

    got = []
    monkeypatch.setattr(plattform, "webview2_installed", lambda: False)
    monkeypatch.setitem(sys.modules, "webview", types.SimpleNamespace(
        create_window=lambda *a, **k: pytest.fail("kein Fenster ohne WebView2"), start=lambda **k: None))
    monkeypatch.setattr(app_mod, "_browser", lambda port, grund, srv=None, thread=None: got.append(grund))
    monkeypatch.setattr(server, "migrate_recent", lambda: None)
    monkeypatch.setattr(server, "restore", lambda shoot: None)

    class Srv:
        def __init__(self, cfg):
            self.started = True

        def run(self):
            pass

    import uvicorn
    monkeypatch.setattr(uvicorn, "Server", Srv)
    app_mod.run(None, 8499)
    assert got and "WebView2" in got[0]


# ------------------------------------------------------------ DNG Converter

def test_dng_sucht_program_files_auch_auf_anderem_laufwerk(monkeypatch):
    monkeypatch.setenv("ProgramFiles", r"D:\Programme")
    cands = dng._windows_candidates()
    assert cands[0] == dng.WINDOWS and any(c.startswith("D:") or "Programme" in c for c in cands)
    assert len(cands) == len(set(cands))


def test_dng_wartet_unter_windows_auf_die_ausgabe(tmp_path, monkeypatch):
    """Der Prozess ist schon zu Ende, die DNGs entstehen noch: settle wartet, bis sie stabil sind."""
    monkeypatch.setattr(dng, "SETTLE_STEP", 0.02)
    monkeypatch.setattr(dng, "SETTLE_COMPLETE", 0.1)
    monkeypatch.setattr(dng, "SETTLE_QUIET", 0.3)
    tmp = tmp_path / "batch"
    tmp.mkdir()
    import threading

    def later():
        for name in ("A", "B"):
            time.sleep(0.15)
            (tmp / f"{name}.dng").write_bytes(b"x" * 10)

    t = threading.Thread(target=later)
    t.start()
    ticks = []
    started = time.monotonic()
    dng.settle(tmp, 2, ticks.append)
    t.join()
    assert time.monotonic() - started >= 0.3 and ticks[-1] == 2


def test_dng_settle_gibt_auf_wenn_eine_datei_fehlt(tmp_path, monkeypatch):
    monkeypatch.setattr(dng, "SETTLE_STEP", 0.02)
    monkeypatch.setattr(dng, "SETTLE_QUIET", 0.2)
    (tmp_path / "A.dng").write_bytes(b"x")
    started = time.monotonic()
    dng.settle(tmp_path, 3)
    assert 0.2 <= time.monotonic() - started < 3


def test_dng_abbruch_code_eines_windows_absturzes(tmp_path, monkeypatch):
    """0xC0000005 (Zugriffsverletzung) ist unter Windows das, was POSIX als Signal meldet."""
    monkeypatch.setattr(runtime, "is_windows", lambda: True)
    monkeypatch.setattr(dng, "settle", lambda *a, **k: None)
    root = tmp_path / "s"
    (root).mkdir()
    build_arw(root / "A.ARW", make_jpeg(seed=1))
    build_arw(root / "B.ARW", make_jpeg(seed=2))
    exe = tmp_path / "crash.exe"
    exe.write_bytes(b"x")

    class P:
        returncode = 0xC0000005
        pid = 1

        def poll(self):
            return self.returncode

    monkeypatch.setattr(dng, "converter_path", lambda cfg: exe)
    monkeypatch.setattr(dng, "_spawn", lambda cmd: P())
    cfg = config.load()
    got = dng.convert(root, [("A.ARW", root / "A.ARW"), ("B.ARW", root / "B.ARW")], cfg)
    assert all(isinstance(v, dng.LaunchFailed) and "Absturz" in str(v) for v in got.values())


# ------------------------------------------------------------ Sperre unter Windows

def test_sperre_liegt_hinter_dem_dateiende_und_auskunft_bleibt_lesbar(tmp_path):
    first = lock.FileLock(tmp_path / "x.lock", "belegt{halter}").acquire()
    try:
        assert (tmp_path / "x.lock").read_text().strip() == str(os.getpid())    # lesbar, auch von aussen
        with pytest.raises(lock.Busy, match=str(os.getpid())):
            lock.FileLock(tmp_path / "x.lock", "belegt{halter}").acquire()
    finally:
        first.release()


from fotocull import lock  # noqa: E402
