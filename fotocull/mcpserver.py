"""MCP-Server ueber stdin/stdout, damit ein MCP-Client (ein KI-Agent) fotocull bedienen kann.

Ohne neue Abhaengigkeit: JSON-RPC 2.0, eine Nachricht je Zeile, UTF-8. Gestartet mit
``fotocull mcp`` oder ``.../fotocull.app/Contents/MacOS/fotocull mcp``.

Drei Regeln, an denen alles haengt:

- **stdout gehoert dem Protokoll.** ``main`` dupliziert den echten Dateideskriptor 1 fuer den
  Schreiber und biegt danach fd 1 auf stderr um. Jedes ``print`` in fotocull und jeder
  Kindprozess (DNG Converter, Worker der Messung) landet im Log, nie im Protokoll.
- **Lange Werkzeuge blockieren die Schleife nicht.** Jeder ``tools/call`` laeuft in einem
  eigenen Thread; der Leser antwortet weiter auf ``ping`` und nimmt
  ``notifications/cancelled`` an. Die Stufen der Pipeline sind dieselben wie in der
  Oberflaeche (``server.execute_stage``), samt Abbruch ueber ``Job.progress``.
- **Nichts wird geladen.** Der Server installiert keine Modelle und holt keine Gewichte;
  fehlt etwas, sagen die Werkzeuge es und verweisen auf die Einstellungen der App.
"""

from __future__ import annotations

import base64
import contextlib
import json
import math
import os
import signal
import sys
import threading
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Callable

from . import __version__, config, db, dng, index, lock, measure, runtime, server, zeroshot
from . import plattform
from .pathutil import canonical

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

INSTRUCTIONS = (
    "fotocull wählt aus Raw-Shootings (Hochzeit, Portrait, Landschaft) lokal die besten Bilder aus. "
    "`shoot` ist immer der absolute Pfad des Ordners mit den Raws. Üblicher Ablauf: `shoot_status`, "
    "`scan` (einlesen, prüfen, messen, Serien), `score`, `select`, dann mit `list_images` und "
    "`get_preview` ansehen, mit `set_decision` korrigieren und mit `export_xmp` schreiben "
    "(zuerst als Probelauf). Alles rechnet auf dieser Maschine; Modelle werden von hier aus nie "
    "installiert oder geladen, dafür dienen die Einstellungen der App (`models_status`). "
    "Lange Werkzeuge melden Fortschritt, wenn die Anfrage einen progressToken hat."
)

# Fortschritt hoechstens so oft je Sekunde melden.
PROGRESS_INTERVAL = 0.25
# So lange darf das Textmodell (Suche, Prompts) nach der letzten Suche im Speicher bleiben.
TEXT_IDLE = 120.0
MAX_NOTES = 30
MAX_FILES = 200

# JSON-RPC
PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL = (
    -32700, -32600, -32601, -32602, -32603)


def log(message: str) -> None:
    print(f"fotocull mcp: {message}", file=sys.stderr, flush=True)


class ToolError(Exception):
    """Ein Werkzeug scheitert mit einem Text fuer den Agenten (``isError``)."""


