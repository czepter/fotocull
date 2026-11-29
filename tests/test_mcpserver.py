"""MCP-Server: Protokoll, Werkzeuge, stdout-Hygiene, Abbruch und die Sperren ueber Prozesse."""

from __future__ import annotations

import base64
import io
import json
import os
import queue
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fotocull import cli, db, lock, mcpserver, measure, server

ROOT = Path(__file__).resolve().parent.parent


# ------------------------------------------------------------------ Hilfen

class Client:
    """Ein echter Prozess, der das Protokoll auf stdin/stdout spricht."""

    def __init__(self, argv: list[str], home: Path) -> None:
        env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "PYTHONPATH": str(ROOT),
               "PYTHONUNBUFFERED": "1"}
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, env=env, cwd=ROOT)
        self.lines: list[str] = []                    # alles, was auf stdout kam, roh
        self.inbox: queue.Queue = queue.Queue()
        self.notifications: list[dict] = []
        self.stderr = b""
        self._next = 1
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()

    def _read(self) -> None:
        for raw in self.proc.stdout:
            line = raw.decode("utf-8")
            self.lines.append(line)
            self.inbox.put(json.loads(line))

    def _read_err(self) -> None:
        self.stderr = self.proc.stderr.read()

    def send(self, message: dict) -> None:
        self.proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def start(self, method: str, params: dict | None = None) -> int:
        request_id, self._next = self._next, self._next + 1
        self.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})
        return request_id

    def wait(self, request_id: int, timeout: float = 60) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            message = self.inbox.get(timeout=max(0.1, deadline - time.monotonic()))
            if "id" in message and message["id"] == request_id:
                return message
            if "id" not in message:
                self.notifications.append(message)

    def request(self, method: str, params: dict | None = None, timeout: float = 60) -> dict:
        return self.wait(self.start(method, params), timeout)

    def call(self, name: str, arguments: dict | None = None, **meta) -> dict:
        params: dict = {"name": name, "arguments": arguments or {}}
        if meta:
            params["_meta"] = meta
        return self.request("tools/call", params)["result"]

    def close(self) -> None:
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=20)
        except Exception:                             # noqa: BLE001
            self.proc.kill()
            self.proc.wait()


def initialize(client: Client) -> dict:
    result = client.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                           "clientInfo": {"name": "test", "version": "1"}})
    client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    return result


def data(result: dict) -> dict:
    assert not result["isError"], result
    return json.loads(result["content"][0]["text"])


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def cli_client(home):
    client = Client([sys.executable, "-m", "fotocull.cli", "mcp"], home)
    yield client
    client.close()


LAUNCHER = textwrap.dedent('''
    import os, sys, time
    from fotocull import mcpserver
    from fotocull.mcpserver import Tool

    def slow(call, args):
        n = args.get("steps", 40)
        for i in range(1, n + 1):
            time.sleep(0.05)
            call.progress(i, n, f"schritt {i}")
        return {"steps": n}

    def chatty(call, args):
        print("Lärm auf stdout")
        sys.stdout.write("noch mehr")
        os.system("echo kindprozess")
        os.write(1, b"roh auf fd 1\\n")
        return {"ok": True}

    def missing(call, args):
        raise FileNotFoundError("Ordner weg")

    def crash(call, args):
        raise KeyError("geheim")

    for name, fn in (("slow", slow), ("chatty", chatty), ("missing", missing), ("crash", crash)):
        mcpserver.TOOLS[name] = Tool(name, name, {"steps": {"type": "integer"}}, (), fn)
    raise SystemExit(mcpserver.main())
''')


@pytest.fixture
def probe(tmp_path, home):
    script = tmp_path / "launcher.py"
    script.write_text(LAUNCHER, "utf-8")
    client = Client([sys.executable, str(script)], home)
    initialize(client)
    yield client
    client.close()


