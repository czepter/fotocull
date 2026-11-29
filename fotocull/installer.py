"""Installation der lokalen Modelle aus der App: ein Auftrag, zwei Faelle.

(a) Der Prozess kann die Pakete des Extras `lokal` importieren: es fehlen nur
    Gewichte, die werden geladen.
(b) Er kann es nicht (DMG, oder Quellbaum ohne Extra): erst baut ``runtime`` eine
    eigene Laufzeit, dann laden die Gewichte durch sie.

Fortschritt als Dicts ``{"step", "label", "done", "total", "unit"}``; ``step`` ist
``runtime``, ``packages``, ``check`` oder ``weights``; ``fortschritt.Frame`` ergaenzt Schrittnummer,
Dauer und den Hinweis bei Stille. Abbruch ueber ein ``threading.Event``.
"""

from __future__ import annotations

import threading
from typing import Callable

from . import config, measure, runtime
from .fortschritt import Frame
from .measure import weights

Progress = Callable[[dict], None]


def pass_names(passes: list[str] | None) -> list[str]:
    """Die Durchgaenge mit Gewichten, in Registry-Reihenfolge; ohne Angabe alle."""
    # Ohne Angabe alle ausser den optionalen: der Zusatz kommt nur auf ausdruecklichen Wunsch.
    wanted = set(passes) if passes else {n for n, c in measure.REGISTRY.items() if not c.optional}
    unknown = wanted - set(measure.REGISTRY)
    if unknown:
        raise ValueError(f"Unbekannte Durchgänge: {', '.join(sorted(unknown))}")
    return [n for n in measure.REGISTRY if n in wanted and measure.REGISTRY[n].size_mb]


def plan(cfg: dict, passes: list[str] | None = None) -> dict:
    """Was ein Klick kosten wuerde: fehlende Gewichte und, wo noetig, die Laufzeit."""
    models = weights.models_dir(cfg)
    todo = [n for n in pass_names(passes) if not measure._make(measure.REGISTRY[n], models, cfg).cached()]
    weights_mb = sum(measure.REGISTRY[n].size_mb for n in todo)
    state = runtime.state()["state"]
    needs_runtime = measure.mode() != "inprocess" and state != "ready"
    return {"passes": todo, "weights_mb": weights_mb,
            "runtime_mb": runtime.PACKAGES_MB if needs_runtime else 0,
            "needs_runtime": needs_runtime,
            "download_mb": weights_mb + (runtime.PACKAGES_MB if needs_runtime else 0)}


def run(passes: list[str] | None, cfg: dict, progress: Progress,
        cancel: threading.Event) -> dict:
    """Installieren. Wirft ``runtime.InstallError`` (mit Text fuer die Oberflaeche),
    ``runtime.Cancelled`` oder ``measure.Busy``."""
    if cfg.get("offline"):
        raise runtime.InstallError("--offline ist gesetzt: Die Installation braucht das Netz.")
    # Ein Intel-Mac scheitert immer, auch mit eigenen Paketen; sonst nur dort, wo die Laufzeit
    # gebaut werden muesste (macOS zu alt fuer die Raeder).
    p = plan(cfg, passes)
    if runtime.install_block() and (p["needs_runtime"] or runtime.intel_mac()):
        raise runtime.InstallError(runtime.install_block())
    models = weights.models_dir(cfg)
    # Der Rahmen nummeriert die Schritte ("Schritt 2 von 4"), haelt Zaehler monoton und meldet
    # Stille. Ohne neue Laufzeit bleibt allein der Schritt Gewichte.
    steps = (["runtime", "packages", "check"] if p["needs_runtime"] else []) + (
        ["weights"] if p["passes"] else [])
    with measure.exclusive(), Frame(progress, steps, p["download_mb"], p["passes"]) as frame:
        if p["needs_runtime"]:               # auch die Aktualisierung einer veralteten Laufzeit
            runtime.build(frame, cancel, False, p["weights_mb"])
        elif p["weights_mb"]:
            runtime.check_disk(p["weights_mb"], packages_mb=0)
        notes = _weights(p["passes"], cfg, models, frame, cancel)
    if passes and "vlm_tags" in passes and not notes:
        config.save(config.USER_CONFIG, "measure", {"vlm_tags": True})   # der Zusatz laeuft ab jetzt mit
    return {"mode": measure.mode(), "installed": p["passes"], "notes": notes}


