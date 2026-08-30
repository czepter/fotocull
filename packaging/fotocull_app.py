"""Einstiegspunkt des App-Bundles: Fenster auf, Server dahinter."""

from __future__ import annotations

import multiprocessing
import sys


def main() -> None:
    multiprocessing.freeze_support()
    from fotocull import app

    # Ohne Shooting starten: die Oberflaeche fragt danach und der native
    # Ordnerdialog liefert den Pfad.
    app.run(None)


if __name__ == "__main__":
    sys.exit(main() or 0)