class Pipe:
    """Der Server im Prozess, mit einem Puffer statt stdout, fuer reine Protokollfragen."""

    def __init__(self, offline: bool = False) -> None:
        self.out = io.BytesIO()
        self.server = mcpserver.McpServer(self.out, offline=offline)

    def send(self, method: str, params=None, id=1, raw: str | None = None) -> list[dict]:
        before = len(self.replies())
        if raw is None:
            message = {"jsonrpc": "2.0", "method": method}
            if id is not None:
                message["id"] = id
            if params is not None:
                message["params"] = params
            raw = json.dumps(message)
        self.server.handle_line(raw)
        self.server.shutdown()                        # Werkzeuge in Threads zu Ende kommen lassen
        return self.replies()[before:]

    def replies(self) -> list[dict]:
        return [json.loads(line) for line in self.out.getvalue().decode().splitlines()]


# ------------------------------------------------------------------ Protokoll

def test_version_wird_ausgehandelt():
    pipe = Pipe()
    for wanted in mcpserver.PROTOCOL_VERSIONS:
        reply, = pipe.send("initialize", {"protocolVersion": wanted})
        assert reply["result"]["protocolVersion"] == wanted
    reply, = pipe.send("initialize", {"protocolVersion": "1999-01-01"})
    result = reply["result"]
    assert result["protocolVersion"] == "2025-11-25"
    assert result["capabilities"] == {"tools": {}}
    assert result["serverInfo"] == {"name": "fotocull", "version": __import__("fotocull").__version__}
    assert "fotocull" in result["instructions"] and "Raw" in result["instructions"]


def test_fehler_codes_und_benachrichtigungen():
    pipe = Pipe()
    assert pipe.send("gibt/es/nicht")[0]["error"]["code"] == -32601
    assert pipe.send("tools/call", {"name": "gibt_es_nicht"})[0]["error"]["code"] == -32602
    assert pipe.send("tools/call", {"name": "list_shoots", "arguments": [1]})[0]["error"]["code"] == -32602
    assert pipe.send("tools/call", {"arguments": {}})[0]["error"]["code"] == -32602
    assert pipe.send("initialize", {})[0]["error"]["code"] == -32602
    assert pipe.send("ping", [1])[0]["error"]["code"] == -32602
    parse, = pipe.send("", raw="{kaputt")
    assert parse["error"]["code"] == -32700 and parse["id"] is None
    assert pipe.send("ping")[0]["result"] == {}
    # Benachrichtigungen (ohne id) bekommen nie eine Antwort, auch nicht die unbekannten.
    assert pipe.send("notifications/initialized", id=None) == []
    assert pipe.send("notifications/gibt_es_nicht", id=None) == []
    assert pipe.send("notifications/cancelled", {"requestId": 99}, id=None) == []
    assert pipe.send("", raw="   ") == []


def test_tools_list_hat_schemas_und_hinweise():
    reply, = Pipe().send("tools/list")
    tools = {t["name"]: t for t in reply["result"]["tools"]}
    assert set(tools) == {
        "list_shoots", "shoot_status", "set_genre", "scan", "measure", "score", "select",
        "list_images", "get_image", "get_preview", "search", "similar", "set_decision",
        "export_xmp", "models_status"}
    for tool in tools.values():
        assert tool["inputSchema"]["additionalProperties"] is False
        assert tool["inputSchema"]["type"] == "object" and tool["description"]
        assert set(tool["annotations"]) >= {"readOnlyHint", "destructiveHint", "idempotentHint"}
        assert set(tool["inputSchema"]["required"]) <= set(tool["inputSchema"]["properties"])
    assert tools["list_images"]["annotations"]["readOnlyHint"] is True
    assert tools["export_xmp"]["annotations"]["destructiveHint"] is True
    # Nichts, womit ein Agent Modelle installieren oder laden koennte.
    assert not {"install_models", "download_models"} & set(tools)


def test_ungueltige_argumente_sind_ein_werkzeugfehler_kein_protokollfehler(shoot):
    pipe = Pipe()
    for args in ({}, {"shoot": str(shoot), "unbekannt": 1}, {"shoot": str(shoot), "image_id": "1"},
                 {"shoot": str(shoot), "image_id": 0}):
        reply, = pipe.send("tools/call", {"name": "get_image", "arguments": args})
        assert reply["result"]["isError"] is True
    reply, = pipe.send("tools/call", {"name": "get_preview", "arguments": {
        "shoot": str(shoot), "image_id": 1, "max_edge": 4096}})
    assert reply["result"]["isError"] and "höchstens 2048" in reply["result"]["content"][0]["text"]


