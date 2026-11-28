"""Einstiegspunkt des App-Bundles: Fenster auf, Server dahinter."""

from __future__ import annotations

import multiprocessing
import sys


def main() -> int | None:
    multiprocessing.freeze_support()
    if sys.argv[1:2] == ["mcp"]:
        # MCP-Server statt Fenster: ein MCP-Client startet die Datei im Bundle direkt
        # (.../fotocull.app/Contents/MacOS/fotocull mcp) und spricht ueber stdin/stdout.
        from fotocull import cli

        return cli.main(sys.argv[1:])
    from fotocull import app

    # Ohne Shooting starten: die Oberflaeche fragt danach und der native
    # Ordnerdialog liefert den Pfad.
    app.run(None)


if __name__ == "__main__":
    sys.exit(main() or 0)
