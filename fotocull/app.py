"""Desktop-Huelle.

Das Zurueckschreiben der Sidecars war nie das Problem - das tut der
Python-Prozess. Was der Browser nicht kann, ist der Weg hinein: ein
``<input webkitdirectory>`` liefert Datei-Handles, aber keinen absoluten Pfad.
Den liefert der native Dialog.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from . import config, plattform, server


class Api:
    """Was das Fenster dem JavaScript anbietet. Genau eine Sache."""

    def __init__(self, window_holder: dict) -> None:
        self.holder = window_holder

    def choose_folder(self) -> str | None:
        import webview

        window = self.holder.get("window")
        # pywebview 6 nennt es FileDialog.FOLDER; FOLDER_DIALOG ist dort veraltet, in 5 das einzige.
        kind = getattr(getattr(webview, "FileDialog", None), "FOLDER", None) or webview.FOLDER_DIALOG
        result = window.create_file_dialog(kind)
        return str(result[0]) if result else None


def _browser_oeffnen(url: str) -> None:
    """Die Adresse im Standardbrowser oeffnen. Ohne Browser reicht die Adresse in der Meldung."""
    import webbrowser

    try:
        webbrowser.open(url)
    except Exception:                      # noqa: BLE001
        pass


def _warten_bis_er_lauscht(srv, thread, timeout: float = 30.0) -> bool:
    """Wartet, bis uvicorn Verbindungen annimmt (``srv.started``). ``False``, wenn der Server-Thread
    vorher endet (Port belegt) oder die Zeit ablaeuft. Eine Abfrage des Ports taugte nicht:
    sie gelaenge auch gegen ein anderes Programm, das den Port schon haelt."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if srv.started:
            return True
        if not thread.is_alive():
            return False
        time.sleep(0.05)
    return False


def _browser(port: int, grund: str, srv=None, thread=None) -> None:
    """Ohne Fenster (Windows ohne WebView2, pywebview oder GTK/Qt fehlen): die Oberflaeche
    im Browser oeffnen und den Server am Leben halten, bis der Prozess beendet wird. Der
    Server laeuft schon im Hintergrund-Thread (``srv``, ``thread``). Beenden: Strg+C, oder der
    Knopf "Beenden" auf der Startseite (``server.quit_hook``)."""
    url = f"http://127.0.0.1:{port}/"
    if srv is not None and not _warten_bis_er_lauscht(srv, thread):
        raise SystemExit(
            f"{grund}\nDer Server startet nicht: Port {port} ist vermutlich belegt (läuft fotocull "
            f"schon?). Anderer Port: fotocull ui --desktop --port {port + 1}")
    print(f"{grund}\nfotocull läuft im Browser: {url}  (beenden mit Strg+C oder „Beenden“ in der Oberfläche)",
          flush=True)
    stop = threading.Event()
    server.quit_hook = stop.set
    _browser_oeffnen(url)
    try:
        while not stop.wait(0.5):
            if thread is not None and not thread.is_alive():
                raise SystemExit("Der Server von fotocull ist unerwartet beendet worden.")
    except KeyboardInterrupt:
        pass
    finally:
        server.quit_hook = None
        if srv is not None:
            srv.should_exit = True
            thread.join(5)


def run(shoot: Path | None = None, port: int | None = None) -> None:
    # Diese Huelle startet uvicorn selbst, nicht ueber server.serve(). Der
    # Umzug der Merkliste haengt also hier mit dran, sonst laeuft er nie.
    server.migrate_recent()
    cfg = config.load(shoot)
    port = port or cfg["ui"]["port"]
    server.restore(shoot)

    import uvicorn

    srv = uvicorn.Server(uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="warning",
                                        timeout_graceful_shutdown=2))

    def serve() -> None:
        try:
            srv.run()
        except SystemExit:                 # uvicorn endet bei einem Startfehler (Port belegt) so;
            pass                           # _browser meldet es, der Thread soll dabei nicht laut werden

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()

    try:
        import webview
    except ImportError:
        return _browser(port, "pywebview ist nicht installiert (`pip install fotocull[desktop]`).", srv, thread)

    if not plattform.webview2_installed():
        # Ohne WebView2 nimmt pywebview still den Internet-Explorer-Motor (MSHTML), und die
        # Oberflaeche liefe dort kaputt. Besser der Browser, mit einem Hinweis, was fehlt.
        return _browser(port, "Die WebView2-Laufzeit von Microsoft fehlt (sie steckt in Windows 11 und im "
                              "aktuellen Edge; https://developer.microsoft.com/microsoft-edge/webview2/).",
                        srv, thread)

    holder: dict = {}
    window = webview.create_window(
        "fotocull", f"http://127.0.0.1:{port}/", width=1280, height=840,
        min_size=(1000, 700), js_api=Api(holder),
    )
    holder["window"] = window
    try:
        # Windows: ausdruecklich WebView2 (Edge), nie der alte MSHTML-Ersatz.
        webview.start(gui="edgechromium") if plattform.is_windows() else webview.start()
    except Exception as exc:               # noqa: BLE001 - z.B. weder GTK noch Qt unter Linux
        _browser(port, f"Das Fenster lässt sich nicht öffnen ({type(exc).__name__}: {exc}).", srv, thread)
