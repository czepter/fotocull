"""Desktop-Huelle.

Das Zurueckschreiben der Sidecars war nie das Problem - das tut der
Python-Prozess. Was der Browser nicht kann, ist der Weg hinein: ein
``<input webkitdirectory>`` liefert Datei-Handles, aber keinen absoluten Pfad.
Den liefert der native Dialog.
"""

from __future__ import annotations

import threading
from pathlib import Path

from . import config, server


class Api:
    """Was das Fenster dem JavaScript anbietet. Genau eine Sache."""

    def __init__(self, window_holder: dict) -> None:
        self.holder = window_holder

    def choose_folder(self) -> str | None:
        import webview

        window = self.holder.get("window")
        result = window.create_file_dialog(webview.FOLDER_DIALOG)
        return str(result[0]) if result else None


def run(shoot: Path | None = None, port: int | None = None) -> None:
    try:
        import webview
    except ImportError as exc:  # pragma: no cover - Hinweis statt Absturz
        raise SystemExit(
            "pywebview fehlt - `pip install fotocull[desktop]`, oder `fotocull ui` "
            "benutzen und die Oberflaeche im Browser oeffnen."
        ) from exc

    # Diese Huelle startet uvicorn selbst, nicht ueber server.serve(). Der
    # Umzug der Merkliste haengt also hier mit dran, sonst laeuft er nie.
    server.migrate_recent()
    cfg = config.load(shoot)
    port = port or cfg["ui"]["port"]
    if shoot:
        server.state.shoot = shoot.resolve()
        server.state.cfg = cfg

    def serve() -> None:
        import uvicorn

        uvicorn.run(server.app, host="127.0.0.1", port=port, log_level="warning")

    threading.Thread(target=serve, daemon=True).start()

    holder: dict = {}
    window = webview.create_window(
        "fotocull", f"http://127.0.0.1:{port}/", width=1280, height=840,
        min_size=(1000, 700), js_api=Api(holder),
    )
    holder["window"] = window
    webview.start()
