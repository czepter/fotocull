"""Rauchtest eines gebauten fotocull: Kommandozeile und MCP-Server ueber stdio.

Aufruf: python packaging/smoke_mcp.py <fotocull-exe-oder-launcher> [weitere Argumente des Programms]

Beispiele: ``python packaging/smoke_mcp.py packaging/dist/fotocull/fotocull-cli.exe`` (Windows),
``python packaging/smoke_mcp.py packaging/dist/fotocull.app/Contents/MacOS/fotocull`` (macOS).

Es wird geprueft:

* ``--help`` laeuft und gibt deutschen Text mit Umlauten als UTF-8 aus,
* der MCP-Handshake (initialize, tools/list) ueber stdin/stdout: jede Zeile auf stdout ist ein
  JSON-Objekt, nie ein ``\\r`` am Ende, nie etwas anderes als Protokoll,
* ein Strg-Z (0x1A) in der Eingabe beendet den Server nicht (Windows-Textmodus),
* ein synthetisches Shooting: ``scan`` und ``status`` ueber die Kommandozeile und
  ``shoot_status`` ueber MCP,
* das saubere Ende bei geschlossener Eingabe (Exitcode 0).

Der Zustand liegt in einem eigenen Heimatverzeichnis (HOME/USERPROFILE), nie im echten.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TIMEOUT = 120


def fail(msg: str) -> None:
    print(f"FEHLER: {msg}", file=sys.stderr, flush=True)
    raise SystemExit(1)


def isolated_env(home: Path) -> dict:
    env = dict(os.environ)
    env.update(HOME=str(home), USERPROFILE=str(home), PYTHONUTF8="", PYTHONIOENCODING="")
    for name in ("PYTHONUTF8", "PYTHONIOENCODING"):
        env.pop(name, None)                  # der Test soll den Standardfall sehen, nicht den Ausnahmefall
    env["XDG_CONFIG_HOME"] = str(home / "config")
    return env


def make_shoot(root: Path) -> Path:
    """Drei kleine synthetische ARWs (Preview als JPEG) in zwei Unterordnern."""
    sys.path.insert(0, str(ROOT / "tests"))
    from conftest import build_arw, make_jpeg                       # noqa: E402

    shoot = root / "Hochzeit Mueller Übung"                          # mit Umlaut und Leerzeichen
    (shoot / "01 Trauung").mkdir(parents=True)
    for i in range(3):
        build_arw(shoot / "01 Trauung" / f"ILCE-7M4_06644679_DSC0407{i}.ARW",
                  make_jpeg(seed=i + 1), f"2026:07:12 14:22:0{7 + i}")
    return shoot


def run_cli(exe: list[str], args: list[str], env: dict) -> str:
    res = subprocess.run([*exe, *args], capture_output=True, env=env, timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    out, err = res.stdout, res.stderr
    try:
        text = out.decode("utf-8")
    except UnicodeDecodeError as exc:
        fail(f"{' '.join(args)}: Ausgabe ist kein UTF-8 ({exc}): {out[:200]!r}")
    if res.returncode != 0:
        fail(f"{' '.join(args)}: Exitcode {res.returncode}\n{text}\n{err.decode('utf-8', 'replace')}")
    print(f"ok  {' '.join(args)}", flush=True)
    return text


class Mcp:
    def __init__(self, exe: list[str], env: dict) -> None:
        self.proc = subprocess.Popen([*exe, "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, env=env)
        self.lines: queue.Queue = queue.Queue()
        self.stderr = bytearray()
        threading.Thread(target=self._pump_out, daemon=True).start()
        threading.Thread(target=self._pump_err, daemon=True).start()
        self.next_id = 0

    def _pump_out(self) -> None:
        for raw in iter(self.proc.stdout.readline, b""):
            self.lines.put(raw)
        self.lines.put(None)

    def _pump_err(self) -> None:
        for raw in iter(self.proc.stderr.readline, b""):
            self.stderr += raw

    def send_raw(self, data: bytes) -> None:
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def send(self, message: dict) -> None:
        self.send_raw(json.dumps(message).encode("utf-8") + b"\n")

    def read_message(self, timeout: float = TIMEOUT) -> dict:
        try:
            raw = self.lines.get(timeout=timeout)
        except queue.Empty:
            fail(f"Keine Antwort in {timeout:.0f} s. stderr:\n{self.stderr.decode('utf-8', 'replace')[-1500:]}")
        if raw is None:
            fail(f"Der Server hat sich beendet (Code {self.proc.poll()}). stderr:\n"
                 f"{self.stderr.decode('utf-8', 'replace')[-1500:]}")
        if raw.endswith(b"\r\n") or b"\r" in raw:
            fail(f"Zeile mit \\r auf stdout (Textmodus der C-Laufzeit?): {raw!r}")
        if not raw.endswith(b"\n"):
            fail(f"Zeile ohne \\n am Ende: {raw!r}")
        try:
            message = json.loads(raw.decode("utf-8"))
        except ValueError:
            fail(f"Kein JSON auf stdout (das Protokoll gehoert allein dem Server): {raw[:300]!r}")
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            fail(f"Keine JSON-RPC-Nachricht: {message!r}")
        return message

    def request(self, method: str, params: dict | None = None, timeout: float = TIMEOUT) -> dict:
        self.next_id += 1
        want = self.next_id
        self.send({"jsonrpc": "2.0", "id": want, "method": method, **({"params": params} if params else {})})
        while True:
            message = self.read_message(timeout)
            if message.get("id") == want:
                if "error" in message:
                    fail(f"{method}: Fehler {message['error']}")
                return message["result"]


def main(argv: list[str]) -> int:
    if not argv:
        fail("Aufruf: smoke_mcp.py <programm> [argumente]")
    exe = argv
    with tempfile.TemporaryDirectory(prefix="fotocull-smoke-") as tmp:
        tmp_path = Path(tmp)
        home = tmp_path / "home"
        home.mkdir()
        env = isolated_env(home)

        helptext = run_cli(exe, ["--help"], env)
        if "usage" not in helptext.lower() or "Oberfläche öffnen" not in helptext:
            fail(f"--help ohne den erwarteten Text (Umlaute?):\n{helptext[:600]}")

        shoot = make_shoot(tmp_path)

        mcp = Mcp(exe, env)
        init = mcp.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                          "clientInfo": {"name": "smoke", "version": "1"}})
        if "serverInfo" not in init or "protocolVersion" not in init:
            fail(f"initialize: unerwartete Antwort {init!r}")
        print(f"ok  initialize ({init['serverInfo']})", flush=True)
        mcp.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        tools = mcp.request("tools/list")["tools"]
        names = {t["name"] for t in tools}
        for needed in ("list_shoots", "shoot_status", "scan", "models_status"):
            if needed not in names:
                fail(f"tools/list ohne {needed}: {sorted(names)}")
        print(f"ok  tools/list ({len(tools)} Werkzeuge)", flush=True)

        # Strg-Z und ein Umlaut mitten im Strom: eine Zeile Muell (Parse-Fehler als Antwort), danach
        # muss der Server noch lesen. Im Textmodus der C-Laufzeit endete die Eingabe bei 0x1A.
        mcp.send_raw(b"\x1a\n")
        reply = mcp.read_message()
        if "error" not in reply:
            fail(f"Muellzeile ohne Fehlerantwort: {reply!r}")
        mcp.request("tools/list")
        print("ok  Strg-Z in der Eingabe beendet den Server nicht", flush=True)

        # Ein Werkzeug mit Umlaut im Pfad: scan, dann shoot_status.
        scan = mcp.request("tools/call", {"name": "scan", "arguments": {"shoot": str(shoot)}}, timeout=300)
        if scan.get("isError"):
            fail(f"scan: {scan!r}")
        status = mcp.request("tools/call", {"name": "shoot_status", "arguments": {"shoot": str(shoot)}})
        text = json.dumps(status, ensure_ascii=False)
        if status.get("isError") or "3" not in text:
            fail(f"shoot_status: {text[:500]}")
        print("ok  scan und shoot_status ueber MCP", flush=True)

        mcp.proc.stdin.close()
        try:
            code = mcp.proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            mcp.proc.kill()
            fail("Der Server endet nicht, obwohl die Eingabe zu ist")
        if code != 0:
            fail(f"Exitcode {code} nach geschlossener Eingabe. stderr:\n{mcp.stderr.decode('utf-8', 'replace')[-1000:]}")
        while True:                                    # Rest von stdout: auch der muss Protokoll sein
            raw = mcp.lines.get(timeout=5)
            if raw is None:
                break
            if b"\r" in raw:
                fail(f"Zeile mit \\r: {raw!r}")
        print("ok  Ende bei geschlossener Eingabe (Code 0)", flush=True)

        # Kommandozeile auf einem zweiten, frischen Shooting (der MCP-Lauf hat das erste schon gelesen).
        (tmp_path / "zwei").mkdir()
        shoot2 = make_shoot(tmp_path / "zwei")
        out = run_cli(exe, ["scan", str(shoot2)], env)
        if "Eingelesen: 3 neu" not in out or "auf Schärfe geprüft" not in out:
            fail(f"scan: unerwartete Ausgabe:\n{out}")
        out = run_cli(exe, ["status", str(shoot2)], env)
        if "Bilder" not in out or "auf Schärfe geprüft" not in out or "Läufe" not in out:
            fail(f"status: unerwartete Ausgabe (Umlaute?):\n{out}")
        if not any(line.split()[-1:] == ["3"] and line.startswith("Bilder") for line in out.splitlines()):
            fail(f"status: nicht 3 Bilder:\n{out}")
        print("\nAlles in Ordnung.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