def test_werkzeugfehler_ist_iserror_ohne_traceback(tmp_path, capsys):
    pipe = Pipe()
    reply, = pipe.send("tools/call", {"name": "shoot_status", "arguments": {
        "shoot": str(tmp_path / "gibt-es-nicht")}})
    result = reply["result"]
    assert result["isError"] is True
    assert "existiert nicht" in result["content"][0]["text"]
    reply, = pipe.send("tools/call", {"name": "list_images", "arguments": {"shoot": str(tmp_path)}})
    assert reply["result"]["isError"] and "scan" in reply["result"]["content"][0]["text"]
    assert "Traceback" not in json.dumps(reply)


# ------------------------------------------------------------------ Prozess: Rundlauf

def test_rundlauf_ueber_den_echten_prozess(cli_client, shoot, tmp_path):
    client = cli_client
    init = initialize(client)["result"]
    assert init["protocolVersion"] == "2025-06-18" and init["serverInfo"]["name"] == "fotocull"
    tools = client.request("tools/list")["result"]["tools"]
    assert len(tools) == 15

    status = data(client.call("shoot_status", {"shoot": str(shoot)}))
    assert status["indexed"] is False and status["raws_on_disk"] == 6
    assert data(client.call("set_genre", {"shoot": str(shoot), "genre": "portrait"}))["genre"] == "portrait"
    assert client.call("set_genre", {"shoot": str(shoot), "genre": "oper"})["isError"]

    scan = client.call("scan", {"shoot": str(shoot)}, progressToken="p1")
    summary = data(scan)
    assert summary["stage"] == "scan" and summary["result"]["indexed"] == 6
    assert scan["structuredContent"]["result"]["indexed"] == 6
    progress = [n["params"] for n in client.notifications
                if n["method"] == "notifications/progress"]
    assert progress and all(p["progressToken"] == "p1" for p in progress)
    values = [p["progress"] for p in progress]
    assert values == sorted(values) and len(set(values)) == len(values)

    status = data(client.call("shoot_status", {"shoot": str(shoot)}))
    assert status["indexed"] is True and status["counts"]["images"] == 6
    assert status["genre"] == "portrait" and status["dng"]["converter_found"] is False

    listing = data(client.call("list_images", {"shoot": str(shoot), "limit": 4}))
    assert listing["total"] == 6 and len(listing["images"]) == 4
    assert "preview_sha1" not in listing["images"][0]
    page2 = data(client.call("list_images", {"shoot": str(shoot), "limit": 4, "offset": 4}))
    assert len(page2["images"]) == 2
    assert data(client.call("list_images", {"shoot": str(shoot), "phase": "02 Sektempfang"}))["total"] == 2
    first = listing["images"][0]["id"]

    detail = data(client.call("get_image", {"shoot": str(shoot), "image_id": first}))
    assert detail["id"] == first and detail["siblings"] and "labels" in detail
    # Ansehen ist kein Durchsehen: der Agent setzt das Bild nicht auf "gesehen".
    assert detail["seen_at"] is None
    assert client.call("get_image", {"shoot": str(shoot), "image_id": 9999})["isError"]

    # Vorschau: ein gueltiges JPEG, kleiner als verlangt, nie das Raw.
    preview = client.call("get_preview", {"shoot": str(shoot), "image_id": first, "max_edge": 256})
    assert not preview["isError"]
    image = next(c for c in preview["content"] if c["type"] == "image")
    assert image["mimeType"] == "image/jpeg"
    raw = base64.b64decode(image["data"], validate=True)
    from PIL import Image
    with Image.open(io.BytesIO(raw)) as im:
        assert im.format == "JPEG" and max(im.size) == 256

    # Entscheidung: wie von Hand, und ein zweiter Lauf der Auswahl laesst sie stehen.
    decided = data(client.call("set_decision", {"shoot": str(shoot), "image_id": first, "tier": "highlight",
                                                "rank": 1}))
    assert decided["decision"] == {"tier": "highlight", "source": "human", "rank": 1}
    assert data(client.call("list_images", {"shoot": str(shoot), "tier": "highlight"}))["total"] == 1
    assert client.call("set_decision", {"shoot": str(shoot), "image_id": 9999, "tier": "out"})["isError"]
    assert client.call("set_decision", {"shoot": str(shoot), "image_id": first, "tier": "gold"})["isError"]

    # Export: Probelauf schreibt nichts.
    dry = data(client.call("export_xmp", {"shoot": str(shoot)}))
    assert dry["dry_run"] is True and dry["written"] == 1
    assert not list(shoot.rglob("*.xmp"))
    done = data(client.call("export_xmp", {"shoot": str(shoot), "write": True}))
    assert done["dry_run"] is False and len(list(shoot.rglob("*.xmp"))) == 1
    assert done["written_files"]["items"] and done["written_files"]["items"][0].endswith(".xmp")

    # Suche und Aehnliche ohne Vektoren: eine klare Meldung, kein Absturz.
    search = client.call("search", {"shoot": str(shoot), "query": "Brautpaar"})
    assert search["isError"] and "Embeddings" in search["content"][0]["text"]
    assert client.call("similar", {"shoot": str(shoot), "image_id": first})["isError"]

    listed = data(client.call("list_shoots"))["shoots"]
    assert [s["path"] for s in listed] == [str(shoot.resolve())]
    assert listed[0]["images"] == 6

    models = data(client.call("models_status"))
    assert set(models["ready_for_genre"]) == {"hochzeit", "portrait", "landschaft"}
    assert "installiert und lädt nichts" in models["hint"]

    assert client.request("ping")["result"] == {}
    client.close()
    # stdout war von der ersten bis zur letzten Zeile Protokoll.
    assert client.lines and all(json.loads(l)["jsonrpc"] == "2.0" for l in client.lines)
    # Den echten ~/.fotocull des Nutzers hat das nie beruehrt: alles unter HOME des Tests.
    assert (tmp_path / "home" / ".fotocull").is_dir()


