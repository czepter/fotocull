"""Kleinigkeiten, die je System anders sind: Konsole, Standardkanaele, Datei-Manager.

Nur Standardbibliothek (laeuft auch im eingefrorenen Bundle). Die Windows-Zweige sind auf einem
anderen System nicht ausfuehrbar; die Tests pruefen sie mit vorgetaeuschtem ``sys.platform``.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def is_windows() -> bool:
    return sys.platform == "win32"


def utf8_console() -> None:
    """Windows: Standardausgabe und -fehler auf UTF-8 stellen. Die Vorgabe ist die Codepage der
    Konsole (cp1252, cp850) oder, bei einer Umleitung in eine Datei oder Pipe, die des Systems;
    Umlaute und Zeichen wie ``›`` oder ``„`` kaemen als Fragezeichen heraus oder liessen das Programm
    mit ``UnicodeEncodeError`` abstuerzen. ``errors="replace"``: ein Zeichen, das die Gegenseite
    nicht darstellt, wird ersetzt, nie ein Absturz. Anderswo ist es schon UTF-8 und bleibt unberuehrt."""
    if not is_windows():
        return
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:                  # None (GUI-Exe) oder ein Ersatz ohne die Methode
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


def binary_fd(fd: int) -> None:
    """Windows: den Dateideskriptor in den Binaermodus der C-Laufzeit setzen. Im Textmodus macht sie
    aus ``\\n`` beim Schreiben ``\\r\\n`` (jede JSON-Zeile des MCP-Protokolls bekaeme ein ``\\r``)
    und liest ein Strg-Z (0x1A) als Ende der Eingabe. Anderswo ohne Wirkung."""
    if not is_windows():
        return
    import msvcrt

    try:
        msvcrt.setmode(fd, getattr(os, "O_BINARY", 0x8000))
    except OSError:
        pass


def reveal(path: Path) -> None:
    """Den Ordner im Datei-Manager zeigen, ausgewaehlt in seinem Elternordner (wie ``open -R``).
    Windows: ``explorer /select,<pfad>`` (der Exit-Code ist dort auch bei Erfolg 1)."""
    if sys.platform == "darwin":
        subprocess.run(["open", "-R", str(path)], check=False)
    elif is_windows():
        subprocess.run(["explorer", f"/select,{os.path.normpath(path)}"], check=False,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))
    else:
        subprocess.run(["xdg-open", str(path.parent)], check=False)


def webview2_installed() -> bool:
    """Windows: ist die WebView2-Laufzeit von Microsoft da? Sie steckt in Windows 11 und in jedem
    aktuellen Edge; ohne sie nimmt pywebview still den alten Internet-Explorer-Motor. Der Eintrag
    steht je nach Installation in einem von vier Schluesseln. Anderswo ``True`` (nicht noetig)."""
    if not is_windows():
        return True
    import winreg

    guid = r"{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    places = [
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{guid}"),
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{guid}"),
        (winreg.HKEY_CURRENT_USER, rf"Software\Microsoft\EdgeUpdate\Clients\{guid}"),
    ]
    for hive, key in places:
        try:
            with winreg.OpenKey(hive, key) as handle:
                version, _kind = winreg.QueryValueEx(handle, "pv")
        except OSError:
            continue
        if version and version != "0.0.0.0":
            return True
    return False
