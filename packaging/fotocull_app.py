"""Einstiegspunkt des Bundles: Fenster auf, Server dahinter - oder die Kommandozeile.

Mit Argumenten (``fotocull mcp``, ``fotocull --help``, ``fotocull ui``) laeuft die
Kommandozeile. Ohne Argumente oeffnet sich das Fenster, ausser in der Konsolen-Exe
``fotocull-cli`` (Windows): dort gibt es ohne Argumente die Hilfe.
"""

from __future__ import annotations

import multiprocessing
import os
import sys
from pathlib import Path


def _stdio_fuer_gui() -> None:
    """Windows-GUI-Exe (console=False): sys.stdout/stderr sind None, und uvicorns Logging
    stolpert darueber. Ins Leere schreiben statt abstuerzen."""
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))


def main() -> int | None:
    multiprocessing.freeze_support()
    # Ein alter Finder-Start reicht -psn_... als Argument durch.
    args = [a for a in sys.argv[1:] if not a.startswith("-psn_")]
    konsole = Path(sys.executable).stem.lower().endswith("-cli")
    if args or konsole:
        # MCP-Server und Kommandozeile: ein MCP-Client startet die Datei im Bundle direkt
        # (.../fotocull.app/Contents/MacOS/fotocull mcp, unter Windows fotocull-cli.exe mcp)
        # und spricht ueber stdin/stdout.
        from fotocull import cli

        return cli.main(args or ["--help"])
    _stdio_fuer_gui()
    from fotocull import app

    # Ohne Shooting starten: die Oberflaeche fragt danach und der native
    # Ordnerdialog liefert den Pfad.
    app.run(None)


if __name__ == "__main__":
    sys.exit(main() or 0)
