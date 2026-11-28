"""MCP-Server: Netz, Fortschritt, JSON-RPC-Raender, Signale, Sperren und das Textmodell
(Befunde der Pruefung des MCP-Servers)."""

from __future__ import annotations

import json
import os
import signal
import socket
import sys
import threading
import time
import types
from pathlib import Path

import numpy as np
import pytest

from fotocull import cli, config, db, lock, mcpserver, measure, runtime, server, zeroshot
from fotocull.measure import base
from fotocull.measure.base import Pass
from fotocull.mcpserver import Tool

from test_dng import fake, make_shoot  # noqa: F401 - Fixture und Hilfe der DNG-Tests
from test_mcpserver import Client, Pipe, data, holder, home, initialize, probe  # noqa: F401


def call(pipe: Pipe, name: str, args: dict, **meta) -> dict:
    params = {"name": name, "arguments": args}
    if meta:
        params["_meta"] = meta
    pipe.server.handle_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                        "params": params}))
    pipe.server.shutdown(grace=60)
    return pipe.replies()[-1]["result"]


# ------------------------------------------------------------------ Befund 1: kein Netz

def _fake_registry(monkeypatch, seen: list):
    """Ein Durchgang, der laedt wie die echten: ``local_files_only=self._offline``. Ohne
    Offline-Zustand ginge er ins Netz (Hugging Face), und das ist im Test gesperrt."""
    class Hub(Pass):
        name = "tonal"
        model_id = "fake-hub"
        columns = ("dynamic_range", "contrast")
        batch = 2

        def load(self, device):
            seen.append(("load", self._offline, dict(self.options)))
            with base.offline_guard(self._offline):
                if not self._offline:                    # from_pretrained(local_files_only=False)
                    socket.create_connection(("huggingface.co", 443), timeout=1)

        def run(self, images):
            return [{"dynamic_range": 0.5, "contrast": 0.5}] * len(images)

    monkeypatch.setitem(measure.REGISTRY, "tonal", Hub)
    monkeypatch.setattr(measure, "mode", lambda: "inprocess")
    monkeypatch.setattr(measure.device_mod, "pick", lambda: measure.device_mod.Device())


def test_messen_ueber_den_mcp_server_geht_nie_ins_netz(previews, monkeypatch):
    shoot, con, ids = previews
    attempts = []

    def blocked(*a, **k):
        attempts.append(a)
        raise OSError("Netz gesperrt")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    seen: list = []
    _fake_registry(monkeypatch, seen)

    pipe = Pipe(offline=False)                   # auch ohne --offline
    result = call(pipe, "measure", {"shoot": str(shoot), "passes": ["tonal"]})
    out = data(result)
    assert out["result"]["modelled"] == 4 and not out["notes"], out
    assert not attempts, "es wurde ein Netzzugriff versucht"
    (kind, offline, options), = seen
    assert offline is True and options["offline"] is True


def test_jedes_shooting_des_servers_ist_offline(shoot, previews):
    """Das Flag sperrt Installation und Download und geht an den Worker der Laufzeit."""
    from fotocull.measure import _remote_cfg

    for offline in (False, True):
        opened = mcpserver._open(mcpserver.Call(1, offline, None), {"shoot": str(shoot)}, need_index=False)
        assert opened.cfg["offline"] is True
        assert _remote_cfg(opened.cfg)["offline"] is True


def test_die_echten_durchgaenge_laden_nur_lokal(tmp_path):
    """Die Ladeaufrufe (embedding, saliency, vlm_tags) geben ``local_files_only=self._offline``
    weiter; ``_offline`` ist ausser im ausdruecklichen Herunterladen immer wahr."""
    for cls in measure.REGISTRY.values():
        assert cls(tmp_path, {})._offline is True, cls.name
    from fotocull.measure import embedding, saliency, vlm_tags

    for module in (embedding, saliency, vlm_tags):
        source = Path(module.__file__).read_text("utf-8")
        assert "local_files_only=False" not in source
        assert "local_files_only" in source


# ------------------------------------------------------------------ Befund 6: Fortschritt

