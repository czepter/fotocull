"""Beratende Dateisperren ueber Prozessgrenzen hinweg.

Die Oberflaeche (``fotocull ui``), die Kommandozeile und der MCP-Server sind
getrennte Prozesse. ``measure._RUN`` und ``server.State.lock`` sehen nur den
eigenen. Diese Sperren sehen alle: eine je Shooting fuer Laeufe der Pipeline und
eine globale fuer das Messen und Installieren der Modelle (zwei Prozesse sollen
nicht zugleich Modelle laden).

``flock`` (POSIX) und ``msvcrt.locking`` (Windows) gehoeren dem offenen Handle,
nicht dem Prozess: stirbt der Halter, gibt das Betriebssystem die Sperre frei,
es bleibt keine verwaiste Sperrdatei zurueck, die jemand von Hand loeschen muss.
Die Dateien liegen unter ``db.STATE / "locks"``, nie im Shooting-Ordner und nie im
Zustandsverzeichnis eines Shootings: ein Verzeichnis, das nur durch die Sperre entstand,
liesse ``db.adopt`` ("hat schon einen Zustand") scheitern.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from . import db

if sys.platform == "win32":                          # pragma: no cover - nur Windows
    import msvcrt

    # Unter Windows sperrt ``locking`` Bytes zwingend: wer anders als der Halter in den gesperrten
    # Bereich liest, bekommt PermissionError. Darum liegt die Sperre weit hinter dem Dateiende
    # (erlaubt) und die Prozessnummer vorn bleibt fuer die Fehlermeldung lesbar.
    _LOCK_AT = 1 << 30

    def _try_lock(fd: int) -> None:
        os.lseek(fd, _LOCK_AT, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, _LOCK_AT, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


# Eine Sperre, die nur kurz fuer eine Abfrage (``is_held``) belegt ist, soll kein Busy melden:
# ``acquire`` versucht es so lange erneut.
RETRY_SECONDS = 0.15
RETRY_STEP = 0.02


class Busy(RuntimeError):
    """Es laeuft schon etwas (in diesem oder einem anderen Prozess).
    ``measure.Busy`` ist dieselbe Klasse."""


class FileLock:
    """Nicht blockierend: ``acquire`` gelingt sofort oder wirft ``Busy``."""

    def __init__(self, path: Path, message: str) -> None:
        self.path = path
        self.message = message
        self.fd: int | None = None

    def _holder(self) -> str:
        try:
            pid = self.path.read_text("utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return ""
        return f" (Prozess {pid})" if pid.isdigit() else ""

    def acquire(self) -> "FileLock":
        if self.fd is not None:
            raise Busy(self.message.replace("{halter}", ""))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        deadline = time.monotonic() + RETRY_SECONDS
        while True:
            try:
                _try_lock(fd)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise Busy(self.message.replace("{halter}", self._holder())) from None
                time.sleep(RETRY_STEP)
        self.fd = fd                           # sofort: ab hier muss release() sie finden
        try:                                   # nur zur Auskunft in der Fehlermeldung
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)           # os.pwrite gibt es unter Windows nicht
            os.write(fd, str(os.getpid()).encode("ascii"))
        except Exception:                      # noqa: BLE001 - die Sperre haelt auch ohne Auskunft
            pass
        return self

    def release(self) -> None:
        fd, self.fd = self.fd, None
        if fd is None:
            return
        try:
            _unlock(fd)
        except OSError:
            pass
        os.close(fd)

    def __enter__(self) -> "FileLock":
        return self.acquire()

    def __exit__(self, *exc) -> None:
        self.release()


def shoot_path(shoot: Path) -> Path:
    return db.STATE / "locks" / f"{db.shoot_id(shoot)}.lock"


def models_path() -> Path:
    return db.STATE / "locks" / "modelle.lock"


def shoot_lock(shoot: Path) -> FileLock:
    """Ein Lauf der Pipeline je Shooting, ueber alle Prozesse."""
    return FileLock(shoot_path(shoot),
                    "In diesem Shooting läuft schon ein Lauf{halter} (Oberfläche, Kommandozeile "
                    "oder MCP-Server). Erst warten, bis er fertig ist.")


def models_lock() -> FileLock:
    """Messen und Installieren der Modelle, ueber alle Prozesse."""
    return FileLock(models_path(),
                    "Es läuft schon eine Messung oder Installation der Modelle{halter}. "
                    "Erst warten, bis sie fertig ist.")


def is_held(path: Path) -> bool:
    """Haelt gerade jemand diese Sperre? Legt nichts an."""
    if not path.exists():
        return False
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return False
    try:
        _try_lock(fd)
    except OSError:
        return True
    else:
        _unlock(fd)
        return False
    finally:
        os.close(fd)