def test_scan_ohne_raws_ist_ein_klarer_fehler(cli_client, tmp_path):
    initialize(cli_client)
    leer = tmp_path / "leer"
    leer.mkdir()
    result = cli_client.call("scan", {"shoot": str(leer)})
    assert result["isError"] and "Kein Raw" in result["content"][0]["text"]
    assert not db.db_path(leer).exists()


def test_stdin_zu_beendet_den_server(cli_client):
    initialize(cli_client)
    cli_client.proc.stdin.close()
    assert cli_client.proc.wait(timeout=20) == 0


# ------------------------------------------------------------------ Prozess: lange Werkzeuge

def test_ping_waehrend_eines_langen_werkzeugs_und_fortschritt(probe):
    started = time.monotonic()
    slow = probe.start("tools/call", {"name": "slow", "arguments": {"steps": 40},
                                      "_meta": {"progressToken": 7}})
    time.sleep(0.3)
    assert probe.request("ping", timeout=5)["result"] == {}
    assert time.monotonic() - started < 1.9, "ping musste vor dem Ende des Werkzeugs antworten"
    result = probe.wait(slow)["result"]
    assert json.loads(result["content"][0]["text"]) == {"steps": 40}
    progress = [n["params"] for n in probe.notifications if n["method"] == "notifications/progress"]
    # 40 Schritte in 2 s, hoechstens alle 0,25 s: ein paar, nicht vierzig.
    assert 3 <= len(progress) <= 14, len(progress)
    assert all(p["progressToken"] == 7 and p["total"] == 40 for p in progress)
    assert [p["progress"] for p in progress] == sorted(p["progress"] for p in progress)
    assert progress[-1]["progress"] == 40 and progress[-1]["message"] == "schritt 40"


def test_ohne_progresstoken_kein_fortschritt(probe):
    assert not probe.call("slow", {"steps": 5})["isError"]
    assert not [n for n in probe.notifications if n["method"] == "notifications/progress"]