def test_fortschritt_steigt_streng(tmp_path, monkeypatch, fake):          # noqa: F811
    root = make_shoot(tmp_path, n=6)
    config.save(root / "fotocull.toml", "dng", {"converter": str(fake.path), "batch": 3})
    monkeypatch.setenv("FAKE_DNG_SLEEP", "1.2")          # die Warteschleife meldet mehrmals dasselbe
    monkeypatch.setattr(mcpserver, "PROGRESS_INTERVAL", 0.0)
    pipe = Pipe()
    result = call(pipe, "scan", {"shoot": str(root)}, progressToken="t")
    assert not result["isError"], result
    notes = [m["params"] for m in pipe.replies() if m.get("method") == "notifications/progress"]
    values = [n["progress"] for n in notes]
    assert len(values) >= 5, values
    assert all(b > a for a, b in zip(values, values[1:])), values        # streng, nie dasselbe
    assert all(n["total"] >= n["progress"] for n in notes)


def test_neuer_abschnitt_wiederholt_den_alten_wert_nicht(monkeypatch):
    sent = []
    c = mcpserver.Call(1, False, sent.append, token="t")
    monkeypatch.setattr(mcpserver, "PROGRESS_INTERVAL", 0.0)
    for done in (0, 3, 6, 6):                                  # Abschnitt 1
        c.progress(done, 6, "a")
    for done in (0, 0, 2, 5):                                  # Abschnitt 2 beginnt bei 0
        c.progress(done, 5, "b")
    values = [m["params"]["progress"] for m in sent]
    assert values == [0, 3, 6, 8, 11], values


# ------------------------------------------------------------------ Befund 11: NaN

def test_nan_wird_zu_null_und_die_zeile_ist_gueltiges_json():
    def nan(call_, args):
        return {"a": float("nan"), "b": [float("inf"), -float("inf"), 1.5],
                "c": np.float32("nan"), "d": np.float64(2.5), "e": np.int64(3)}

    mcpserver.TOOLS["nan"] = Tool("nan", "nan", {}, (), nan)
    try:
        pipe = Pipe()
        reply, = pipe.send("tools/call", {"name": "nan", "arguments": {}})
    finally:
        del mcpserver.TOOLS["nan"]
    line = pipe.out.getvalue().decode().strip()
    json.loads(line, parse_constant=lambda c: pytest.fail(f"{c} in der Ausgabe"))
    assert "NaN" not in line and "Infinity" not in line
    assert reply["result"]["structuredContent"] == {"a": None, "b": [None, None, 1.5], "c": None,
                                                    "d": 2.5, "e": 3}


# ------------------------------------------------------------------ Befund 12: JSON-RPC

def test_nachricht_ohne_id_bekommt_nie_eine_antwort():
    pipe = Pipe()
    for method in (5, None, [], {"a": 1}, True):
        assert pipe.send("", raw=json.dumps({"jsonrpc": "2.0", "method": method})) == []
    assert pipe.send("", raw=json.dumps({"jsonrpc": "2.0"})) == []
    assert pipe.send("", raw=json.dumps({"jsonrpc": "2.0", "id": 4, "result": {}})) == []   # Antwort des Clients
    # Mit gueltiger id aber ohne method: ein Fehler.
    reply, = pipe.send("", raw=json.dumps({"jsonrpc": "2.0", "id": 4, "method": 7}))
    assert reply["error"]["code"] == -32600 and reply["id"] == 4


@pytest.mark.parametrize("bad", [[1], {"a": 1}, True, False, None, float("nan")])
def test_ungueltige_id_ist_ein_fehler_mit_id_null(bad):
    pipe = Pipe()
    raw = json.dumps({"jsonrpc": "2.0", "id": bad, "method": "ping"})
    reply, = pipe.send("", raw=raw)
    assert reply["error"]["code"] == -32600 and reply["id"] is None
    assert pipe.send("ping", id="text")[0]["id"] == "text"          # Text und Zahlen gelten
    assert pipe.send("ping", id=0)[0]["id"] == 0