class WeightsProgress:
    """Gesamtfortschritt der Gewichte ueber alle Durchgaenge. Die Downloader melden keine Bytes,
    also misst ``measure`` (Standard: der Gewichteordner, nichts sonst), wie der Ordner waechst.

    Je Durchgang zaehlt das Wachstum seit dem Start, gedeckelt auf seine Groesse und nie rueckwaerts:
    Hugging Face schreibt ``.incomplete`` und benennt um; ein Scan mittendrin kann eine Datei
    zweimal oder gar nicht sehen. Ist ein Durchgang fertig, gilt seine ganze Groesse, auch wenn er
    kleiner ausfiel als geschaetzt: die Anzeige geht sauber zum naechsten ueber."""

    def __init__(self, names: list[str], emit: Progress, measure_mb: Callable[[], float],
                 sizes: dict[str, float] | None = None) -> None:
        self.names = list(names)
        self.sizes = sizes or {n: float(measure.REGISTRY[n].size_mb) for n in self.names}
        self.total = sum(self.sizes.values())
        self.emit, self.measure_mb = emit, measure_mb
        self.state = {n: "wartet" for n in self.names}
        self.cur: str | None = None
        self.before = 0.0                    # Summe der fertigen Durchgaenge
        self.grown = 0.0                     # Wachstum des laufenden, nie zurueck
        self.base = 0.0
        self.lock = threading.Lock()

    def _finish_current(self) -> None:
        if self.cur is not None:
            self.before += self.sizes[self.cur]
            self.state[self.cur] = "fertig"
            self.grown = 0.0

    def start(self, name: str) -> None:
        """Ein Durchgang beginnt. Was in der Reihenfolge davor liegt und nie begann (zwischengespeichert,
        uebersprungen), gilt als erledigt."""
        if name not in self.sizes:
            return
        with self.lock:
            if name == self.cur:
                return
            self._finish_current()
            for earlier in self.names[:self.names.index(name)]:
                if self.state[earlier] == "wartet":
                    self.state[earlier] = "fertig"
                    self.before += self.sizes[earlier]
            self.cur, self.base = name, self.measure_mb()
            self.state[name] = "lädt"
        self.poll()

    def poll(self) -> None:
        with self.lock:
            if self.cur is not None:
                size = self.sizes[self.cur]
                self.grown = max(self.grown, min(size, max(0.0, self.measure_mb() - self.base)))
            ev = self._event()
        self.emit(ev)

    def finish(self) -> None:
        """Alle Durchgaenge sind durch (auch die uebersprungenen): der Balken ist voll."""
        with self.lock:
            self._finish_current()
            self.cur = None
            for n in self.names:
                if self.state[n] != "fertig":
                    self.state[n] = "fertig"
                    self.before += self.sizes[n]
            ev = self._event()
        self.emit(ev)

    def _event(self) -> dict:
        n = len(self.names)
        if self.cur is None:
            label, detail = ("Gewichte", None) if self.before else ("Gewichte: Start", None)
            pass_done = pass_total = None
        else:
            i = self.names.index(self.cur) + 1
            detail = f"{self.cur} ({i} von {n})"
            label = f"Gewichte: {detail}"
            pass_done, pass_total = self.grown, self.sizes[self.cur]
        return {"step": "weights", "label": label, "detail": detail,
                "done": min(self.total, self.before + self.grown), "total": self.total, "unit": "MB",
                "pass": self.cur, "pass_done": pass_done, "pass_total": pass_total,
                "passes_state": dict(self.state)}


def _weights(names: list[str], cfg: dict, models, progress: Progress,
             cancel: threading.Event) -> list[str]:
    """Gewichte laden. Die Downloader (pyiqa, Hugging Face, InsightFace) melden
    keine Bytes, also schaut ein Thread, wie der Gewichteordner waechst: das ist
    ungefaehr, aber ehrlich, und es gilt fuer jeden Weg gleich."""
    if not names:
        return []
    track = WeightsProgress(names, progress, lambda: runtime.dir_mb(models, unique=True))
    stop = threading.Event()

    def watch() -> None:
        while not stop.wait(0.8):
            track.poll()

    def on_step(label: str) -> None:
        name = label.split(":", 1)[0]
        if name in measure.REGISTRY:
            track.start(name)

    track.poll()                                   # sofort: "Gewichte: Start"
    t = threading.Thread(target=watch, daemon=True)
    t.start()
    try:
        notes = measure.download_locked(cfg, None, on_step, names, cancel)
    finally:
        stop.set()
        t.join(2)
    track.finish()
    return notes