def test_abbruch_stoppt_das_werkzeug_und_schweigt(probe):
    slow = probe.start("tools/call", {"name": "slow", "arguments": {"steps": 400},
                                      "_meta": {"progressToken": "x"}})
    time.sleep(0.4)
    probe.send({"jsonrpc": "2.0", "method": "notifications/cancelled",
                "params": {"requestId": slow, "reason": "Test"}})
    # Danach laeuft der Server weiter und eine neue Anfrage geht durch.
    started = time.monotonic()
    assert probe.request("ping", timeout=5)["result"] == {}
    follow = probe.call("slow", {"steps": 2})
    assert not follow["isError"]
    assert time.monotonic() - started < 5, "400 Schritte waeren 20 s gewesen"
    time.sleep(0.3)
    answers = [json.loads(l) for l in probe.lines]
    assert slow not in [a.get("id") for a in answers], "zu einer abgebrochenen Anfrage keine Antwort"


def test_print_und_kindprozesse_zerstoeren_stdout_nicht(probe):
    result = probe.call("chatty")
    assert json.loads(result["content"][0]["text"]) == {"ok": True}
    assert probe.request("ping")["result"] == {}
    probe.close()
    assert probe.lines
    for line in probe.lines:
        assert json.loads(line)["jsonrpc"] == "2.0", line
    log = probe.stderr.decode()
    assert "Lärm auf stdout" in log and "kindprozess" in log and "roh auf fd 1" in log


def test_fehler_im_werkzeug_sind_iserror_und_der_traceback_bleibt_im_log(probe):
    missing = probe.call("missing")
    assert missing["isError"] is True and missing["content"][0]["text"] == "Ordner weg"
    crash = probe.call("crash")
    assert crash["isError"] is True and "KeyError" in crash["content"][0]["text"]
    assert "Traceback" not in json.dumps(crash)
    assert probe.request("ping")["result"] == {}                 # der Server lebt
    probe.close()
    assert "Traceback" in probe.stderr.decode()


# ------------------------------------------------------------------ Abbruch einer echten Stufe

def test_abbruch_einer_stufe_gibt_die_sperre_des_shootings_frei(shoot):
    call = mcpserver.Call(1, False, None)
    call.cancel.set()
    with pytest.raises(KeyboardInterrupt):                       # Job.progress bricht beim ersten Ruf ab
        mcpserver.t_scan(call, {"shoot": str(shoot)})
    with lock.shoot_lock(shoot):                                 # frei, nichts bleibt haengen
        pass


# ------------------------------------------------------------------ Sperren ueber Prozesse

HOLDER = textwrap.dedent('''
    import sys, time
    from pathlib import Path
    from fotocull import db, lock
    db.STATE = Path(sys.argv[1])
    which = sys.argv[2]
    held = lock.models_lock() if which == "models" else lock.shoot_lock(Path(sys.argv[3]))
    held.acquire()
    print("held", flush=True)
    sys.stdin.readline()
''')


@pytest.fixture
def holder(tmp_path):
    script = tmp_path / "holder.py"
    script.write_text(HOLDER, "utf-8")
    procs = []

    def start(which: str, shoot: Path | None = None) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, str(script), str(db.STATE), which, str(shoot or "")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=ROOT,
            env={**os.environ, "PYTHONPATH": str(ROOT)})
        procs.append(proc)
        assert proc.stdout.readline().strip() == b"held"
        return proc

    yield start
    for proc in procs:
        proc.stdin.close()
        proc.wait(timeout=20)


def test_zweiter_prozess_bekommt_busy_fuer_das_shooting(shoot, holder):
    other = holder("shoot", shoot)
    with pytest.raises(measure.Busy, match=f"läuft schon.*{other.pid}"):
        lock.shoot_lock(shoot).acquire()
    # Ein anderes Shooting stoert das nicht.
    with lock.shoot_lock(shoot.parent):
        pass
    # Die Kommandozeile sagt es, statt zu rechnen.
    assert cli.main(["scan", str(shoot)]) == 1
    assert not db.db_path(shoot).exists()
    # Der MCP-Server auch: Werkzeugfehler, keine Ausnahme.
    pipe = Pipe()
    reply, = pipe.send("tools/call", {"name": "scan", "arguments": {"shoot": str(shoot)}})
    assert reply["result"]["isError"] and "läuft schon" in reply["result"]["content"][0]["text"]
    other.stdin.close()
    other.wait(timeout=20)
    with lock.shoot_lock(shoot):                                  # Halter weg: frei, ohne Aufraeumen
        pass


