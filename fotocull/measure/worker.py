"""Unterprozess fuer die Messung in der eigenen Laufzeit.

Aufruf: ``python -m fotocull.measure.worker <run|download|bench|serve>``. Die
Anfrage steht als eine JSON-Zeile auf stdin (bei ``serve``: eine je Anfrage). Auf
stdout steht je Ereignis genau eine JSON-Zeile:

    {"event": "progress", "done": 3, "total": 90, "current": "aesthetic: IMG_1.ARW"}
    {"event": "step", "label": "aesthetic: lade ..."}
    {"event": "result", "value": ...}
    {"event": "error", "message": "..."}

Alles, was Bibliotheken auf stdout schreiben (tqdm, print), wird nach stderr
umgeleitet: das Protokoll gehoert allein diesem Modul.

Die SQLite-Datei oeffnet der Worker selbst; der Elternprozess haelt waehrend des
Laufs nichts offen. Die Laufzeit hat kein fastapi, darum importiert dieses Modul
nur das, was die Messung braucht.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path

os.environ["FOTOCULL_WORKER"] = "1"      # measure.mode() meldet hier immer "inprocess"


def _registry(spec: str | None):
    """Nur fuer die Tests: ``modul:name`` einer Attrappen-Registry. Ohne ausdruecklich
    gesetzte Variable gilt der Eintrag nicht, ein Worker laedt sonst keinen
    fremden Code."""
    if not spec or os.environ.get("FOTOCULL_WORKER_ALLOW_REGISTRY") != "1":
        return None
    module, _, name = spec.partition(":")
    return getattr(importlib.import_module(module), name)


def main(argv: list[str]) -> int:
    proto = sys.stdout
    sys.stdout = sys.stderr

    def emit(**event) -> None:
        proto.write(json.dumps(event, ensure_ascii=False) + "\n")
        proto.flush()

    cmd = argv[1] if len(argv) > 1 else ""
    try:
        if cmd == "serve":
            return _serve(emit)
        request = json.loads(sys.stdin.readline())
        from fotocull import db, measure

        if request.get("state"):
            db.STATE = Path(request["state"])
        cfg = request.get("cfg") or {}
        if cmd == "run":
            con = db.connect(Path(request["shoot"]), create=False)
            try:
                n, notes = measure.run(
                    Path(request["shoot"]), con, cfg,
                    lambda d, t, c: emit(event="progress", done=d, total=t, current=c),
                    genre=request.get("genre"), registry=_registry(request.get("registry")),
                    allow_download=bool(request.get("allow_download")))
            finally:
                con.close()
            emit(event="result", value={"measured": n, "notes": notes})
        elif cmd == "download":
            notes = measure.download(
                cfg, _registry(request.get("registry")),
                lambda label: emit(event="step", label=label),
                passes=request.get("passes"))
            emit(event="result", value={"notes": notes})
        elif cmd == "bench":
            from fotocull.measure import bench

            con = db.connect(Path(request["shoot"]), create=False)
            try:
                value = bench.run(Path(request["shoot"]), con, cfg, int(request.get("n", 12)),
                                  request.get("names"), lambda m: emit(event="step", label=m),
                                  registry=_registry(request.get("registry")),
                                  allow_download=bool(request.get("allow_download")))
            finally:
                con.close()
            emit(event="result", value=value)
        else:
            emit(event="error", message=f"unbekannter Befehl: {cmd!r}")
            return 2
        return 0
    except KeyboardInterrupt:
        return 130
    except Exception as exc:                                  # noqa: BLE001
        emit(event="error", message=f"{type(exc).__name__}: {exc}")
        return 1


def _serve(emit) -> int:
    """Langlebig: haelt SigLIP geladen und beantwortet Textanfragen zeilenweise."""
    from fotocull.measure import embedding

    emit(event="ready")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        request = json.loads(line)
        if request.get("op") == "quit":
            break
        try:
            vectors, scale, bias = embedding.encode_prompts(
                request["texts"], Path(request["models_dir"]) if request.get("models_dir") else None,
                offline=bool(request.get("offline")))
            emit(id=request.get("id"), vectors=vectors.tolist(), logit_scale=scale, logit_bias=bias)
        except Exception as exc:                              # noqa: BLE001
            emit(id=request.get("id"), error=f"{type(exc).__name__}: {exc}")
    embedding.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
