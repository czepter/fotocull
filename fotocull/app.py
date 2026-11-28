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


def _browser(port: int, grund: str) -> None:
    """Ohne Fenster-Toolkit (Linux ohne GTK/Qt, pywebview nicht installiert): die Oberflaeche
    im Browser oeffnen und den Server am Leben halten, bis der Prozess beendet wird. Der
    Server laeuft schon im Hintergrund-Thread."""
    import time
    import webbrowser

    url = f"http://127.0.0.1:{port}/"
    print(f"{grund}\nfotocull läuft im Browser: {url}  (beenden mit Strg+C)", flush=True)
    try:
        webbrowser.open(url)
    except Exception:                      # noqa: BLE001 - ohne Browser reicht die Adresse oben
        pass
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


def run(shoot: Path | None = None, port: int | None = None) -> None:
    # Diese Huelle startet uvicorn selbst, nicht ueber server.serve(). Der
    # Umzug der Merkliste haengt also hier mit dran, sonst laeuft er nie.
    server.migrate_recent()
    cfg = config.load(shoot)
    port = port or cfg["ui"]["port"]
    server.restore(shoot)

    def serve() -> None:
        import uvicorn

        uvicorn.run(server.app, host="127.0.0.1", port=port, log_level="warning")

    threading.Thread(target=serve, daemon=True).start()

    try:
        import webview
    except ImportError:
        return _browser(port, "pywebview ist nicht installiert (`pip install fotocull[desktop]`).")

    holder: dict = {}
    window = webview.create_window(
        "fotocull", f"http://127.0.0.1:{port}/", width=1280, height=840,
        min_size=(1000, 700), js_api=Api(holder),
    )
    holder["window"] = window
    try:
        webview.start()
    except Exception as exc:               # noqa: BLE001 - z.B. weder GTK noch Qt unter Linux
        _browser(port, f"Das Fenster lässt sich nicht öffnen ({type(exc).__name__}: {exc}).")
