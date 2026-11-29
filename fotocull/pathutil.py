"""Pfade eines Shootings: eine Schreibweise fuer Vergleiche und Kennungen.

POSIX: ``resolve()`` (Symlinks aufgeloest), Gross-/Kleinschreibung zaehlt. Windows: das Dateisystem
unterscheidet sie nicht, darum vergleicht ``path_key`` ohne Beachtung der Schreibweise
(``os.path.normcase``). ``canonical`` loest dort keine Laufwerke auf: ``Path.resolve()`` machte aus
einem zugeordneten Netzlaufwerk (``Z:\\``) einen UNC-Pfad (``\\\\nas\\freigabe``), und der Ordner hiesse
je nach Weg anders. Angezeigt wird immer die Schreibweise, die der Benutzer gewaehlt hat.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def canonical(value: "str | os.PathLike[str]") -> Path:
    """Der absolute Pfad: auf POSIX ``expanduser().resolve()``, unter Windows ``abspath`` (kein Umweg
    ueber UNC, ``..`` und doppelte Trenner sind bereinigt)."""
    path = Path(value).expanduser()
    if sys.platform == "win32":
        return Path(os.path.abspath(path))
    return path.resolve()


def path_key(value: "str | os.PathLike[str]") -> str:
    """Schluessel zum Vergleichen und fuer Kennungen: ``canonical`` ohne Beachtung der Schreibweise
    dort, wo das Dateisystem sie nicht unterscheidet."""
    return os.path.normcase(str(canonical(value)))


def same_path(a: "str | os.PathLike[str]", b: "str | os.PathLike[str]") -> bool:
    return path_key(a) == path_key(b)


def name_key(name: str) -> str:
    """Ein Ordner- oder Dateiname zum Vergleichen (Windows: ohne Beachtung der Schreibweise)."""
    return os.path.normcase(name)


class FileBusy(PermissionError):
    """Das Ziel ist in Benutzung (unter Windows: ein anderes Programm hat die Datei offen)."""


REPLACE_RETRY_SECONDS = 3.0
REPLACE_RETRY_STEP = 0.1


def replace_file(src: "str | os.PathLike[str]", dst: "str | os.PathLike[str]") -> None:
    """``os.replace``. Unter Windows scheitert es mit ``PermissionError``, solange ein anderes Programm
    das Ziel offen hat (Lightroom mit einer XMP, ein Virenscanner, der Explorer); das ist meist nach
    Sekundenbruchteilen vorbei. Darum kurz wiederholen, dann ``FileBusy`` mit einem Text, der sagt,
    was zu tun ist. Anderswo gibt es keine Wiederholung."""
    import time

    deadline = time.monotonic() + REPLACE_RETRY_SECONDS
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            if sys.platform != "win32":
                raise
            if time.monotonic() >= deadline:
                raise FileBusy(
                    f"{Path(dst).name} ist in Benutzung durch ein anderes Programm (Lightroom, "
                    f"Virenscanner, Explorer?). Das Programm schließen und es noch einmal versuchen."
                ) from exc
            time.sleep(REPLACE_RETRY_STEP)
