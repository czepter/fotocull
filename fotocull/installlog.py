"""Das Protokoll der Installation: ``~/.fotocull/runtime/install.log``, angehaengt, je Lauf ein
Kopf mit Zeitstempel. Es haelt jeden Schritt, jeden Fehler mit Traceback und das Ende der Ausgabe
von uv. Schreibfehler werden verschluckt: das Protokoll darf die Installation nie selbst kippen."""

from __future__ import annotations

import re
import threading
import time
import traceback
from pathlib import Path

from . import db

NAME = "install.log"
_lock = threading.Lock()
_last = {"label": None}
MAX_BYTES = 512_000                  # darueber wird die Datei beim naechsten Lauf auf die Haelfte gekuerzt


def path() -> Path:
    return db.STATE / "runtime" / NAME


def _stamp() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def write(text: str) -> None:
    """Eine oder mehrere Zeilen mit Zeitstempel anhaengen."""
    try:
        with _lock:
            p = path()
            p.parent.mkdir(parents=True, exist_ok=True)
            lines = str(text).splitlines() or [""]
            with p.open("a", encoding="utf-8") as f:
                for line in lines:
                    f.write(f"{_stamp()}  {line}\n")
    except Exception:                                  # noqa: BLE001
        pass


def _trim() -> None:
    try:
        p = path()
        if p.is_file() and p.stat().st_size > MAX_BYTES:
            data = p.read_bytes()[-MAX_BYTES // 2:]
            p.write_bytes(data[data.find(b"\n") + 1:])
    except Exception:                                  # noqa: BLE001
        pass


def start(passes: list[str] | None, info: dict | None = None) -> None:
    """Der Kopf eines Laufs."""
    _last["label"] = None
    _trim()
    write("=" * 72)
    write(f"Installation gestartet, Durchgänge: {', '.join(passes) if passes else 'alle'}")
    for key, value in (info or {}).items():
        write(f"  {key}: {value}")


def step(event: dict) -> None:
    """Einen Fortschrittsschritt festhalten, sobald sich seine Bezeichnung aendert (ohne Zaehler)."""
    label = re.sub(r"\s+\d+/\d+ MB.*$", "", str(event.get("label") or ""))
    if label and label != _last["label"]:
        _last["label"] = label
        write(f"Schritt [{event.get('step', '?')}]: {label}")


def error(exc: BaseException, tail: str = "") -> None:
    """Der Fehler mit vollem Traceback und, wenn bekannt, dem Ende der Ausgabe von uv."""
    write(f"FEHLER: {type(exc).__name__}: {exc}")
    write("".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip())
    tail = tail or getattr(exc, "tail", "")
    if tail:
        write("Ende der Ausgabe:\n" + tail)


def finish(state: str) -> None:
    write(f"Installation beendet: {state}")
