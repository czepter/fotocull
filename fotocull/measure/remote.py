"""Elternseite des Workers: Unterprozess starten, Ereignisse lesen, abbrechen.

Stdlib only. Der Worker laeuft im venv unter ``~/.fotocull/runtime``; hierher
kommt nur JSON zurueck.
"""

from __future__ import annotations

import atexit
import json
import queue
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable

from .. import runtime


class RemoteError(RuntimeError):
    """Der Worker meldet einen Fehler oder ist abgestuerzt."""


def _spawn(cmd: str) -> subprocess.Popen:
    py = runtime.venv_python()
    if not py.exists():
        raise RemoteError("Die Laufzeit für die lokalen Modelle ist nicht installiert.")
    return runtime.track(subprocess.Popen(
        [str(py), "-m", "fotocull.measure.worker", cmd],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace", bufsize=1, env=runtime.worker_env(),
        **runtime.group_kwargs()))


def _pump(stream, q: queue.Queue, tail: list[str] | None = None) -> None:
    for line in stream:
        if tail is not None:
            tail.append(line.rstrip())
            del tail[:-30]
        else:
            q.put(line)
    if tail is None:
        q.put(None)


def run_worker(cmd: str, request: dict, on_event: Callable[[dict], None] | None = None,
               cancel: threading.Event | None = None) -> Any:
    """Eine Anfrage an den Worker, Ereignisse an ``on_event``, am Ende das Ergebnis.

    Wirft ``on_event`` (der Abbruch der Oberflaeche ist ein KeyboardInterrupt) oder
    wird ``cancel`` gesetzt, geht der ganze Prozessbaum des Workers mit."""
    from .. import db

    request = {**request, "state": str(db.STATE)}
    proc = _spawn(cmd)
    out: queue.Queue = queue.Queue()
    tail: list[str] = []
    threading.Thread(target=_pump, args=(proc.stdout, out), daemon=True).start()
    threading.Thread(target=_pump, args=(proc.stderr, None, tail), daemon=True).start()
    result: Any = None
    error: str | None = None
    try:
        proc.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
        proc.stdin.close()
        while True:
            if cancel is not None and cancel.is_set():
                raise runtime.Cancelled()
            try:
                line = out.get(timeout=0.3)
            except queue.Empty:
                continue
            if line is None:
                break
            try:
                event = json.loads(line)
            except ValueError:
                continue                       # kein Protokoll: ignorieren
            kind = event.get("event")
            if kind == "result":
                result = event.get("value")
            elif kind == "error":
                error = event.get("message")
            elif on_event:
                on_event(event)
    except BaseException:
        runtime.kill_group(proc)
        raise
    proc.wait()
    if error or proc.returncode != 0:
        detail = error or "\n".join(tail[-8:]) or f"Code {proc.returncode}"
        raise RemoteError(detail)
    return result


# ------------------------------------------------------------ Textsuche

class _Died(Exception):
    """Der Textworker ist mitten in einer Anfrage verschwunden."""


class _TextWorker:
    """Ein langlebiger Worker, der SigLIP geladen haelt. Der Aufrufer sorgt fuer
    das Schloss (``embedding._lock``); ein gestorbener Prozess startet neu."""

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.out: queue.Queue = queue.Queue()
        self.tail: list[str] = []
        self.n = 0

    def _alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> None:
        self.stop()
        self.proc = _spawn("serve")
        self.out, self.tail = queue.Queue(), []
        threading.Thread(target=_pump, args=(self.proc.stdout, self.out), daemon=True).start()
        threading.Thread(target=_pump, args=(self.proc.stderr, None, self.tail), daemon=True).start()
        first = self._read(180)
        if not first or first.get("event") != "ready":
            detail = "\n".join(self.tail[-6:])
            self.stop()
            raise RemoteError(f"Der Worker für die Textsuche startet nicht.\n{detail}")

    def _read(self, timeout: float) -> dict | None:
        while True:
            try:
                line = self.out.get(timeout=timeout)
            except queue.Empty:
                self.stop()
                raise RemoteError("Der Worker für die Textsuche antwortet nicht.") from None
            if line is None:
                return None
            try:
                return json.loads(line)
            except ValueError:
                continue

    def encode(self, texts: list[str], models_dir: Path | None, offline: bool,
               full: bool = False):
        for attempt in (1, 2):
            try:
                if not self._alive():
                    self.start()
                self.n += 1
                self.proc.stdin.write(json.dumps({
                    "id": self.n, "texts": texts, "offline": offline,
                    "models_dir": str(models_dir) if models_dir else None}) + "\n")
                self.proc.stdin.flush()
                reply = self._read(900)           # beim ersten Mal laedt das Modell
                if reply is None:
                    raise _Died()
            except (BrokenPipeError, OSError, _Died) as exc:
                self.stop()
                if attempt == 2:
                    raise RemoteError("Der Worker für die Textsuche ist nicht erreichbar.") from exc
                continue                          # einmal neu starten
            if "error" in reply:
                raise RemoteError(reply["error"])
            return reply if full else reply["vectors"]
        raise RemoteError("Der Worker für die Textsuche ist nicht erreichbar.")

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc is not None and proc.poll() is None:
            try:
                proc.stdin.write('{"op": "quit"}\n')
                proc.stdin.flush()
                proc.wait(5)
            except (OSError, subprocess.TimeoutExpired):
                runtime.kill_group(proc, 3)


_text = _TextWorker()


def encode_text(texts: list[str], models_dir: Path | None = None,
                offline: bool = False) -> list[list[float]]:
    return _text.encode(texts, models_dir, offline)


def encode_prompts(texts: list[str], models_dir: Path | None = None,
                   offline: bool = False) -> tuple[list[list[float]], float, float]:
    reply = _text.encode(texts, models_dir, offline, full=True)
    return reply["vectors"], reply["logit_scale"], reply["logit_bias"]


def stop_text() -> None:
    """Das Textmodell des Workers freigeben (vor einem Messlauf: ein Modell zugleich)."""
    _text.stop()


atexit.register(stop_text)       # kein Waisenprozess mit 4 GB, wenn die App beendet wird