class Rpc(Exception):
    """Ein Protokollfehler mit Code (-32602 und Freunde)."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class Cancelled(BaseException):
    """Der Client hat die Anfrage abgebrochen; es folgt keine Antwort."""


# ------------------------------------------------------------------ Werkzeug-Rahmen

@dataclass
class Tool:
    name: str
    description: str
    properties: dict[str, dict]
    required: tuple[str, ...]
    handler: Callable[["Call", dict], Any]
    read_only: bool = False
    destructive: bool = False
    idempotent: bool = False

    def schema(self) -> dict:
        return {"type": "object", "properties": self.properties,
                "required": list(self.required), "additionalProperties": False}

    def describe(self) -> dict:
        return {"name": self.name, "description": self.description,
                "inputSchema": self.schema(),
                "annotations": {"readOnlyHint": self.read_only,
                                "destructiveHint": self.destructive and not self.read_only,
                                "idempotentHint": self.idempotent or self.read_only,
                                "openWorldHint": False}}


class Call:
    """Ein laufender ``tools/call``: Abbruch, Fortschritt, Einstellungen des Servers."""

    def __init__(self, request_id: Any, offline: bool, notify: Callable[[dict], None] | None,
                 token: Any = None) -> None:
        self.id = request_id
        self.offline = offline
        self.cancel = threading.Event()
        self._notify = notify
        self._token = token
        self._last = 0.0
        self._base = 0               # Fortschritt frueherer Abschnitte: er darf nie zurueckgehen
        self._prev = 0
        self._sent = -1              # zuletzt gemeldeter Wert: es werden nur groessere gemeldet

    def check(self) -> None:
        if self.cancel.is_set():
            raise Cancelled()

    def progress(self, done: int, total: int, message: str = "") -> None:
        """Vom Fortschrittsruf der Stufe. Bricht ab, wenn der Client es wollte; meldet
        sonst hoechstens ein paar Mal je Sekunde, und nur Werte, die groesser sind als der
        zuletzt gemeldete (die Spezifikation verlangt streng steigenden ``progress``)."""
        self.check()
        if self._token is None or self._notify is None:
            return
        if done < self._prev:                      # naechster Abschnitt (Technik nach Einlesen)
            self._base += self._prev
        self._prev = done
        value = self._base + done
        if value <= self._sent:                    # derselbe Wert (Warteschleife) oder Abschnittsbeginn
            return
        now = time.monotonic()
        if now - self._last < PROGRESS_INTERVAL and done < total:
            return
        self._last = now
        self._sent = value
        self._notify({"jsonrpc": "2.0", "method": "notifications/progress", "params": {
            "progressToken": self._token, "progress": value,
            "total": max(self._base + total, value), "message": message}})


class _Job(server.Job):
    """Der Auftrag der Oberflaeche, mit dem Abbruch und dem Fortschritt des Clients."""

    call: Call

    def progress(self, done: int, total: int, current: str) -> None:
        super().progress(done, total, current)           # wirft KeyboardInterrupt beim Abbruch
        self.call.progress(done, total, current)


# ------------------------------------------------------------------ Hilfen der Werkzeuge

def _path(value: str) -> Path:
    return canonical(value)


def _open(call: Call, args: dict, need_index: bool = True) -> server.Shoot:
    """Das Shooting zu ``args["shoot"]``: ein Ordner, dessen Konfiguration frisch gelesen ist."""
    path = _path(args["shoot"])
    if not path.is_dir():
        raise FileNotFoundError(f"Ordner existiert nicht: {path}")
    if need_index and not db.db_path(path).exists():
        raise FileNotFoundError(f"Noch nicht eingelesen: {path}. Erst `scan` aufrufen.")
    shoot = server.Shoot(path)
    # Immer: dieser Server installiert und laedt nichts, egal ob --offline gesetzt war. Das
    # Flag sperrt Installation und Download und geht an den Worker der Laufzeit (_remote_cfg).
    shoot.cfg["offline"] = True
    return shoot


def _detail(exc: server.HTTPException) -> str:
    return str(exc.detail)


def _slim(item: dict) -> dict:
    """Die Kachel ohne das, was dem Agenten nichts sagt (Hash der Datei im Cache)."""
    return {k: v for k, v in item.items() if k != "preview_sha1"}


def _cut(items: list, limit: int) -> dict:
    return {"items": items[:limit], "total": len(items)} if len(items) > limit else {"items": items}


def _run_stage(call: Call, shoot: server.Shoot, stage: str, params: dict,
               create: bool = False, genre: str | None = None, models: bool = False) -> dict:
    """Eine Stufe so ausfuehren wie die Oberflaeche: unter der Sperre des Shootings, mit
    ihrem Code (``server.execute_stage``) und mit Abbruch ueber den Fortschrittsruf.
    Eine neue Arbeitsweise wird erst unter der Sperre gesetzt (sie schreibt fotocull.toml und
    die Wertung, worauf ein anderer Lauf nicht gleichzeitig rechnen darf). ``models``: zusaetzlich
    die globale Sperre der Modelle, immer erst nach der des Shootings (wie ``measure.run``)."""
    job = _Job(id=0, stage=stage, shoot=shoot.key, cancel=call.cancel)
    job.call = call
    with lock.shoot_lock(shoot.path), (lock.models_lock() if models else contextlib.nullcontext()):
        if genre:
            server.set_genre(shoot, genre)               # wie `--genre` der Kommandozeile
        server.execute_stage(job, shoot, params, create=create)
    notes = job.notes
    return {"stage": stage, "result": job.result,
            "notes": notes[:MAX_NOTES] + ([f"... und {len(notes) - MAX_NOTES} weitere"]
                                          if len(notes) > MAX_NOTES else [])}


def _passes(value: list[str] | None) -> list[str] | None:
    if not value:
        return None
    unknown = [n for n in value if n not in measure.REGISTRY]
    if unknown:
        raise ValueError(f"Unbekannte Durchgänge: {', '.join(unknown)}. "
                         f"Bekannt: {', '.join(measure.REGISTRY)}")
    return list(value)


class _IdleRelease:
    """Gibt nach ``delay`` Sekunden ohne ``touch`` das Textmodell frei. Der Server lebt so lange
    wie der Agent; ein Modell von 4 GB, das nach einer Suche liegen bleibt, fehlt der
    Messung in der Oberflaeche."""

    def __init__(self) -> None:
        self._timer: threading.Timer | None = None
        self._guard = threading.Lock()

    def touch(self) -> None:
        with self._guard:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(TEXT_IDLE, self._fire)
            self._timer.daemon = True
            self._timer.start()

    def _fire(self) -> None:
        with self._guard:
            self._timer = None
        try:
            measure.release_text()
        except Exception as exc:                             # noqa: BLE001
            log(f"Textmodell nicht freigegeben: {exc}")

    def cancel(self) -> None:
        with self._guard:
            timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()


_text_idle = _IdleRelease()


# ------------------------------------------------------------------ Werkzeuge

def t_list_shoots(call: Call, args: dict) -> dict:
    out, seen = [], set()
    for entry in server.api_recent():
        seen.add(entry["path"])
        stats = entry.get("stats") or {}
        out.append({"path": entry["path"], "name": entry.get("name"),
                    "available": entry["available"], "archived": entry["archived"],
                    "images": entry.get("images"), "opened_at": entry.get("opened_at"),
                    "next_step": stats.get("cta"), "counts": stats.get("counts"),
                    "date": stats.get("date")})
    for path in db.known():                       # eingelesen, aber nicht (mehr) in der Merkliste
        if str(path) not in seen:
            seen.add(str(path))
            out.append({"path": str(path), "name": path.name, "available": path.is_dir(),
                        "archived": False})
    return {"shoots": out}


def t_shoot_status(call: Call, args: dict) -> dict:
    shoot = _open(call, args, need_index=False)
    cfg = shoot.cfg
    converter = dng.converter_path(cfg)
    dng_info = {"converter_found": converter is not None,
                "converter": str(converter) if converter else None}
    if not db.db_path(shoot.path).exists():
        return {"path": shoot.key, "indexed": False,
                "raws_on_disk": len(index.find_raws(shoot.path, cfg)),
                "genre": cfg["shoot"]["genre"], "dng": dng_info,
                "hint": "Noch nicht eingelesen: `scan` aufrufen."}
    info = server.api_shoot(shoot)
    dng_info["failed"] = info["counts"]["dng_failed"]
    if dng_info["failed"]:
        dng_info["hint"] = "`scan` mit retry_dng=true versucht die gescheiterten Raws erneut."
    return {
        "path": info["path"], "name": info["name"], "indexed": True,
        "counts": info["counts"], "phases": info["phases"], "runs": info["runs"],
        "genre": info["genre"], "genre_set": info["genre_set"], "dng": dng_info,
        "models_ready": info["models_ready"],
        "measure": info["measure"], "scoring_ready": info["scoring_ready"],
        "formula": info["formula"], "offline": info["offline"],
        "nested": [{"path": n["path"], "relation": n["relation"]} for n in info["nested"]],
        "models_hint": None if info["models_ready"] else (
            "Die Modelle dieser Arbeitsweise sind nicht vollständig installiert. "
            "In der App unter Einstellungen › Lokale Modelle installieren."),
    }


def t_set_genre(call: Call, args: dict) -> dict:
    shoot = _open(call, args, need_index=False)
    with lock.shoot_lock(shoot.path):
        return server.set_genre(shoot, args["genre"])


def t_scan(call: Call, args: dict) -> dict:
    path = _path(args["shoot"])
    found = server.inspect(path)
    if not found["ok"]:
        raise ValueError(found["reason"])
    shoot = _open(call, args, need_index=False)
    out = _run_stage(call, shoot, "scan", {"retry": bool(args.get("retry_dng"))}, create=True,
                     genre=args.get("genre"))
    server.touch_recent(path, path.name, found["images"])
    return out


def t_measure(call: Call, args: dict) -> dict:
    shoot = _open(call, args)
    passes = _passes(args.get("passes"))
    if passes:
        shoot.cfg["measure"]["passes"] = passes
    # download bleibt aus: fehlende Gewichte uebergeht der Durchgang mit einer Anmerkung.
    out = _run_stage(call, shoot, "measure", {"genre": args.get("genre"), "download": False},
                     genre=args.get("genre"))
    out["models_ready"] = measure.ready(shoot.cfg)
    return out


def t_score(call: Call, args: dict) -> dict:
    shoot = _open(call, args)
    stage = "rescore" if args.get("neu") else "score"
    # Fehlen die Textvektoren der Prompts im Cache, laedt die Bewertung das SigLIP-Textmodell:
    # dann gehoert sie unter die globale Sperre der Modelle (nie zugleich mit einer Messung in
    # einem anderen Prozess) und gibt es danach wieder frei.
    if zeroshot._cache_file(measure.Embedding.model_id).is_file():
        return _run_stage(call, shoot, stage, {}, genre=args.get("genre"))
    try:
        return _run_stage(call, shoot, stage, {}, genre=args.get("genre"), models=True)
    finally:
        measure.release_text()


def t_select(call: Call, args: dict) -> dict:
    shoot = _open(call, args)
    return _run_stage(call, shoot, "select", {"highlights": args.get("highlights", 30),
                                              "full": args.get("full", 550)},
                      genre=args.get("genre"))


def _filters(args: dict) -> dict:
    return {k: args.get(k) for k in ("phase", "tier", "tag", "verdict", "seen", "role", "eyes_closed", "scored",
                                       "focus_miss")} | {
        "sort": args.get("sort") or "time"}


def t_list_images(call: Call, args: dict) -> dict:
    shoot = _open(call, args)
    limit, offset = args.get("limit", 50), args.get("offset", 0)
    filters = _filters(args)
    con = shoot.con(create=False)
    try:
        total = server.count_images(con, **{k: v for k, v in filters.items() if k != "sort"})
        images = server.list_images(con, limit, offset, **filters)
    finally:
        con.close()
    return {"total": total, "offset": offset, "limit": limit, "images": [_slim(i) for i in images]}


def t_get_image(call: Call, args: dict) -> dict:
    shoot = _open(call, args)
    item = server.image_detail(shoot, args["image_id"], mark_seen=False, create=False)
    item["siblings"] = [_slim(s) for s in item["siblings"]]
    return _slim(item)


def t_get_preview(call: Call, args: dict) -> list[dict]:
    shoot = _open(call, args)
    edge = args.get("max_edge", 1024)
    path, op = server.preview_source(shoot, args["image_id"], create=False)
    data, (w, h) = server.preview_jpeg(path, op, edge)
    meta = {"image_id": args["image_id"], "width": w, "height": h,
            "note": "Arbeitsbild (kein Raw), auf höchstens max_edge Pixel verkleinert."}
    return [{"type": "text", "text": json.dumps(meta, ensure_ascii=False)},
            {"type": "image", "data": base64.b64encode(data).decode("ascii"),
             "mimeType": "image/jpeg"}]


def t_search(call: Call, args: dict) -> dict:
    shoot = _open(call, args)
    # Das Textmodell gehoert zu den Modellen: waehrend einer Messung in einem anderen Prozess
    # (oder hier) laedt die Suche es nicht daneben. Statt zu warten gibt es ein klares Busy;
    # eine Messung dauert Stunden, die Suche kann danach wiederholt werden.
    try:
        with lock.models_lock():
            tiles = server.search_tiles(shoot, args["query"], args.get("limit", 24), create=False)
    finally:
        _text_idle.touch()
    return {"query": args["query"], "images": [_slim(t) for t in tiles]}


def t_similar(call: Call, args: dict) -> dict:
    shoot = _open(call, args)
    tiles = server.similar_tiles(shoot, args["image_id"], args.get("limit", 24), create=False)
    return {"image_id": args["image_id"], "images": [_slim(t) for t in tiles]}


def t_set_decision(call: Call, args: dict) -> dict:
    shoot = _open(call, args)
    # Wie in der Oberflaeche: source 'human', sonst raeumt die naechste Auswahl es wieder weg.
    # Als gesehen gilt das Bild dadurch nicht - das Durchsehen bleibt Sache des Menschen.
    return server.set_decision(shoot, args["image_id"], args["tier"], args.get("rank"),
                               mark_seen=False, create=False)


def t_export_xmp(call: Call, args: dict) -> dict:
    shoot = _open(call, args)
    write = bool(args.get("write", False))
    # Schreiben nimmt die Sperre des Shootings selbst (export.run); ein Probelauf braucht keine.
    out = server.run_export(shoot, dry_run=not write, with_list=bool(args.get("names", False)),
                            create=False, files=True)
    for key in ("written_files", "merged_files"):
        out[key] = _cut(out[key], MAX_FILES)
    return out


def t_models_status(call: Call, args: dict) -> dict:
    info = server.api_models()
    cfg = config.load()
    genres = {g: measure.ready(cfg, g) for g in sorted(measure.GENRE_PASSES)}
    return {
        "mode": info["mode"], "device": info["device"], "installed": info["installed"],
        "ready_for_genre": genres,
        "passes": [{k: r[k] for k in ("name", "model", "size", "licence", "cached", "missing",
                                       "optional")} for r in info["passes"]],
        "dng": info["dng"], "busy": info["busy"], "offline": info["offline"],
        "gpu_note": info["gpu_note"] or None, "install_blocked": info["platform"]["blocked"] or None,
        "hint": "Dieser Server installiert und lädt nichts. Fehlende Modelle in der App unter "
                "Einstellungen › Lokale Modelle installieren.",
    }


# ------------------------------------------------------------------ Schemas

def _s(description: str, **extra) -> dict:
    return {"type": "string", "description": description, **extra}


def _i(description: str, **extra) -> dict:
    return {"type": "integer", "description": description, **extra}


def _b(description: str) -> dict:
    return {"type": "boolean", "description": description}


SHOOT = _s("Absoluter Pfad des Shooting-Ordners mit den Raws (~ wird aufgelöst).", minLength=1)
IMAGE_ID = _i("ID des Bildes (aus list_images).", minimum=1)
GENRES = sorted(measure.GENRE_PASSES)
GENRE = _s("Arbeitsweise des Shootings; wird im Ordner festgehalten.", enum=GENRES)
TIERS = ("highlight", "full", "out")
TIER_FILTER = (*TIERS, "none")
LIMIT = {"limit": _i("Höchstens so viele Bilder (Vorgabe 50, höchstens 500).", minimum=1, maximum=500),
         "offset": _i("So viele Bilder überspringen.", minimum=0)}


def _tools() -> list[Tool]:
    return [
        Tool("list_shoots", "Die bekannten und zuletzt geöffneten Shootings mit Stand und nächstem Schritt.",
             {}, (), t_list_shoots, read_only=True),
        Tool("shoot_status", "Stand eines Shootings: Zahlen je Stufe, Arbeitsweise, Läufe, Zustand der "
             "DNG-Arbeitsbilder und ob die Modelle der Arbeitsweise bereit sind.",
             {"shoot": SHOOT}, ("shoot",), t_shoot_status, read_only=True),
        Tool("set_genre", "Arbeitsweise des Shootings festlegen (hochzeit, portrait, landschaft). "
             "Die Wertung folgt ihr beim nächsten Lauf; gemessene Werte bleiben gültig.",
             {"shoot": SHOOT, "genre": {**GENRE}}, ("shoot", "genre"), t_set_genre, idempotent=True),
        Tool("scan", "Einlesen, auf Schärfe prüfen, messen (wenn die Modelle da sind) und Serien bilden. "
             "Läuft lange, meldet Fortschritt und lässt sich abbrechen. Schreibt in den Zustand unter "
             "~/.fotocull und nie ins Raw. Mit genre wird die Arbeitsweise außerdem in "
             "<Shooting>/fotocull.toml festgehalten (die einzige Datei im Shooting-Ordner, "
             "neben den Sidecars von export_xmp).",
             {"shoot": SHOOT, "retry_dng": _b("Raws, deren Wandlung mit dem Adobe DNG Converter scheiterte, "
                                              "neu versuchen."), "genre": GENRE},
             ("shoot",), t_scan, idempotent=True),
        Tool("measure", "Lokale Modelle messen lassen (Stufe 1b). Fehlende Modelle werden übersprungen und "
             "in den Anmerkungen genannt, nie geladen. Läuft lange.",
             {"shoot": SHOOT, "genre": GENRE,
              "passes": {"type": "array", "items": {"type": "string"}, "description":
                         "Durchgänge, die die der Arbeitsweise ersetzen, zum Beispiel [\"tonal\"]."}},
             ("shoot",), t_measure, idempotent=True),
        Tool("score", "Bewerten (Zero-Shot über die Bildvektoren, lokal). Setzt eingelesene und gemessene "
             "Bilder voraus. Mit neu=true werden alle Bewertungen neu gerechnet; Entscheidungen von Hand "
             "bleiben.",
             {"shoot": SHOOT, "genre": GENRE, "neu": _b("Alle Bewertungen verwerfen und neu rechnen.")},
             ("shoot",), t_score, idempotent=True),
        Tool("select", "Auswählen: Highlights und Vollauswahl nach Szenen, Rollen und Quote. Entscheidungen "
             "von Hand (set_decision) bleiben, wie sie sind.",
             {"shoot": SHOOT, "genre": GENRE,
              "highlights": _i("Zahl der Highlights (Vorgabe 30).", minimum=0, maximum=10000),
              "full": _i("Größe der Vollauswahl (Vorgabe 550).", minimum=0, maximum=100000)},
             ("shoot",), t_select, idempotent=True),
        Tool("list_images", "Bilder des Shootings, wie die Kacheln der Oberfläche, mit Filtern und Sortierung.",
             {"shoot": SHOOT, "phase": _s("Phase (Unterordner), zum Beispiel \"01 Trauung\"."),
              "tier": _s("Entscheidung; \"none\" heißt nicht gewählt (weder Highlight noch Vollauswahl).",
                          enum=list(TIER_FILTER)),
              "tag": _s("Tag der Bewertung, zum Beispiel \"ring\"."),
              "verdict": _s("Ampel der technischen Prüfung, zum Beispiel \"eyes\"."),
              "seen": _b("Nur gesehene (true) oder ungesehene (false) Bilder."),
              "role": _s("Rolle im Ablauf der Reportage.", enum=["anchor", "establisher", "detail", "bracket"]),
              "eyes_closed": _b("Nur Bilder mit geschlossenen Augen."),
              "scored": _b("Nur bewertete (true) oder noch nicht bewertete (false) Bilder."),
              "focus_miss": _b("Nur Bilder mit unscharfem Motiv bei scharfem Umfeld (Fokus daneben, true) "
                               "oder beurteilte Bilder ohne diesen Befund (false)."),
              "sort": _s("Sortierung: time, score, measure oder sequence.",
                         enum=["time", "score", "measure", "sequence"]), **LIMIT},
             ("shoot",), t_list_images, read_only=True),
        Tool("get_image", "Alles, was zu einem Bild bekannt ist: Metadaten, Messwerte, Bewertung, "
             "Entscheidung, Serie.", {"shoot": SHOOT, "image_id": IMAGE_ID}, ("shoot", "image_id"),
             t_get_image, read_only=True),
        Tool("get_preview", "Das Arbeitsbild als JPEG zum Ansehen, verkleinert auf max_edge Pixel. Nie das Raw.",
             {"shoot": SHOOT, "image_id": IMAGE_ID,
              "max_edge": _i("Längste Kante in Pixel (Vorgabe 1024, höchstens 2048).",
                             minimum=64, maximum=2048)},
             ("shoot", "image_id"), t_get_preview, read_only=True),
        Tool("search", "Textsuche über die Bildvektoren (SigLIP): die Bilder, die am besten zum Text passen. "
             "Braucht Vektoren (scan mit Modellen) und das installierte Textmodell.",
             {"shoot": SHOOT, "query": _s("Suchtext, am besten englisch oder deutsch in einem Satz.", minLength=1),
              "limit": _i("Höchstens so viele Treffer (Vorgabe 24, höchstens 200).", minimum=1, maximum=200)},
             ("shoot", "query"), t_search, read_only=True),
        Tool("similar", "Die Bilder, die einem Bild im ganzen Shooting am ähnlichsten sind (Bildvektoren).",
             {"shoot": SHOOT, "image_id": IMAGE_ID,
              "limit": _i("Höchstens so viele Treffer (Vorgabe 24, höchstens 200).", minimum=1, maximum=200)},
             ("shoot", "image_id"), t_similar, read_only=True),
        Tool("set_decision", "Entscheidung für ein Bild setzen (highlight, full, out) oder mit clear die "
             "Markierung wieder dem Modell überlassen. Gilt wie eine Entscheidung von Hand und bleibt, "
             "wenn die Auswahl neu läuft.",
             {"shoot": SHOOT, "image_id": IMAGE_ID, "tier": _s("Entscheidung.", enum=[*TIERS, "clear"]),
              "rank": _i("Platz in der Folge der Highlights.", minimum=1)},
             ("shoot", "image_id", "tier"), t_set_decision, idempotent=True),
        Tool("export_xmp", "XMP-Sidecars neben den Raws schreiben (Bewertung und Farbe nach Entscheidung, "
             "bestehende Entwicklungseinstellungen bleiben). Ohne write=true ist es ein Probelauf, der "
             "nichts schreibt.",
             {"shoot": SHOOT, "write": _b("Wirklich schreiben; sonst Probelauf."),
              "names": _b("Zusätzlich die Dateinamen für das Suchfeld in Lightroom liefern.")},
             ("shoot",), t_export_xmp, destructive=True, idempotent=True),
        Tool("models_status", "Welche lokalen Modelle installiert sind und ob sie für jede Arbeitsweise reichen. "
             "Lädt und installiert nichts.", {}, (), t_models_status, read_only=True),
    ]


TOOLS: dict[str, Tool] = {t.name: t for t in _tools()}


# ------------------------------------------------------------------ Pruefung der Argumente

def validate(schema_props: dict[str, dict], required: tuple[str, ...], args: dict) -> None:
    """Gerade genug von JSON Schema fuer die Schemas oben. Fehler sind Texte fuer den Agenten."""
    unknown = sorted(set(args) - set(schema_props))
    if unknown:
        raise ToolError(f"Unbekannte Argumente: {', '.join(unknown)}. "
                        f"Erlaubt: {', '.join(schema_props) or 'keine'}")
    for key in required:
        if key not in args:
            raise ToolError(f"Pflichtargument fehlt: {key}")
    for key, value in args.items():
        spec = schema_props[key]
        kind = spec["type"]
        ok = {"string": isinstance(value, str),
              "integer": isinstance(value, int) and not isinstance(value, bool),
              "boolean": isinstance(value, bool),
              "array": isinstance(value, list) and all(isinstance(v, str) for v in value)}[kind]
        if not ok:
            raise ToolError(f"{key}: erwartet {kind}")
        if "enum" in spec and value not in spec["enum"]:
            raise ToolError(f"{key}: muss eines von {', '.join(spec['enum'])} sein")
        if kind == "integer":
            if "minimum" in spec and value < spec["minimum"]:
                raise ToolError(f"{key}: mindestens {spec['minimum']}")
            if "maximum" in spec and value > spec["maximum"]:
                raise ToolError(f"{key}: höchstens {spec['maximum']}")
        if kind == "string" and len(value) < spec.get("minLength", 0):
            raise ToolError(f"{key}: darf nicht leer sein")


# ------------------------------------------------------------------ Server

def _error_text(exc: BaseException) -> str:
    """Was der Agent lesen darf. Der Traceback geht ins Log, nicht zum Client."""
    if isinstance(exc, server.HTTPException):
        return _detail(exc)
    if isinstance(exc, (ToolError, FileNotFoundError, ValueError, lock.Busy)):
        return str(exc)
    traceback.print_exception(exc, file=sys.stderr)
    if isinstance(exc, ImportError):
        return f"Die lokalen Modelle sind nicht installiert. {measure.INSTALL_HINT}."
    return f"{type(exc).__name__}: {exc}"


def _clean(value: Any) -> Any:
    """NaN und Unendlich gibt es in JSON nicht (RFC 8259): ``null`` statt ``NaN``, das ein
    Client nicht lesen kann. Auch numpy-Zahlen werden dabei zu Python-Zahlen."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    if not isinstance(value, (str, bytes, int, bool, type(None))):
        item = getattr(value, "item", None)
        if callable(item):
            try:
                return _clean(item())
            except (ValueError, TypeError):
                pass
    return value