def test_sammelanfrage_array_rein_array_raus():
    pipe = Pipe()
    batch = [{"jsonrpc": "2.0", "id": 1, "method": "ping"},
             {"jsonrpc": "2.0", "method": "notifications/initialized"},
             {"jsonrpc": "2.0", "id": "x", "method": "gibt/es/nicht"},
             5,
             {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    out = pipe.send("", raw=json.dumps(batch))
    assert len(out) == 1 and isinstance(out[0], list)
    by_id = {m["id"]: m for m in out[0] if m["id"] is not None}
    assert by_id[1]["result"] == {} and by_id["x"]["error"]["code"] == -32601
    assert len(by_id[2]["result"]["tools"]) == 15
    invalid, = [m for m in out[0] if m["id"] is None]
    assert invalid["error"]["code"] == -32600 and len(out[0]) == 4      # die Benachrichtigung fehlt


def test_sammelanfrage_nur_benachrichtigungen_ohne_ausgabe_und_leere_ist_ein_fehler():
    pipe = Pipe()
    assert pipe.send("", raw=json.dumps([{"jsonrpc": "2.0", "method": "notifications/initialized"},
                                         {"jsonrpc": "2.0", "method": "notifications/cancelled",
                                          "params": {"requestId": 3}}])) == []
    reply, = pipe.send("", raw="[]")
    assert reply["error"]["code"] == -32600 and reply["id"] is None


def test_sammelanfrage_mit_werkzeug_antwortet_erst_wenn_alles_fertig_ist(shoot):
    gate = threading.Event()

    def slow(call_, args):
        gate.wait(10)
        return {"ok": True}

    mcpserver.TOOLS["gate"] = Tool("gate", "gate", {}, (), slow)
    try:
        pipe = Pipe()
        pipe.server.handle_line(json.dumps([
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "gate", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"}]))
        time.sleep(0.2)
        assert pipe.replies() == [], "noch kein Antwort-Array, solange das Werkzeug laeuft"
        gate.set()
        pipe.server.shutdown()
    finally:
        del mcpserver.TOOLS["gate"]
    out, = pipe.replies()
    assert sorted(m["id"] for m in out) == [1, 2]
    assert json.loads(next(m for m in out if m["id"] == 1)["result"]["content"][0]["text"]) == {"ok": True}


def test_zweite_anfrage_mit_laufender_id_ist_ein_fehler_die_erste_bleibt():
    gate = threading.Event()
    mcpserver.TOOLS["gate"] = Tool("gate", "gate", {}, (), lambda c, a: gate.wait(10) and {"first": True})
    try:
        pipe = Pipe()
        msg = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "gate", "arguments": {}}}
        pipe.server.handle_line(json.dumps(msg))
        time.sleep(0.1)
        pipe.server.handle_line(json.dumps(msg))                      # dieselbe id, noch in Arbeit
        second, = pipe.replies()
        assert second["id"] == 7 and second["error"]["code"] == -32600
        assert 7 in pipe.server._calls and not pipe.server._calls[7].cancel.is_set()
        gate.set()
        pipe.server.shutdown()
    finally:
        del mcpserver.TOOLS["gate"]
    first = pipe.replies()[1]
    assert first["id"] == 7 and json.loads(first["result"]["content"][0]["text"]) == {"first": True}
    # Nach der Antwort darf die id wieder benutzt werden.
    assert pipe.send("ping", id=7)[0]["result"] == {}


# ------------------------------------------------------------------ Befund 13: Signale

def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:                                  # ein Zombie zaehlt als tot
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except OSError:
        return True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-Signale")
def test_sigterm_beendet_den_server_und_den_dng_converter(tmp_path, home, fake, monkeypatch):  # noqa: F811
    root = make_shoot(tmp_path, n=6)
    config.save(root / "fotocull.toml", "dng", {"converter": str(fake.path), "batch": 3})
    monkeypatch.setenv("FAKE_DNG_SLEEP", "120")
    client = Client([sys.executable, "-m", "fotocull.cli", "mcp"], home)
    try:
        initialize(client)
        client.start("tools/call", {"name": "scan", "arguments": {"shoot": str(root)}})
        deadline = time.monotonic() + 40
        while not fake.calls():
            assert time.monotonic() < deadline, "der Converter startete nicht"
            time.sleep(0.1)
        child = fake.calls()[0]["pid"]
        assert _alive(child)
        client.proc.send_signal(signal.SIGTERM)
        assert client.proc.wait(timeout=20) == 128 + signal.SIGTERM
        deadline = time.monotonic() + 10
        while _alive(child):
            assert time.monotonic() < deadline, "der Converter lebt noch"
            time.sleep(0.1)
    finally:
        client.close()
    assert all(json.loads(line)["jsonrpc"] == "2.0" for line in client.lines)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-Signale")
def test_sigint_bricht_ein_laufendes_werkzeug_ab_und_beendet(probe):
    probe.start("tools/call", {"name": "slow", "arguments": {"steps": 600}})
    time.sleep(0.5)
    started = time.monotonic()
    probe.proc.send_signal(signal.SIGINT)
    assert probe.proc.wait(timeout=20) == 128 + signal.SIGINT
    assert time.monotonic() - started < 10


def test_signale_werden_eingebaut_und_ein_fehlender_kanal_stoert_nicht(monkeypatch):
    got = {}
    stub = types.SimpleNamespace(SIGTERM=15, SIGINT=2, SIGBREAK=21)

    def fake_signal(num, handler):
        if num == 21:
            raise OSError("nicht unterstuetzt")
        got[num] = handler

    stub.signal = fake_signal
    monkeypatch.setattr(mcpserver, "signal", stub)
    pipe = Pipe()
    mcpserver._install_signals(pipe.server)
    assert set(got) == {15, 2}
    with pytest.raises(mcpserver.Terminated):
        got[15](15, None)
    assert pipe.server._terminating
    got[2](2, None)                                    # ein zweites Signal aendert nichts


def test_kill_all_beendet_gemerkte_gruppen(tmp_path):
    import subprocess

    proc = runtime.track(subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                          **runtime.group_kwargs()))
    assert proc.poll() is None
    assert runtime.kill_all(2.0) == 1
    assert proc.poll() is not None
    assert runtime.kill_all(2.0) == 0


# ------------------------------------------------------------------ Befund 4: Arbeitsweise unter der Sperre

def test_arbeitsweise_der_werkzeuge_wird_erst_unter_der_sperre_gesetzt(shoot, holder):    # noqa: F811
    other = holder("shoot", shoot)
    pipe = Pipe()
    for name, args in (("set_genre", {"genre": "portrait"}), ("scan", {"genre": "portrait"})):
        result = call(pipe, name, {"shoot": str(shoot), **args})
        assert result["isError"] and "läuft schon" in result["content"][0]["text"], name
        assert not (shoot / "fotocull.toml").exists(), name
    other.stdin.close()
    other.wait(timeout=20)
    result = call(pipe, "set_genre", {"shoot": str(shoot), "genre": "portrait"})
    assert data(result)["genre"] == "portrait" and "portrait" in (shoot / "fotocull.toml").read_text()


def test_export_schreibt_nicht_in_ein_gesperrtes_shooting(previews, holder):                # noqa: F811
    shoot, con, ids = previews
    con.execute("INSERT INTO decision (image_id, tier, source) VALUES (?, 'highlight', 'human')", (ids[0],))
    con.commit()
    other = holder("shoot", shoot)
    pipe = Pipe()
    assert data(call(pipe, "export_xmp", {"shoot": str(shoot)}))["dry_run"] is True       # Probelauf: ohne Sperre
    busy = call(pipe, "export_xmp", {"shoot": str(shoot), "write": True})
    assert busy["isError"] and "läuft schon" in busy["content"][0]["text"]
    assert not list(shoot.rglob("*.xmp"))
    other.stdin.close()
    other.wait(timeout=20)
    assert not call(pipe, "export_xmp", {"shoot": str(shoot), "write": True})["isError"]
    assert len(list(shoot.rglob("*.xmp"))) == 1


# ------------------------------------------------------------------ Befund 16: Textmodell

def test_suche_gibt_busy_wenn_eine_messung_laeuft(previews, holder, monkeypatch):               # noqa: F811
    shoot, con, ids = previews
    monkeypatch.setattr(server, "search_tiles", lambda *a, **k: [])
    pipe = Pipe()
    assert data(call(pipe, "search", {"shoot": str(shoot), "query": "ring"}))["images"] == []
    other = holder("models")
    busy = call(pipe, "search", {"shoot": str(shoot), "query": "ring"})
    assert busy["isError"] and "Messung oder Installation" in busy["content"][0]["text"]
    other.stdin.close()
    other.wait(timeout=20)
    assert not call(pipe, "search", {"shoot": str(shoot), "query": "ring"})["isError"]


def test_textmodell_wird_nach_leerlauf_freigegeben(previews, monkeypatch):
    shoot, con, ids = previews
    released = []
    monkeypatch.setattr(measure, "release_text", lambda: released.append(time.monotonic()))
    monkeypatch.setattr(server, "search_tiles", lambda *a, **k: [])
    monkeypatch.setattr(mcpserver, "TEXT_IDLE", 0.4)
    pipe = Pipe()
    started = time.monotonic()
    call(pipe, "search", {"shoot": str(shoot), "query": "a"})
    time.sleep(0.25)
    call(pipe, "search", {"shoot": str(shoot), "query": "b"})          # setzt die Uhr zurueck
    time.sleep(0.25)
    assert not released, "noch innerhalb der Leerlaufzeit nach der zweiten Suche"
    deadline = time.monotonic() + 5
    while not released:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert len(released) == 1 and released[0] - started >= 0.6
    mcpserver._text_idle.cancel()


def test_ende_des_servers_stoppt_die_uhr(previews, monkeypatch):
    shoot, con, ids = previews
    released = []
    monkeypatch.setattr(measure, "release_text", lambda: released.append(1))
    monkeypatch.setattr(server, "search_tiles", lambda *a, **k: [])
    monkeypatch.setattr(mcpserver, "TEXT_IDLE", 0.2)
    pipe = Pipe()
    call(pipe, "search", {"shoot": str(shoot), "query": "a"})
    pipe.server.shutdown()
    time.sleep(0.5)
    assert not released


def test_bewertung_nimmt_die_modellsperre_wenn_sie_das_textmodell_laedt(previews, monkeypatch, holder):  # noqa: F811
    shoot, con, ids = previews
    held, released = [], []
    monkeypatch.setattr(measure, "release_text", lambda: released.append(1))

    def stage(job, shoot_, params, create=True):
        held.append(lock.is_held(lock.models_path()))
        job.result = {"scored": 0}

    monkeypatch.setattr(server, "execute_stage", stage)
    pipe = Pipe()
    # Ohne Textvektoren im Cache wird das Modell geladen: Sperre, danach freigeben.
    assert not call(pipe, "score", {"shoot": str(shoot)})["isError"]
    assert held == [True] and released == [1]
    # Mit ihnen laedt nichts: keine Sperre, nichts freizugeben.
    cache = zeroshot._cache_file(measure.Embedding.model_id)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(b"x")
    assert not call(pipe, "score", {"shoot": str(shoot)})["isError"]
    assert held == [True, False] and released == [1]
    # Laeuft anderswo eine Messung und das Modell muesste geladen werden: Busy.
    cache.unlink()
    other = holder("models")
    busy = call(pipe, "score", {"shoot": str(shoot)})
    assert busy["isError"] and "Messung oder Installation" in busy["content"][0]["text"]
    other.stdin.close()
    other.wait(timeout=20)


# ------------------------------------------------------------------ Befund 14: Einstieg des Bundles

def test_bundle_mit_offline_mcp_startet_den_server_nicht_das_fenster(monkeypatch):
    import importlib.util

    from fotocull import app as app_mod

    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("fotocull_app", root / "packaging" / "fotocull_app.py")
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    started = []
    monkeypatch.setattr(mcpserver, "main", lambda offline=False, stdin=None: started.append(offline) or 0)
    monkeypatch.setattr(app_mod, "run", lambda *a, **k: pytest.fail("kein Fenster fuer `--offline mcp`"))
    monkeypatch.setattr(sys, "argv", ["fotocull", "--offline", "mcp"])
    assert entry.main() == 0
    monkeypatch.setattr(sys, "argv", ["fotocull", "mcp", "--offline"])
    assert entry.main() == 0
    monkeypatch.setattr(sys, "argv", ["fotocull", "mcp"])
    assert entry.main() == 0
    assert started == [True, True, False]
    assert cli.main(["--offline", "mcp"]) == 0