def test_zweiter_prozess_bekommt_busy_fuer_die_modelle(holder, previews, monkeypatch):
    # worker.py setzt die Variable beim Import, auch in einem Test, der ihn nur importiert.
    monkeypatch.delenv("FOTOCULL_WORKER", raising=False)
    shoot, con, ids = previews
    assert not measure.busy()
    holder("models")
    assert measure.busy()
    with pytest.raises(measure.Busy, match="Messung oder Installation"):
        with measure.exclusive():
            pass
    from fotocull import config
    cfg = config.load(shoot)
    cfg["measure"]["passes"] = ["tonal"]
    with pytest.raises(measure.Busy):
        measure.run(shoot, con, cfg)
    # Die Oberflaeche verweigert die Installation, solange ein anderer Prozess misst.
    client = TestClient(server.app)
    body = {"accept_licence": True}
    assert client.post("/api/models/install", json=body).status_code == 409
    assert client.get("/api/models").json()["busy"] is True


def test_der_worker_der_laufzeit_hat_seine_eigene_sperre_nicht_noetig(monkeypatch, holder, previews):
    """Das Kind des Halters (``FOTOCULL_WORKER=1``) darf messen, obwohl der Elternprozess die
    Sperre haelt - sonst liesse die Messung in der Laufzeit sich selbst nie starten."""
    shoot, con, ids = previews
    holder("models")
    monkeypatch.setenv("FOTOCULL_WORKER", "1")
    with measure.exclusive():
        pass


def test_oberflaeche_bekommt_400_wenn_ein_anderer_prozess_das_shooting_haelt(shoot, holder, monkeypatch,
                                                                              tmp_path):
    monkeypatch.setattr(server, "RECENT", tmp_path / "recent.json")
    monkeypatch.setattr(server, "OPEN", tmp_path / "open.json")
    monkeypatch.setattr(server, "state", server.State())
    client = TestClient(server.app)
    assert client.post("/api/shoot/open", json={"path": str(shoot)}).status_code == 200
    holder("shoot", shoot)
    reply = client.post("/api/jobs", params={"shoot": str(shoot)}, json={"stage": "cluster"})
    assert reply.status_code == 400 and "läuft schon" in reply.json()["detail"]
    assert not server.state.job_of(server.state.shoots[str(shoot.resolve())])


def test_oberflaeche_gibt_die_sperre_nach_dem_auftrag_frei(shoot, monkeypatch, tmp_path):
    monkeypatch.setattr(server, "RECENT", tmp_path / "recent.json")
    monkeypatch.setattr(server, "OPEN", tmp_path / "open.json")
    monkeypatch.setattr(server, "state", server.State())
    client = TestClient(server.app)
    client.post("/api/shoot/open", json={"path": str(shoot)})
    for _ in range(2):                         # zweimal hintereinander, ohne zu warten
        job = client.post("/api/jobs", params={"shoot": str(shoot)}, json={"stage": "prepare"}).json()
        deadline = time.monotonic() + 30
        while server.state.jobs[job["id"]].state == "läuft":
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert server.state.jobs[job["id"]].state == "fertig"
    assert not lock.is_held(lock.shoot_path(shoot))


def test_sperrdateien_liegen_im_zustand_nicht_im_shooting(shoot, tmp_path):
    with lock.shoot_lock(shoot), lock.models_lock():
        pass
    locks = db.STATE / "locks"
    assert lock.shoot_path(shoot).parent == locks and lock.models_path().parent == locks
    assert not db.state_dir(shoot).exists()          # kein Zustandsverzeichnis nur durch die Sperre
    assert not any(p.name.endswith(".lock") for p in shoot.rglob("*"))