def _dumps(value: Any) -> str:
    return json.dumps(_clean(value), ensure_ascii=False, separators=(",", ":"), default=str,
                      allow_nan=False)


def _valid_id(value: Any) -> bool:
    """Eine Anfrage-ID ist Text oder eine Zahl (MCP: nie null; ``True`` ist in Python eine Zahl)."""
    if isinstance(value, bool):
        return False
    return isinstance(value, str) or isinstance(value, int) or (
        isinstance(value, float) and math.isfinite(value))


class Terminated(BaseException):
    """SIGTERM oder SIGINT: der Server beendet sich (``serve`` faengt es ab)."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


class _Batch:
    """Die Antworten einer JSON-RPC-Sammelanfrage: eine Antwort als Array, sobald alle Elemente
    beantwortet sind (Werkzeuge antworten spaeter, aus ihrem Thread). Nur Benachrichtigungen:
    keine Ausgabe."""

    def __init__(self, server: "McpServer", count: int) -> None:
        self._server = server
        self._pending = count
        self._results: list[dict] = []
        self._guard = threading.Lock()

    def add(self, message: dict) -> None:
        with self._guard:
            self._results.append(message)

    def done(self) -> None:
        with self._guard:
            self._pending -= 1
            flush = self._pending == 0 and self._results
            results = list(self._results) if flush else None
        if results:
            self._server.send(results)


class McpServer:
    def __init__(self, out: BinaryIO, offline: bool = False) -> None:
        self.out = out
        self.offline = offline
        self._write_lock = threading.Lock()
        self._calls: dict[Any, Call] = {}
        self._threads: set[threading.Thread] = set()
        # Reentrant: ein Signal-Handler laeuft im Hauptthread, auch mitten in einem ``with``.
        self._guard = threading.RLock()
        self.closed = False
        self._terminating = False

    # -- Ausgabe: alles ueber ein Schloss, eine Zeile je Nachricht
    def send(self, message: dict | list) -> None:
        try:
            text = _dumps(message)
        except (TypeError, ValueError) as exc:             # nicht darstellbar: der Agent bekommt einen Fehler
            log(f"Antwort nicht darstellbar: {exc}")
            if not (isinstance(message, dict) and "id" in message):
                return
            text = _dumps({"jsonrpc": "2.0", "id": message["id"], "error": {
                "code": INTERNAL, "message": "Antwort nicht darstellbar"}})
        data = (text + "\n").encode("utf-8")
        with self._write_lock:
            try:
                self.out.write(data)
                self.out.flush()
            except (BrokenPipeError, OSError, ValueError):
                self.closed = True                         # der Client ist weg

    def _emit(self, message: dict, sink: "_Batch | None") -> None:
        if sink is None:
            self.send(message)
        else:
            sink.add(message)

    def _reply(self, request_id: Any, result: dict, sink: "_Batch | None" = None) -> None:
        self._emit({"jsonrpc": "2.0", "id": request_id, "result": result}, sink)

    def _fail(self, request_id: Any, code: int, message: str, sink: "_Batch | None" = None) -> None:
        self._emit({"jsonrpc": "2.0", "id": request_id,
                    "error": {"code": code, "message": message}}, sink)

    # -- Eingabe
    def handle_line(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        try:
            message = json.loads(line)
        except ValueError:
            self._fail(None, PARSE_ERROR, "Keine gültige JSON-Nachricht")
            return
        if isinstance(message, list):                        # Sammelanfrage: Array rein, Array raus
            if not message:
                self._fail(None, INVALID_REQUEST, "Eine Sammelanfrage darf nicht leer sein")
                return
            batch = _Batch(self, len(message))
            for item in message:
                self._handle(item, batch)
            return
        self._handle(message, None)

    def _handle(self, message: Any, sink: "_Batch | None") -> None:
        deferred = False
        try:
            deferred = self._dispatch(message, sink)
        finally:
            if sink is not None and not deferred:
                sink.done()

    def _dispatch(self, message: Any, sink: "_Batch | None") -> bool:
        """Gibt ``True`` zurueck, wenn ein Werkzeug gestartet wurde: es beantwortet (und meldet
        eine Sammelanfrage als erledigt) selbst."""
        if not isinstance(message, dict):
            self._fail(None, INVALID_REQUEST, "Eine Nachricht ist ein JSON-Objekt", sink)
            return False
        method = message.get("method")
        if method is None and ("result" in message or "error" in message):
            return False                                     # Antwort des Clients: wir fragen nie
        if "id" not in message:                              # Benachrichtigung: nie eine Antwort
            if isinstance(method, str):
                self._notification(method, message.get("params"))
            return False
        request_id = message["id"]
        if not _valid_id(request_id):
            self._fail(None, INVALID_REQUEST, "id muss Text oder Zahl sein", sink)
            return False
        if not isinstance(method, str):
            self._fail(request_id, INVALID_REQUEST, "method fehlt", sink)
            return False
        params = message.get("params")
        try:
            if params is not None and not isinstance(params, dict):
                raise Rpc(INVALID_PARAMS, "params muss ein Objekt sein")
            return self._request(method, request_id, params or {}, sink)
        except Rpc as exc:
            self._fail(request_id, exc.code, str(exc), sink)
        except Exception as exc:                             # noqa: BLE001
            traceback.print_exception(exc, file=sys.stderr)
            self._fail(request_id, INTERNAL, f"Interner Fehler: {type(exc).__name__}", sink)
        return False

    def _notification(self, method: str, params: Any) -> None:
        if method == "notifications/cancelled" and isinstance(params, dict):
            with self._guard:
                call = self._calls.get(params.get("requestId"))
            if call:
                call.cancel.set()

    def _request(self, method: str, request_id: Any, params: dict, sink: "_Batch | None") -> bool:
        if method == "initialize":
            wanted = params.get("protocolVersion")
            if not isinstance(wanted, str):
                raise Rpc(INVALID_PARAMS, "protocolVersion fehlt")
            version = wanted if wanted in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            self._reply(request_id, {
                "protocolVersion": version, "capabilities": {"tools": {}},
                "serverInfo": {"name": "fotocull", "version": __version__},
                "instructions": INSTRUCTIONS}, sink)
        elif method == "ping":
            self._reply(request_id, {}, sink)
        elif method == "tools/list":
            self._reply(request_id, {"tools": [t.describe() for t in TOOLS.values()]}, sink)
        elif method == "tools/call":
            self._start_call(request_id, params, sink)
            return True
        else:
            raise Rpc(METHOD_NOT_FOUND, f"Unbekannte Methode: {method}")
        return False

    def _start_call(self, request_id: Any, params: dict, sink: "_Batch | None") -> None:
        name, args = params.get("name"), params.get("arguments", {})
        tool = TOOLS.get(name) if isinstance(name, str) else None
        if tool is None:
            raise Rpc(INVALID_PARAMS, f"Unbekanntes Werkzeug: {name}")
        if not isinstance(args, dict):
            raise Rpc(INVALID_PARAMS, "arguments muss ein Objekt sein")
        meta = params.get("_meta")
        token = meta.get("progressToken") if isinstance(meta, dict) else None
        call = Call(request_id, self.offline, self.send, token)
        thread = threading.Thread(target=self._run_call, args=(tool, call, args, sink), daemon=True,
                                  name=f"mcp-{tool.name}")
        with self._guard:
            if request_id in self._calls:                    # die erste Anfrage bleibt unberuehrt
                raise Rpc(INVALID_REQUEST, f"Die Anfrage-ID {request_id!r} läuft schon")
            self._calls[request_id] = call
            self._threads.add(thread)
        thread.start()

    def _run_call(self, tool: Tool, call: Call, args: dict, sink: "_Batch | None" = None) -> None:
        try:
            try:
                validate(tool.properties, tool.required, args)
                value = tool.handler(call, args)
                result = self._result(value)
            except (Cancelled, KeyboardInterrupt):
                call.cancel.set()                            # abgebrochen: keine Antwort
                return
            except Exception as exc:                         # noqa: BLE001
                result = {"content": [{"type": "text", "text": _error_text(exc)}], "isError": True}
            if call.cancel.is_set():
                return
            self._reply(call.id, result, sink)
        finally:
            with self._guard:
                if self._calls.get(call.id) is call:
                    del self._calls[call.id]
                self._threads.discard(threading.current_thread())
            if sink is not None:
                sink.done()

    @staticmethod
    def _result(value: Any) -> dict:
        if isinstance(value, list):                          # fertige Inhalte (Bild)
            return {"content": value, "isError": False}
        text = _dumps(value)
        return {"content": [{"type": "text", "text": text}],
                "structuredContent": json.loads(text), "isError": False}

    # -- Lauf
    def serve(self, source: BinaryIO) -> int:
        """Liest, bis die Eingabe zu ist oder ein Signal kommt. Gibt den Exitcode zurueck
        (0, bei SIGTERM/SIGINT 128 + Signal)."""
        code = 0
        try:
            for raw in source:
                if self.closed:
                    break
                try:
                    self.handle_line(raw.decode("utf-8", errors="replace"))
                except Exception as exc:                     # noqa: BLE001 - die Schleife lebt weiter
                    traceback.print_exception(exc, file=sys.stderr)
        except Terminated as stop:
            code = 128 + stop.signum
        self.shutdown(grace=2.0 if self._terminating else 5.0)
        return code

    def terminate(self, signum: int) -> None:
        """SIGTERM/SIGINT: alles abbrechen, die Kindprozesse beenden (DNG Converter, Worker der
        Laufzeit laufen in eigenen Sitzungen und bekaemen das Signal sonst nie) und die Lese-
        schleife verlassen. Laeuft im Hauptthread, darum nur Schloesser, die er selbst halten darf."""
        if self._terminating:                                # ein zweites Signal aendert nichts
            return
        self._terminating = True
        log(f"Signal {signum}: breche ab und beende die Kindprozesse")
        with self._guard:
            for call in self._calls.values():
                call.cancel.set()
        runtime.kill_all()
        raise Terminated(signum)

    def shutdown(self, grace: float = 5.0) -> None:
        """Eingabe zu: was gerade laeuft, darf kurz zu Ende kommen, danach wird abgebrochen."""
        _text_idle.cancel()
        deadline = time.monotonic() + grace
        try:
            for round_ in range(2):
                with self._guard:
                    threads = list(self._threads)
                for thread in threads:
                    thread.join(max(0.0, deadline - time.monotonic()))
                with self._guard:
                    if not self._threads:
                        return
                    if round_ == 0:
                        for call in self._calls.values():
                            call.cancel.set()
                deadline = time.monotonic() + grace
        finally:
            with self._guard:
                left = bool(self._threads)
            if left:                                          # ein Werkzeug haengt: seine Kinder beenden
                runtime.kill_all(1.0)


def _install_signals(server: McpServer) -> None:
    """SIGTERM und SIGINT (unter Windows auch SIGBREAK, das dort ``terminate`` des Clients
    ersetzt): geordnet beenden statt mitten im Werkzeug zu sterben und Kinder zurueckzulassen."""
    def handler(signum, _frame) -> None:
        server.terminate(signum)

    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        try:
            signal.signal(signum, handler)
        except (ValueError, OSError):                        # nicht im Hauptthread
            pass


def main(offline: bool = False, stdin: BinaryIO | None = None) -> int:
    """Protokoll auf dem echten stdout, alles andere auf stderr."""
    plattform.utf8_console()
    # Windows: fd 0 und 1 stehen im Textmodus der C-Laufzeit (\n wird \r\n, Strg-Z ist Ende der
    # Eingabe). Binaer, bevor wir sie verdoppeln, und die Verdoppelung noch einmal.
    plattform.binary_fd(0)
    plattform.binary_fd(1)
    protocol_fd = os.dup(1)
    plattform.binary_fd(protocol_fd)
    out = os.fdopen(protocol_fd, "wb")
    try:
        os.dup2(2, 1)                                         # fd 1: ab jetzt das Log
    except OSError:                                           # kein stderr (Client ohne Log-Kanal)
        devnull_out = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull_out, 1)
        os.close(devnull_out)
    sys.stdout = sys.stderr
    if stdin is None:
        stdin_fd = os.dup(0)
        plattform.binary_fd(stdin_fd)
        stdin = os.fdopen(stdin_fd, "rb")                     # nicht ueber sys.stdin: im Bundle kann es fehlen
        devnull = os.open(os.devnull, os.O_RDONLY)
        os.dup2(devnull, 0)                                   # Kindprozesse lesen nie unsere Eingabe
        os.close(devnull)
    log(f"bereit (Protokoll {PROTOCOL_VERSIONS[0]}, fotocull {__version__})")
    server_ = McpServer(out, offline=offline)
    _install_signals(server_)
    return server_.serve(stdin)


if __name__ == "__main__":
    raise SystemExit(main("--offline" in sys.argv[1:]))
