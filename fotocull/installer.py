"""Installation der lokalen Modelle aus der App: ein Auftrag, zwei Faelle.

(a) Der Prozess kann die Pakete des Extras `lokal` importieren: es fehlen nur
    Gewichte, die werden geladen.
(b) Er kann es nicht (DMG, oder Quellbaum ohne Extra): erst baut ``runtime`` eine
    eigene Laufzeit, dann laden die Gewichte durch sie.

Fortschritt als Dicts ``{"step", "label", "done", "total", "unit"}``; ``step`` ist
``runtime``, ``packages`` oder ``weights``. Abbruch ueber ein ``threading.Event``.
"""

from __future__ import annotations

import threading
from typing import Callable

from . import config, measure, runtime
from .measure import weights

Progress = Callable[[dict], None]


def pass_names(passes: list[str] | None) -> list[str]:
    """Die Durchgaenge mit Gewichten, in Registry-Reihenfolge; ohne Angabe alle."""
    # Ohne Angabe alle ausser den optionalen: der Zusatz kommt nur auf ausdruecklichen Wunsch.
    wanted = set(passes) if passes else {n for n, c in measure.REGISTRY.items() if not c.optional}
    unknown = wanted - set(measure.REGISTRY)
    if unknown:
        raise ValueError(f"Unbekannte Durchgänge: {', '.join(sorted(unknown))}")
    for name in sorted(wanted):                     # ein Durchgang, den dieses System nicht kann
        reason = measure.REGISTRY[name].unsupported()
        if reason and passes:
            raise ValueError(f"{name}: {reason}")
        if reason:
            wanted.discard(name)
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
    p = plan(cfg, passes)
    if p["needs_runtime"] and runtime.install_block():
        raise runtime.InstallError(runtime.install_block())
    models = weights.models_dir(cfg)
    with measure.exclusive():
        if p["needs_runtime"]:               # auch die Aktualisierung einer veralteten Laufzeit
            runtime.build(progress, cancel, False, p["weights_mb"])
        elif p["weights_mb"]:
            runtime.check_disk(p["weights_mb"], packages_mb=0)
        notes = _weights(p["passes"], cfg, models, progress, cancel)
    if passes and "vlm_tags" in passes and not notes:
        config.save(config.USER_CONFIG, "measure", {"vlm_tags": True})   # der Zusatz laeuft ab jetzt mit
    return {"mode": measure.mode(), "installed": p["passes"], "notes": notes}


def _weights(names: list[str], cfg: dict, models, progress: Progress,
             cancel: threading.Event) -> list[str]:
    """Gewichte laden. Die Downloader (pyiqa, Hugging Face, InsightFace) melden
    keine Bytes, also schaut ein Thread, wie der Gewichteordner waechst: das ist
    ungefaehr, aber ehrlich, und es gilt fuer jeden Weg gleich."""
    if not names:
        return []
    current = {"name": names[0], "base": runtime.dir_mb(models)}
    stop = threading.Event()

    def watch() -> None:
        while not stop.wait(0.8):
            size = measure.REGISTRY[current["name"]].size_mb
            done = min(size, max(0.0, runtime.dir_mb(models) - current["base"]))
            progress({"step": "weights", "label": f"Gewichte: {current['name']}",
                      "done": done, "total": size, "unit": "MB"})

    def on_step(label: str) -> None:
        name = label.split(":", 1)[0]
        if name in measure.REGISTRY:
            current.update(name=name, base=runtime.dir_mb(models))

    t = threading.Thread(target=watch, daemon=True)
    t.start()
    try:
        return measure.download_locked(cfg, None, on_step, names, cancel)
    finally:
        stop.set()
        t.join(2)
