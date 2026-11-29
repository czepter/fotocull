"""Der Rahmen um den Fortschritt der Installation: Schrittnummer, Zaehler ohne Rueckschritt,
Dauer und der Hinweis, wenn lange nichts Neues kommt.

Nur Standardbibliothek (laeuft auch in der eingefrorenen App). ``Frame`` ist selbst ein
Fortschrittsempfaenger: ``runtime.build`` und ``installer`` melden Dicts hinein, der Rahmen
ergaenzt sie und reicht sie weiter. Die Felder, die dazukommen:

``n``/``of``/``title``  Schritt 2 von 4: Pakete
``done``                nie kleiner als zuvor im selben Schritt (``phase`` setzt oben auf)
``elapsed``             Sekunden seit dem Start, ``step_seconds`` seit Beginn des Schritts
``idle``/``note``       ab ``IDLE_S`` Sekunden ohne neue Zeile und ohne neue Bytes
``plan_mb``             der geplante Download insgesamt
"""

from __future__ import annotations

import threading
import time
from typing import Callable

STEP_TITLES = {"runtime": "Laufzeit", "packages": "Pakete", "check": "Prüfen", "weights": "Gewichte"}
IDLE_S = 60                  # so lange darf nichts Neues kommen, bevor wir es sagen
HEARTBEAT_S = 1.0


class Frame:
    def __init__(self, sink: Callable[[dict], None], steps: list[str], plan_mb: float = 0.0,
                 passes: list[str] | None = None, clock: Callable[[], float] = time.monotonic,
                 idle_after: float = IDLE_S) -> None:
        self.sink = sink
        self.steps = list(steps)
        self.plan_mb = plan_mb
        self.clock = clock
        self.idle_after = idle_after
        self.t0 = clock()
        self.lock = threading.RLock()
        self.cur: str | None = None
        self.step_t0 = self.t0
        self.phase: str | None = None
        self.offset = 0.0
        self.last_done = 0.0
        self.sig: tuple | None = None
        self.t_change = self.t0
        self.last: dict | None = None
        self.passes_state = {n: "wartet" for n in passes or []}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- Empfaenger
    def __call__(self, ev: dict) -> None:
        with self.lock:
            out = self._compose(ev)
        self.sink(out)

    def _compose(self, ev: dict) -> dict:
        now = self.clock()
        self.last = ev
        out = dict(ev)
        step = ev.get("step") or self.cur or (self.steps[0] if self.steps else "runtime")
        # Nur vorwaerts: ein spaeter Aufruf eines frueheren Schritts bleibt im aktuellen.
        if self.cur in self.steps and step in self.steps and self.steps.index(step) < self.steps.index(self.cur):
            step = self.cur
        if step != self.cur:
            self.cur, self.step_t0, self.phase = step, now, None
            self.offset = self.last_done = 0.0
        out["step"] = step
        if "passes_state" in ev:
            self.passes_state = dict(ev["passes_state"])
        # Zaehler: im Schritt nie zurueck; eine neue Phase (uv, dann Python) zaehlt oben drauf.
        raw = ev.get("done")
        if ev.get("unit") == "MB" and raw is not None:
            if ev.get("phase") != self.phase:
                self.phase = ev.get("phase")
                self.offset = self.last_done
            self.last_done = max(self.last_done, self.offset + float(raw))
        out["done"] = self.last_done if (self.last_done or ev.get("unit") == "MB") else ev.get("done")
        if ev.get("unit") != "MB" and self.last_done:
            out["unit"] = "MB"                     # der Zaehler des Schritts bleibt stehen
        # Nichts Neues? Zeile und Bytes, nicht die Uhr, entscheiden.
        sig = (step, ev.get("label"), round(self.last_done, 1))
        if sig != self.sig:
            self.sig, self.t_change = sig, now
        idle = now - self.t_change
        quiet = idle >= self.idle_after
        out.update({
            "n": self.steps.index(step) + 1 if step in self.steps else None,
            "of": len(self.steps) or None,
            "title": STEP_TITLES.get(step, ""),
            "elapsed": int(now - self.t0), "step_seconds": int(now - self.step_t0),
            "idle": int(idle) if quiet else 0,
            "note": f"läuft noch, keine neue Ausgabe seit {int(idle)} s" if quiet else None,
            "plan_mb": self.plan_mb, "passes_state": dict(self.passes_state),
        })
        return out

    # ---- Herzschlag: die Anzeige lebt auch, wenn ein Schritt lange still ist
    def tick(self) -> None:
        with self.lock:
            if self.last is None:
                return
            out = self._compose(self.last)
        self.sink(out)

    def __enter__(self) -> "Frame":
        def beat() -> None:
            while not self._stop.wait(HEARTBEAT_S):
                try:
                    self.tick()
                except Exception:                  # noqa: BLE001 - der Herzschlag kippt nichts
                    pass

        self._thread = threading.Thread(target=beat, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(2)
