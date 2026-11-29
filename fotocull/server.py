"""Stufe 5 - lokaler Server fuer die Oberflaeche.

Gebunden an 127.0.0.1, keine Authentifizierung, weil er nicht erreichbar ist.
Das gilt, solange die Bindung bleibt.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import platform
import queue
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import numpy as np
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import (__version__, cluster, config, dng, db, export, index, installer, installlog, lock,
               measure, netz, runtime, score, select, shortlist, technical, wertung)
from .measure import weights
from . import plattform
from .pathutil import canonical, path_key, replace_file, same_path

STATIC = Path(__file__).parent / "static"
RECENT = db.STATE / "recent.json"
ALT_RECENT = Path.home() / "Library" / "Application Support" / "fotocull" / "recent.json"


def migrate_recent() -> None:
    """Die Liste der offenen Shootings wandert mit unter ``~/.fotocull``.
    Nur beim Start, damit Tests ihr eigenes RECENT setzen koennen."""
    if not RECENT.exists() and ALT_RECENT.is_file():
        RECENT.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(ALT_RECENT), RECENT)


# Die Stufen heissen in der Oberflaeche anders als im Code. Der Server braucht
# die Namen nur fuer Fehlermeldungen, die der Nutzer liest.
STUFEN = {"scan": "Einlesen", "prepare": "Arbeitsbilder", "measure": "Messen", "rescore": "Neu bewerten",
          "cluster": "Serien", "shortlist": "Vorauswahl", "score": "Bewerten",
          "select": "Auswählen", "export": "Exportieren", "quick": "Schnellauswahl"}


# ------------------------------------------------------------------ Zustand

class Shoot:
    """Ein offenes Shooting. Alles, was frueher global war, haengt hier dran -
    mehrere davon leben gleichzeitig, eines je Tab im Fenster."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.cfg: dict = config.load(path)
        self.on_disk: int | None = None      # ARWs im Ordner, unabhaengig vom Index

    @property
    def key(self) -> str:
        return str(self.path)

    def con(self, create: bool = True) -> sqlite3.Connection:
        return db.connect(self.path, create=create)


class State:
    def __init__(self) -> None:
        # Reihenfolge = Reihenfolge der Tabs. dict haelt sie seit 3.7.
        self.shoots: dict[str, Shoot] = {}
        self.jobs: dict[int, "Job"] = {}
        self.next_job = 1
        self.install: Install | None = None      # die laufende oder letzte Installation
        self.lock = threading.Lock()

    def find(self, path: "str | Path") -> Shoot | None:
        """Das offene Shooting zu diesem Pfad (unter Windows ohne Beachtung der Schreibweise)."""
        want = path_key(path)
        return next((s for s in self.shoots.values() if path_key(s.path) == want), None)

    def open(self, path: Path) -> Shoot:
        found = self.find(path)
        if found is None:
            found = self.shoots[str(path)] = Shoot(path)
        return found

    def job_of(self, shoot: Shoot) -> "Job | None":
        return next((j for j in self.jobs.values()
                     if j.shoot == shoot.key and j.state == "läuft"), None)


state = State()


def current(shoot: str | None = Query(None)) -> Shoot:
    """Jede Anfrage nennt ihr Shooting. Ohne Angabe geht es nur, solange genau
    eines offen ist - das ist der Weg fuer CLI-Start und Tests."""
    if shoot:
        found = state.find(shoot)
        if found is None:
            raise HTTPException(400, "Dieses Shooting ist nicht offen")
        return found
    if len(state.shoots) == 1:
        return next(iter(state.shoots.values()))
    raise HTTPException(400, "Kein Shooting geöffnet")


# Die offenen Tabs ueberleben den Neustart. Nur die Pfade, nichts weiter.
OPEN = db.STATE / "open.json"


def read_open() -> list[str]:
    try:
        return json.loads(OPEN.read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        return []


def restore(shoot: Path | None) -> None:
    """Das Shooting vom Aufruf steht vorn, danach die Tabs von zuletzt.
    Ordner auf einem nicht gemounteten Volume werden uebersprungen."""
    if shoot:
        state.open(canonical(shoot)).con().close()
    for path in read_open():
        if Path(path).is_dir():
            state.open(Path(path))


def write_open() -> None:
    OPEN.parent.mkdir(parents=True, exist_ok=True)
    OPEN.write_text(json.dumps(list(state.shoots), ensure_ascii=False, indent=1), "utf-8")


@dataclass
class Job:
    id: int
    stage: str
    shoot: str = ""
    state: str = "läuft"
    done: int = 0
    total: int = 0
    current: str = ""
    notes: list[str] = field(default_factory=list)
    result: dict | None = None
    error: str | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    listeners: list[queue.Queue] = field(default_factory=list)
    on_done: Callable[[], None] | None = None

    def emit(self) -> None:
        payload = {
            "id": self.id, "stage": self.stage, "shoot": self.shoot, "state": self.state,
            "done": self.done, "total": self.total, "current": self.current,
            "notes": self.notes[-20:], "result": self.result, "error": self.error,
        }
        for listener in list(self.listeners):
            listener.put(payload)

    def progress(self, done: int, total: int, current: str) -> None:
        if self.cancel.is_set():
            raise KeyboardInterrupt("abgebrochen")
        self.done, self.total, self.current = done, total, current
        if done % 5 == 0 or done == total:
            self.emit()


# ------------------------------------------------------------------ Recent

def _parse_recent() -> list[dict] | None:
    """Die Merkliste; ``[]`` ohne Datei, ``None``, wenn es sie gibt, aber nicht lesbar ist."""
    for versuch in range(2):                 # ein Schreiber aelterer Fassung schnitt erst ab
        if not RECENT.exists():
            return []
        try:
            data = json.loads(RECENT.read_text("utf-8"))
            if isinstance(data, list):
                return data
        except (OSError, ValueError):
            pass
        if versuch == 0:
            time.sleep(0.05)
    return None


def read_recent() -> list[dict]:
    return _parse_recent() or []


def _write_json_atomic(path: Path, data: Any) -> None:
    """Temp-Datei im selben Ordner und ``os.replace``: nie eine abgeschnittene Datei."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
        replace_file(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def update_recent(change: Callable[[list[dict]], list[dict]]) -> list[dict]:
    """Lesen, aendern, schreiben der Merkliste, unter einer Dateisperre gegen andere
    Prozesse (Oberflaeche, MCP-Server) und atomar. Ist die Datei nicht lesbar, wird sie
    nicht mit einem Eintrag ueberschrieben: sie wird als ``.kaputt`` beiseitegelegt."""
    flock = lock.FileLock(RECENT.with_suffix(".lock"), "Die Merkliste wird gerade geschrieben.")
    deadline = time.monotonic() + 2.0
    held = False
    while not held:
        try:
            flock.acquire()
            held = True
        except lock.Busy:
            if time.monotonic() > deadline:      # besser ohne Sperre als gar nicht
                break
    try:
        alle = _parse_recent()
        if alle is None:
            with contextlib.suppress(OSError):
                replace_file(RECENT, RECENT.with_name(RECENT.name + ".kaputt"))
            alle = []
        entries = change(alle)
        _write_json_atomic(RECENT, entries)
        return entries
    finally:
        flock.release()


def touch_recent(shoot: Path, name: str, count: int) -> None:
    def change(alle: list[dict]) -> list[dict]:
        # Was am Eintrag haengt, bleibt haengen: der gemerkte Weg (mode) geht sonst
        # beim naechsten Oeffnen verloren.
        vorher = next((e for e in alle if e.get("path") and same_path(e["path"], shoot)), {})
        entries = [e for e in alle if not (e.get("path") and same_path(e["path"], shoot))]
        entries.insert(0, {
            **{k: v for k, v in vorher.items() if k in ("mode", "archived")},
            "path": str(shoot), "name": name, "images": count,
            "opened_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        })
        return entries[:20]

    update_recent(change)


# Sechs Punkte in der Liste: Scan, Serien, Vorauswahl, Bewertung, Auswahl,
# Export. Die Durchsicht ist keine Stufe, sondern das, was zwischen Auswahl und
# Export zu tun ist - sie steht als naechster Schritt im Knopf, nicht als Punkt.
def _next_step(c: dict) -> tuple[int, str, str]:
    """(erledigte Stufen, Beschriftung, Ansicht) fuer eine Zeile der Liste."""
    if not c["images"] or not c["clusters"]:
        return 0 if not c["images"] else 1, "Einlesen", "overview"
    if not c["picked"]:
        return 2, "Vorauswahl", "overview"
    if not c["scored"]:
        return 3, "Bewerten", "overview"
    if not c["selected"]:
        return 4, "Auswählen", "overview"
    if c["seen"] < c["clusters"]:
        return 5, "Durchsehen", "grid"
    if not c["exported"]:
        return 5, "Exportieren", "export"
    return 6, "Öffnen", "overview"


def _span(first: str | None, last: str | None) -> str | None:
    """``11:04 - 22:47 · 11 h 43``. Gerechnet wird mit den Zeitstempeln, nicht
    mit den Uhrzeiten, sonst endet jede Feier nach Mitternacht im Minus."""
    if not first or not last:
        return None
    try:
        a, b = datetime.fromisoformat(first), datetime.fromisoformat(last)
    except ValueError:
        return None
    minutes = max(0, int((b - a).total_seconds() // 60))
    dauer = f"{minutes // 60} h {minutes % 60:02d}" if minutes >= 60 else f"{minutes} min"
    return f"{a:%H:%M} – {b:%H:%M} · {dauer}"


def stats(shoot: Path) -> dict | None:
    """Stand eines Shootings fuer die Liste, ohne es zu oeffnen. Gibt None
    zurueck, wenn es keinen Index gibt oder er gerade nicht lesbar ist - die
    Liste soll an einem abgehaengten Volume nicht haengenbleiben."""
    if not db.db_path(shoot).exists():
        return None
    try:
        con = db.connect(shoot, create=False)
    except (sqlite3.Error, OSError):
        return None
    try:
        one = lambda sql: con.execute(sql).fetchone()[0]      # noqa: E731
        # Diese Verbindung migriert nicht (``create=False``), sonst wuerde die
        # Liste jede Datenbank anfassen, die sie nur anzeigen soll. Eine
        # Datenbank von vor Stufe 2.5 hat die Spalte also noch nicht - und dann
        # hat sie eben keine Vorauswahl, statt aus der Liste zu fallen.
        hat_rang = "pick_rank" in {
            r["name"] for r in con.execute("PRAGMA table_info(cluster_member)")}
        counts = {
            "images": one("SELECT COUNT(*) FROM image"),
            "clusters": one("SELECT COUNT(*) FROM cluster"),
            "picked": one("SELECT COUNT(*) FROM cluster_member WHERE pick_rank IS NOT NULL")
                      if hat_rang else 0,
            "scored": one("SELECT COUNT(*) FROM score"),
            "selected": one("SELECT COUNT(*) FROM decision WHERE tier IN ('highlight','full')"),
            "seen": one("SELECT COUNT(*) FROM image WHERE seen_at IS NOT NULL"),
            "exported": one("SELECT COUNT(*) FROM run WHERE stage = 'export'"),
        }
        first, last = con.execute(
            "SELECT MIN(captured_at), MAX(captured_at) FROM image").fetchone()
    except sqlite3.Error:
        return None
    finally:
        con.close()
    done, cta, view = _next_step(counts)
    return {
        "counts": counts, "done": done, "cta": cta, "view": view,
        "date": (first or "")[:10] or None, "span": _span(first, last),
    }


def verschachtelt(shoot: Path) -> list[dict]:
    """Andere Shootings, deren Ordner unter diesem liegt - oder darueber.

    Wer den Ueberordner ueber schon eingelesenen Shootings oeffnet, faengt sonst
    stillschweigend von vorn an: eigener Zustand, alle ARWs noch einmal gelesen,
    Bewertungen und Auswahl der Unterordner bleiben liegen. Also sagen wir es.
    """
    out = []
    for other in db.known():
        if other == shoot:
            continue
        if shoot in other.parents:
            bezug = "unter"
        elif other in shoot.parents:
            bezug = "ueber"
        else:
            continue
        stand = stats(other)
        if not stand or not stand["counts"]["images"]:
            continue
        out.append({"path": str(other), "name": other.name, "relation": bezug,
                    "counts": stand["counts"]})
    return sorted(out, key=lambda e: e["path"])


def disk_phases(shoot: Path, cfg: dict) -> list[dict]:
    """Was in welchem Unterordner liegt, direkt von der Platte gezaehlt.

    Der Schnellweg zeigt die Verteilung, bevor irgendetwas eingelesen ist -
    aus der Datenbank kaeme sie erst danach.
    """
    zahl: dict[str, int] = {}
    for raw in index.find_raws(shoot, cfg):
        phase = index.phase_of(raw.relative_to(shoot), cfg) or "Hauptordner"
        zahl[phase] = zahl.get(phase, 0) + 1
    return [{"phase": p, "count": n} for p, n in sorted(zahl.items())]


def read_mode(shoot: Path) -> str | None:
    return next((e.get("mode") for e in read_recent()
                 if e.get("path") == str(shoot)), None)


def inspect(path: Path) -> dict:
    """Schnelle Pruefung beim Oeffnen: habe ich den richtigen Ordner erwischt?"""
    if not path.is_dir():
        return {"ok": False, "reason": "Ordner existiert nicht"}
    cfg = config.load(path)
    try:
        raws = index.find_raws(path, cfg)
    except PermissionError as exc:
        return {"ok": False, "reason": f"nicht lesbar: {exc}"}
    if not raws:
        return {"ok": False, "reason": "Kein Raw (ARW, CR2, CR3, DNG) in diesem Ordner oder darunter."}
    phases = sorted({index.phase_of(p.relative_to(path), cfg) or "Hauptordner" for p in raws})
    return {
        "ok": True, "images": len(raws), "phases": phases,
        "indexed": db.db_path(path).exists(), "name": path.name, "path": str(path),
    }


# ------------------------------------------------------------------ App

app = FastAPI(title="fotocull")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


class OpenBody(BaseModel):
    path: str


class AdoptBody(BaseModel):
    id: str


class RecentBody(BaseModel):
    path: str
    archived: bool | None = None      # None = Eintrag aus der Liste werfen


class DecisionBody(BaseModel):
    tier: str
    rank: int | None = None


class OrderBody(BaseModel):
    ids: list[int]


class JobBody(BaseModel):
    stage: str
    params: dict[str, Any] = {}


class ExportBody(BaseModel):
    xmp: bool = True
    list: bool = False
    dry_run: bool = True


# Im Browser-Betrieb ohne Fenster (``app._browser``) gesetzt: beendet den Prozess. Sonst ``None``:
# mit Fenster schliesst man das Fenster, unter ``fotocull ui`` laeuft der Server im Terminal.
quit_hook: Callable[[], None] | None = None


@app.get("/api/app")
def api_app() -> dict:
    return {"can_quit": quit_hook is not None}


@app.post("/api/quit")
def api_quit(request: Request) -> dict:
    """Den Prozess beenden, wenn er ohne Fenster und ohne Terminal im Browser laeuft. Wie jede
    Route hier unauthentifiziert; darum zwei Bedingungen gegen fremde Seiten im Browser:
    der Host ist Loopback (DNS-Rebinding) und ein eigener Header, den eine fremde Seite ohne
    CORS-Vorabfrage nicht senden kann."""
    hook = quit_hook
    if hook is None:
        raise HTTPException(404, "Diese Instanz laeuft mit Fenster oder im Terminal.")
    if request.url.hostname not in ("127.0.0.1", "localhost") or request.headers.get("x-fotocull") != "quit":
        raise HTTPException(403, "Nicht erlaubt.")
    hook()
    return {"ok": True}


@app.get("/api/recent")
def api_recent() -> list[dict]:
    out = []
    for entry in read_recent():
        path = Path(entry["path"])
        available = path.is_dir()
        out.append({"archived": False, **entry, "available": available,
                    "stats": stats(path) if available else None})
    return out


@app.patch("/api/recent")
def api_recent_patch(body: RecentBody) -> list[dict]:
    """Nur die Merkliste. Der Ordner auf der Platte bleibt unberuehrt."""
    def change(entries: list[dict]) -> list[dict]:
        if body.archived is None:
            return [e for e in entries if e.get("path") != body.path]
        for entry in entries:
            if entry.get("path") == body.path:
                entry["archived"] = body.archived
        return entries

    update_recent(change)
    return api_recent()


class ModeBody(BaseModel):
    path: str
    mode: str | None = None           # None = nicht mehr merken


@app.post("/api/shoot/mode")
def api_mode(body: ModeBody) -> dict:
    """Welchen Weg dieser Ordner beim Oeffnen nimmt. Steht in der Merkliste,
    nicht im Shooting-Ordner - es ist eine Gewohnheit, keine Einstellung."""
    if body.mode not in (None, "quick", "full"):
        raise HTTPException(400, "Unbekannter Weg")
    def change(entries: list[dict]) -> list[dict]:
        for entry in entries:
            if entry.get("path") == body.path:
                if body.mode is None:
                    entry.pop("mode", None)
                else:
                    entry["mode"] = body.mode
        return entries

    update_recent(change)
    return {"mode": body.mode}


@app.post("/api/reveal")
def api_reveal(body: OpenBody) -> dict:
    """Ordner im Finder (Windows: Explorer) zeigen. Nur ein Ordner, der auch existiert."""
    path = Path(body.path).expanduser()
    if not path.is_dir():
        raise HTTPException(400, "Ordner existiert nicht")
    plattform.reveal(path)
    return {"ok": True}


@app.get("/api/inspect")
def api_inspect(path: str) -> dict:
    return inspect(Path(path).expanduser())


@app.post("/api/shoot/open")
def api_open(body: OpenBody) -> dict:
    path = canonical(body.path)
    found = inspect(path)
    if not found["ok"]:
        raise HTTPException(400, found["reason"])
    shoot = state.open(path)
    shoot.on_disk = found["images"]
    shoot.con().close()
    touch_recent(path, path.name, found["images"])
    write_open()
    return api_shoot(shoot)


@app.post("/api/shoot/close")
def api_close(body: OpenBody) -> list[dict]:
    """Nur aus dem Fenster nehmen. Die Datenbank im Ordner bleibt, wie sie ist."""
    shoot = state.find(body.path)
    if shoot is None:
        return api_shoots()
    running = state.job_of(shoot)
    if running:
        raise HTTPException(400, f"{STUFEN.get(running.stage, running.stage)} läuft noch")
    del state.shoots[shoot.key]
    write_open()
    return api_shoots()


@app.get("/api/shoots")
def api_shoots() -> list[dict]:
    """Die Tableiste: welche Shootings offen sind und wo etwas laeuft."""
    out = []
    for shoot in state.shoots.values():
        job = state.job_of(shoot)
        out.append({
            "path": shoot.key, "name": shoot.path.name,
            "available": shoot.path.is_dir(),
            "job": {"id": job.id, "stage": job.stage, "done": job.done,
                    "total": job.total} if job else None,
        })
    return out


@contextlib.contextmanager
def shoot_lock(shoot: Shoot):
    """Die Sperre des Shootings ueber alle Prozesse; ``Busy`` wird zu 409. Fuer alles, was den
    Zustand oder die Konfiguration eines Shootings aendert, ohne ein Auftrag zu sein."""
    flock = lock.shoot_lock(shoot.path)
    try:
        flock.acquire()
    except lock.Busy as exc:
        raise HTTPException(409, str(exc)) from exc
    try:
        yield
    finally:
        flock.release()


@app.post("/api/shoot/adopt")
def api_adopt(body: AdoptBody, shoot: Shoot = Depends(current)) -> dict:
    """Einen verwaisten Zustand an das offene Shooting haengen."""
    with shoot_lock(shoot):
        try:
            voriger = db.adopt(shoot.path, body.id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    if voriger:      # der alte Pfad steht sonst als "nicht erreichbar" in der Liste
        update_recent(lambda alle: [e for e in alle if e.get("path") != voriger])
    return api_shoot(shoot)


@app.post("/api/shoot/merge")
def api_merge(body: OpenBody, shoot: Shoot = Depends(current)) -> dict:
    """Ein Unter-Shooting in dieses hier uebernehmen, statt alles neu einzulesen."""
    quelle = canonical(body.path)
    laeuft = state.job_of(shoot)
    if laeuft:
        raise HTTPException(409, f"Erst {STUFEN.get(laeuft.stage, laeuft.stage)} abwarten")
    with shoot_lock(shoot):
        try:
            ergebnis = db.merge(
                shoot.path, quelle,
                phase_of=lambda rel: index.phase_of(Path(rel), shoot.cfg))
        except (ValueError, sqlite3.Error) as exc:
            raise HTTPException(400, str(exc))
    shoot.on_disk = None
    antwort = api_shoot(shoot)
    antwort["merged"] = ergebnis
    return antwort


class ConfigBody(BaseModel):
    table: str
    values: dict[str, Any]
    scope: str = "global"             # global | shoot


@app.get("/api/config")
def api_config(shoot: str | None = Query(None)) -> dict:
    """Die geltenden Werte, und daneben, welche davon der Ordner selbst setzt.

    Ohne ``shoot`` sind es die globalen: die Seite ist auch ohne offenes
    Shooting erreichbar, dann gibt es eben keine oertlichen Ausnahmen.
    """
    offen = state.find(shoot) if shoot else None
    cfg = offen.cfg if offen else config.load()
    lokal = (offen.path / "fotocull.toml") if offen else None
    gemessen = False
    if offen and db.db_path(offen.path).exists():
        con = offen.con(create=False)
        try:
            gemessen = wertung.model_measured(con)
        except sqlite3.Error:
            pass
        finally:
            con.close()
    return {
        "tables": {t: dict(_tabelle(cfg, t)) for t in TABELLEN},
        "defaults": {t: dict(_tabelle(config.DEFAULTS, t)) for t in TABELLEN},
        "limits": {t: {k: [g[1], g[2]] for k, g in GRENZEN.get(t, {}).items()}
                   for t in TABELLEN},
        # Was in <shoot>/fotocull.toml steht, gilt nur dort - das muss man sehen,
        # sonst wundert man sich, warum der globale Wert nicht wirkt.
        "local": {t: sorted(config.read_table(lokal, PFAD.get(t, t))) if lokal else []
                  for t in TABELLEN},
        # Welche Formel Stufe 4 fuer dieses Shooting nimmt, und welches Backend
        # welche Stufe kann (sonst bietet die Oberflaeche `lokal` fuer die Auswahl an).
        "formula": ("gemessen" if offen and offen.cfg["shoot"]["genre"] == "hochzeit"
                    and gemessen else "klassisch"),
        "paths": {"global": str(config.USER_CONFIG), "shoot": str(lokal) if lokal else None},
        "scoring_ready": gemessen,
        "shoot": offen.key if offen else None,
    }


@app.put("/api/config")
def api_config_put(body: ConfigBody, shoot: str | None = Query(None)) -> dict:
    if body.table not in TABELLEN:
        raise HTTPException(400, f"Unbekannter Abschnitt: {body.table}")
    unbekannt = set(body.values) - set(_tabelle(config.DEFAULTS, body.table))
    if unbekannt:
        raise HTTPException(400, f"Unbekannte Schluessel: {', '.join(sorted(unbekannt))}")
    werte = {k: _wert(body.table, k, v) for k, v in body.values.items()}
    offen = state.find(shoot) if shoot else None
    if body.scope == "shoot" and offen is None:
        raise HTTPException(400, "Für ein Shooting speichern geht nur mit offenem Shooting")
    warnungen = schreibe_config(offen, body.table, werte, body.scope)
    antwort = api_config(shoot)
    antwort["warnings"] = warnungen
    return antwort


@app.get("/api/shoot")
def api_shoot(shoot: Shoot = Depends(current)) -> dict:
    if shoot.on_disk is None:
        # Beim Start mit Pfadargument gab es kein Oeffnen, also jetzt einmal zaehlen.
        shoot.on_disk = len(index.find_raws(shoot.path, shoot.cfg))
    con = shoot.con()
    counts = {
        "on_disk": shoot.on_disk,
        "images": con.execute("SELECT COUNT(*) FROM image").fetchone()[0],
        "technical": con.execute("SELECT COUNT(*) FROM technical").fetchone()[0],
        "clusters": con.execute("SELECT COUNT(*) FROM cluster").fetchone()[0],
        # Bilder, die aus ihrer Serie weiterkommen: die Vorauswahl, und wo sie
        # nie gelaufen ist, der Repraesentant. Genau das, was Stufe 3 bewertet.
        "picked": con.execute(
            "SELECT COUNT(*) FROM cluster_member WHERE pick_rank IS NOT NULL").fetchone()[0],
        # Was (neu) bewertet werden muss: unbewertet, von einem anderen Modell oder veraltet.
        "to_score": (sc := score.counts(con, shoot.cfg))["pending"],
        "scorable": sc["scorable"],             # Bilder der Vorauswahl mit Bildvektor: das Ganze
        "no_embedding": sc["no_embedding"],     # ohne Vektor: erst messen (embedding)
        "dng_failed": con.execute("SELECT COUNT(*) FROM dng_state d JOIN image i ON i.rel_path = d.rel_path "
                               "WHERE d.state = 'failed'").fetchone()[0],
        "open_groups": con.execute(
            """SELECT COUNT(*) FROM (
                 SELECT c.id FROM cluster c JOIN cluster_member m ON m.cluster_id = c.id
                 GROUP BY c.id HAVING COUNT(*) > 1
                    AND SUM(CASE WHEN m.pick_rank IS NOT NULL THEN 1 ELSE 0 END) = 0)""").fetchone()[0],
        "scored": con.execute("SELECT COUNT(*) FROM score").fetchone()[0],
        "measured": con.execute("SELECT COUNT(*) FROM measure").fetchone()[0],
        "model_measured": wertung.model_measured(con),
        "embedded": con.execute("SELECT COUNT(*) FROM embedding").fetchone()[0],
        "eyes_closed": con.execute(
            "SELECT COUNT(*) FROM technical WHERE verdict = 'eyes'").fetchone()[0],
        "seen": con.execute("SELECT COUNT(*) FROM image WHERE seen_at IS NOT NULL").fetchone()[0],
        "human": con.execute("SELECT COUNT(*) FROM decision WHERE source='human'").fetchone()[0],
        "highlight": con.execute("SELECT COUNT(*) FROM decision WHERE tier='highlight'").fetchone()[0],
        "full": con.execute("SELECT COUNT(*) FROM decision WHERE tier='full'").fetchone()[0],
    }
    phases = [
        {"phase": r["phase"] or "Hauptordner", "count": r["n"], "chosen": r["gewaehlt"]}
        for r in con.execute(
            """SELECT i.phase, COUNT(*) n,
                      SUM(CASE WHEN d.tier IN ('full','highlight') THEN 1 ELSE 0 END) gewaehlt
               FROM image i LEFT JOIN decision d ON d.image_id = i.id
               GROUP BY i.phase ORDER BY i.phase""")
    ]
    runs = [dict(r) for r in con.execute(
        "SELECT * FROM run ORDER BY id DESC LIMIT 10")]
    con.close()
    running = state.job_of(shoot)
    # Leerer Index und ein verwaister Zustand, der zu den Dateien hier passt:
    # das ist ein verschobener Ordner, kein neues Shooting.
    orphans = db.match(shoot.path) if not counts["images"] else []
    nested = verschachtelt(shoot.path)
    return {
        "open": True, "name": shoot.path.name, "path": shoot.key,
        "counts": counts, "phases": phases, "runs": runs, "orphans": orphans,
        "nested": nested,
        "disk_phases": disk_phases(shoot.path, shoot.cfg),
        "mode": read_mode(shoot.path),
        "offline": shoot.cfg.get("offline", False),
        # Ob die Wertung ueberhaupt rechnen kann, und wenn nicht, warum (in Worten).
        "scoring_ready": counts["model_measured"],
        "lokal_reason": None if counts["model_measured"] else wertung.LOKAL_REASON,
        "genre": shoot.cfg["shoot"]["genre"],
        # Steht die Arbeitsweise in <shoot>/fotocull.toml? Wenn nicht, fragt die
        # Oberflaeche beim Oeffnen.
        "genre_set": bool(config.read_table(shoot.path / "fotocull.toml", "shoot").get("genre")),
        # Nur die Durchgaenge dieser Arbeitsweise zaehlen: ein Paket, das nur die
        # Landschaft braucht, nimmt der Hochzeit den Knopf nicht.
        "measure": {"enabled": measure.is_enabled(shoot.cfg),
                    "passes": measure.passes_for(shoot.cfg["shoot"]["genre"], shoot.cfg),
                    "runnable": measure.package_status(shoot.cfg)[0],
                    "skipped": measure.package_status(shoot.cfg)[1]},
        # Welche Formel Stufe 4 fuer die Hochzeit nimmt: mit Messung die neue
        # (genre.hochzeit.weights), sonst die alte (select.weight_*).
        "models_ready": measure.ready(shoot.cfg),
        "formula": "gemessen" if (shoot.cfg["shoot"]["genre"] == "hochzeit"
                                  and counts["model_measured"]) else "klassisch",
        "cluster": shoot.cfg["cluster"],
        "cluster_local": sorted(
            config.read_table(shoot.path / "fotocull.toml", "cluster")),
        "job": {"id": running.id, "stage": running.stage} if running else None,
    }


# Alles, was eine Kachel braucht. Gemeinsam fuer die Liste, die Suche und "Aehnliche".
TILE_SELECT = """SELECT i.id, i.filename, i.phase, i.captured_at, i.preview_sha1, i.seen_at,
                   d.tier, d.source, d.rank,
                   s.emotion, s.moment, s.composition, s.role, s.tags,
                   t.verdict, t.sharpness, t.face_count, t.face_quality,
                   me.score AS measure_score, me.aesthetic, me.main_eyes_closed,
                   me.focus_miss,
                   (SELECT cluster_id FROM cluster_member WHERE image_id = i.id)
                       AS cluster_id,
                   (SELECT COUNT(*) FROM cluster_member m
                    WHERE m.cluster_id = (SELECT cluster_id FROM cluster_member
                                          WHERE image_id = i.id)) AS cluster_size,
                   EXISTS(SELECT 1 FROM cluster c WHERE c.representative = i.id) AS is_rep
            FROM image i
            LEFT JOIN decision d ON d.image_id = i.id
            LEFT JOIN score s ON s.image_id = i.id
            LEFT JOIN technical t ON t.image_id = i.id
            LEFT JOIN measure me ON me.image_id = i.id"""


def _tiles(con: sqlite3.Connection, ids: list[int], similarity: dict[int, float]) -> list[dict]:
    """Kacheln zu ``ids`` in genau dieser Reihenfolge, mit ihrer Aehnlichkeit."""
    if not ids:
        return []
    found = {r["id"]: dict(r) for r in con.execute(
        f"{TILE_SELECT} WHERE i.id IN ({','.join('?' * len(ids))})", ids)}
    out = []
    for i in ids:
        if i in found:
            item = found[i]
            item["tags"] = json.loads(item["tags"] or "[]")
            item["similarity"] = round(similarity[i], 4)
            out.append(item)
    return out


def image_filter(phase: str | None = None, tier: str | None = None, tag: str | None = None,
                 verdict: str | None = None, seen: bool | None = None, role: str | None = None,
                 eyes_closed: bool | None = None, scored: bool | None = None,
                 focus_miss: bool | None = None, sort: str = "time") -> tuple[str, list, str]:
    """WHERE, Argumente und ORDER BY der Bilderliste. Gemeinsam fuer die Oberflaeche
    und den MCP-Server."""
    where, args = ["1=1"], []
    if phase:
        where.append("IFNULL(i.phase,'Hauptordner') = ?"); args.append(phase)
    if tier == "none":
        # 'none' ist keine Stufe, sondern: nicht gewaehlt. Weder Highlight noch
        # Vollauswahl; ob die Auswahl 'out' geschrieben hat oder noch gar nicht
        # lief, ist fuer den Leser dasselbe (wie 'bewertet, nicht gewaehlt').
        where.append("IFNULL(d.tier,'out') = 'out'")
    elif tier:
        where.append("d.tier = ?"); args.append(tier)
    if verdict:
        where.append("t.verdict = ?"); args.append(verdict)
    if tag:
        where.append("s.tags LIKE ?"); args.append(f'%"{tag}"%')
    if role:
        # Vor der Rollenachse bewertet: leeres Feld zaehlt als 'anchor', genau
        # wie in Stufe 4. Sonst waere die Rolle in einem alten Shooting leer und
        # der Filter faende nichts. Ein *gar nicht* bewertetes Bild hat aber
        # keine Rolle - es gehoert unter keinen der vier Chips.
        where.append("s.image_id IS NOT NULL AND IFNULL(s.role,'anchor') = ?")
        args.append(role)
    if eyes_closed:
        # Augen zu: die Ampel der Stufe 1/1b, oder die Messung selbst.
        where.append("(t.verdict = 'eyes' OR me.main_eyes_closed = 1)")
    if focus_miss is not None:
        # Motiv unscharf (Fokus daneben): das Urteil aus wertung.apply_focus. 'false' heisst
        # beurteilt und in Ordnung; ein Bild ohne Urteil (kein Gesicht, Landschaft) steht in keinem.
        where.append("me.focus_miss = 1" if focus_miss else "me.focus_miss = 0")
    if scored is not None:
        # Bewertet heisst: Stufe 3 hat eine Zeile fuer das Bild geschrieben.
        where.append("s.image_id IS NOT NULL" if scored else "s.image_id IS NULL")
    if seen is not None:
        where.append("i.seen_at IS NOT NULL" if seen else "i.seen_at IS NULL")
    # 'sequence' ist die Reportage-Reihenfolge aus Stufe 4: Establisher
    # eroeffnet die Phase, Klammer schliesst sie, dazwischen die Uhrzeit.
    # Ungewaehlte Bilder haben keinen Rang. Sie kommen hinter die Folge, sonst
    # stuenden sie in SQLite als NULL davor und die Sequenz begaenne mit dem,
    # was gerade nicht ausgewaehlt ist.
    order = {"score": "s.emotion DESC, s.moment DESC, me.score DESC",
             "measure": "me.score IS NULL, me.score DESC",
             "sequence": "d.rank IS NULL, d.rank, i.captured_at"}.get(sort, "i.captured_at")
    return " AND ".join(where), args, order


def list_images(con: sqlite3.Connection, limit: int = 2000, offset: int = 0,
                **filters) -> list[dict]:
    where, args, order = image_filter(**filters)
    rows = con.execute(
        f"""{TILE_SELECT}
            WHERE {where}
            ORDER BY {order} LIMIT ? OFFSET ?""",
        (*args, limit, offset),
    ).fetchall()
    out = []
    for r in rows:
        item = dict(r)
        item["tags"] = json.loads(item["tags"] or "[]")
        out.append(item)
    return out


def count_images(con: sqlite3.Connection, **filters) -> int:
    where, args, _order = image_filter(**filters)
    return con.execute(
        f"""SELECT COUNT(*) FROM image i
            LEFT JOIN decision d ON d.image_id = i.id
            LEFT JOIN score s ON s.image_id = i.id
            LEFT JOIN technical t ON t.image_id = i.id
            LEFT JOIN measure me ON me.image_id = i.id
            WHERE {where}""", args).fetchone()[0]


@app.get("/api/images")
def api_images(
    phase: str | None = None, tier: str | None = None, tag: str | None = None,
    verdict: str | None = None, seen: bool | None = None, role: str | None = None,
    eyes_closed: bool | None = None, scored: bool | None = None,
    focus_miss: bool | None = None,
    sort: str = "time", limit: int = 2000, offset: int = 0,
    shoot: Shoot = Depends(current),
) -> list[dict]:
    """Liefert alles, was eine Kachel braucht. Ein Nachladen pro Kachel waere bei
    1000 Kacheln eine Kaskade von 1000 Anfragen."""
    con = shoot.con()
    try:
        return list_images(con, limit, offset, phase=phase, tier=tier, tag=tag, verdict=verdict,
                           seen=seen, role=role, eyes_closed=eyes_closed, scored=scored,
                           focus_miss=focus_miss, sort=sort)
    finally:
        con.close()


@app.get("/api/images/{image_id}")
def api_image(image_id: int, shoot: Shoot = Depends(current)) -> dict:
    return image_detail(shoot, image_id)


def image_detail(shoot: Shoot, image_id: int, mark_seen: bool = True,
                 create: bool = True) -> dict:
    """Alles, was zu einem Bild bekannt ist. ``mark_seen``: ob das Ansehen es als
    gesehen vermerkt (die Oberflaeche ja, ein Agent nicht)."""
    con = shoot.con(create)
    row = con.execute(
        """SELECT i.*, d.tier, d.source, d.rank, s.emotion, s.moment, s.composition,
                  s.role, s.tags, t.*,
                  i.preview_source, me.min_age, me.faces, me.face_ratio, me.eyes_closed, me.main_eyes_closed,
                  me.eye_sharpness, me.face_iqa, me.subject_sharpness, me.subject_ratio,
                  me.aesthetic, me.quality, me.composition AS composition_measure,
                  me.dynamic_range, me.contrast, me.score AS measure_score,
                  me.focus_miss, me.focus_signal
           FROM image i
           LEFT JOIN decision d ON d.image_id = i.id
           LEFT JOIN score s ON s.image_id = i.id
           LEFT JOIN technical t ON t.image_id = i.id
           LEFT JOIN measure me ON me.image_id = i.id
           WHERE i.id = ?""", (image_id,)).fetchone()
    if row is None:
        con.close()
        raise HTTPException(404, "Unbekanntes Bild")
    siblings = [dict(r) for r in con.execute(
        """SELECT i.id, i.filename, i.preview_sha1, i.captured_at,
                  EXISTS(SELECT 1 FROM cluster c WHERE c.representative = i.id) AS is_rep
           FROM cluster_member m JOIN image i ON i.id = m.image_id
           WHERE m.cluster_id = (SELECT cluster_id FROM cluster_member WHERE image_id = ?)
           ORDER BY i.captured_at""", (image_id,))]
    if mark_seen:
        con.execute("UPDATE image SET seen_at = ? WHERE id = ? AND seen_at IS NULL",
                    (score.now(), image_id))
        con.commit()
    con.close()
    item = dict(row)
    item["tags"] = json.loads(item.get("tags") or "[]")
    item["siblings"] = siblings
    item["labels"] = technical.labels_of(item, shoot.cfg)
    return item


class GenreBody(BaseModel):
    genre: str


@app.post("/api/shoot/genre")
def api_genre(body: GenreBody, shoot: Shoot = Depends(current)) -> dict:
    # Wie ein Lauf: die Arbeitsweise aendert die Konfiguration, auf der ein anderer Prozess rechnet.
    with shoot_lock(shoot):
        return set_genre(shoot, body.genre)


def set_genre(shoot: Shoot, genre: str) -> dict:
    """Arbeitsweise dieses Shootings festhalten (in <shoot>/fotocull.toml). Die
    Wertung folgt ihr beim naechsten Lauf; die Messung selbst bleibt gueltig.
    Der Aufrufer haelt die Sperre des Shootings (``shoot_lock``, ``lock.shoot_lock``)."""
    if genre not in measure.GENRE_PASSES:
        raise HTTPException(400, f"Unbekannte Arbeitsweise: {genre}")
    config.save(shoot.path / "fotocull.toml", "shoot", {"genre": genre})
    shoot.cfg["shoot"]["genre"] = genre
    con = shoot.con()
    try:
        wertung.refresh(con, shoot.cfg)
    finally:
        con.close()
    return {"genre": genre, "passes": measure.passes_for(genre, shoot.cfg)}


def _embeddings_or_409(con: sqlite3.Connection):
    ids, matrix = measure.embeddings(con)
    if not ids:
        raise HTTPException(409, "Noch keine Embeddings: erst messen "
                                 "(Stufe 1b, Durchgang embedding)")
    return ids, matrix


@app.get("/api/search")
def api_search(q: str = Query(..., min_length=1), limit: int = 60,
               shoot: Shoot = Depends(current)) -> list[dict]:
    """Textsuche: der Text wird mit SigLIP 2 gerechnet und nach Kosinus gegen die
    Bildvektoren sortiert. Das Textmodell bleibt nach dem ersten Aufruf geladen."""
    return search_tiles(shoot, q, limit)


def search_tiles(shoot: Shoot, q: str, limit: int, create: bool = True) -> list[dict]:
    """Geladen wird dabei nie aus dem Netz: fehlt das Textmodell, ist das ein Fehler."""
    con = shoot.con(create)
    try:
        ids, matrix = _embeddings_or_409(con)
        try:
            if not measure.Embedding(weights.models_dir(shoot.cfg)).cached():
                raise HTTPException(503, "Das Textmodell fehlt. Installiere die lokalen Modelle "
                                     "(Einstellungen › Lokale Modelle).")
            vec = measure.embedding.encode_text(
                [q], weights.models_dir(shoot.cfg),
                offline=bool(shoot.cfg.get("offline")))[0]
        except ImportError as exc:
            raise HTTPException(503, f"Die lokalen Modelle sind nicht installiert. "
                                     f"{measure.INSTALL_HINT}.") from exc
        sims = matrix @ vec
        order = np.argsort(-sims)[:max(1, min(limit, 500))]
        return _tiles(con, [ids[i] for i in order], {ids[i]: float(sims[i]) for i in order})
    finally:
        con.close()


@app.get("/api/images/{image_id}/similar")
def api_similar(image_id: int, limit: int = 24,
                shoot: Shoot = Depends(current)) -> list[dict]:
    """Die naechsten Bilder im ganzen Shooting, nicht nur in der Serie."""
    return similar_tiles(shoot, image_id, limit)


def similar_tiles(shoot: Shoot, image_id: int, limit: int, create: bool = True) -> list[dict]:
    con = shoot.con(create)
    try:
        ids, matrix = _embeddings_or_409(con)
        if image_id not in ids:
            raise HTTPException(404, "Fuer dieses Bild gibt es keinen Vektor")
        sims = matrix @ matrix[ids.index(image_id)]
        order = [i for i in np.argsort(-sims) if ids[i] != image_id][:max(1, min(limit, 500))]
        return _tiles(con, [ids[i] for i in order], {ids[i]: float(sims[i]) for i in order})
    finally:
        con.close()


# EXIF-Lage 1..8 auf die Operationen von Pillow. Der eingebettete Preview
# traegt kein EXIF, der Browser kann also nicht selbst drehen — das passiert hier.
_TRANSPOSE = {
    2: "FLIP_LEFT_RIGHT", 3: "ROTATE_180", 4: "FLIP_TOP_BOTTOM",
    5: "TRANSPOSE", 6: "ROTATE_270", 7: "TRANSVERSE", 8: "ROTATE_90",
}


def preview_source(shoot: Shoot, image_id: int, create: bool = True) -> tuple[Path, str | None]:
    """Die Datei des Arbeitsbilds im Cache und die Operation, die es aufrichtet.
    Nie das Raw: gemessen und gezeigt wird immer das Arbeitsbild."""
    con = shoot.con(create)
    row = con.execute("SELECT preview_sha1, orientation FROM image WHERE id = ?",
                      (image_id,)).fetchone()
    con.close()
    if row is None or not row["preview_sha1"]:
        raise HTTPException(404, "Kein Preview")
    path = db.cache_dir(shoot.path) / f"{row['preview_sha1']}.jpg"
    if not path.exists():
        raise HTTPException(404, "Preview nicht im Cache. `scan` holt ihn nach.")
    return path, _TRANSPOSE.get(row["orientation"] or 1)


def preview_jpeg(path: Path, op: str | None, w: int) -> tuple[bytes, tuple[int, int]]:
    """Das Arbeitsbild auf hoechstens ``w`` Pixel lange Kante verkleinert, aufgerichtet,
    als JPEG. Gibt die Bytes und (Breite, Hoehe) zurueck."""
    from PIL import Image
    with Image.open(path) as im:
        im = im.convert("RGB")
        im.thumbnail((w, w), Image.Resampling.LANCZOS)
        if op:
            im = im.transpose(getattr(Image.Transpose, op))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=82)
        return buf.getvalue(), im.size


@app.get("/api/preview/{image_id}")
def api_preview(image_id: int, w: int = Query(800),
                shoot: Shoot = Depends(current)) -> Response:
    path, op = preview_source(shoot, image_id)
    if w >= 1600 and op is None:
        return FileResponse(path, media_type="image/jpeg")
    data, _size = preview_jpeg(path, op, w)
    return Response(data, media_type="image/jpeg",
                    headers={"Cache-Control": "max-age=86400"})


@app.put("/api/images/{image_id}/decision")
def api_decision(image_id: int, body: DecisionBody,
                 shoot: Shoot = Depends(current)) -> dict:
    return set_decision(shoot, image_id, body.tier, body.rank)


def set_decision(shoot: Shoot, image_id: int, tier: str, rank: int | None = None,
                 mark_seen: bool = True, create: bool = True) -> dict:
    """Eine Entscheidung von Hand. Sie bleibt, wenn die Auswahl neu laeuft."""
    if tier not in ("highlight", "full", "out", "clear"):
        raise HTTPException(400, "tier muss highlight, full, out oder clear sein")
    con = shoot.con(create)
    try:
        if con.execute("SELECT 1 FROM image WHERE id = ?", (image_id,)).fetchone() is None:
            raise HTTPException(404, "Unbekanntes Bild")
        if tier == "clear":
            # Markierung loeschen: zurueck auf die Entscheidung des Modells.
            con.execute("UPDATE decision SET source='model' WHERE image_id=?", (image_id,))
        else:
            con.execute(
                """INSERT INTO decision (image_id, tier, source, rank, decided_at)
                   VALUES (?, ?, 'human', ?, ?)
                   ON CONFLICT(image_id) DO UPDATE SET
                     tier=excluded.tier, source='human', rank=excluded.rank,
                     decided_at=excluded.decided_at""",
                (image_id, tier, rank, score.now()))
        if mark_seen:
            con.execute("UPDATE image SET seen_at=? WHERE id=? AND seen_at IS NULL",
                        (score.now(), image_id))
        con.commit()
        row = con.execute("SELECT tier, source, rank FROM decision WHERE image_id = ?",
                          (image_id,)).fetchone()
    finally:
        con.close()
    return {"ok": True, "decision": dict(row) if row else None}


@app.put("/api/highlights/order")
def api_order(body: OrderBody, shoot: Shoot = Depends(current)) -> dict:
    con = shoot.con()
    for rank, image_id in enumerate(body.ids, start=1):
        con.execute("UPDATE decision SET rank=?, source='human' WHERE image_id=?",
                    (rank, image_id))
    con.commit()
    con.close()
    return {"ok": True}


@app.post("/api/export")
def api_export(body: ExportBody, shoot: Shoot = Depends(current)) -> dict:
    try:
        return run_export(shoot, body.dry_run, body.list)
    except lock.Busy as exc:             # Schreiben nur, wenn sonst niemand im Shooting laeuft
        raise HTTPException(409, str(exc)) from exc


def run_export(shoot: Shoot, dry_run: bool = True, with_list: bool = False,
               create: bool = True, files: bool = False) -> dict:
    con = shoot.con(create)
    try:
        result = export.run(shoot.path, con, dry_run=dry_run)
        payload = result.as_dict()
        payload["dry_run"] = dry_run
        if files:                       # die Dateinamen statt nur der Zahlen (MCP-Server)
            payload["written_files"], payload["merged_files"] = result.written, result.merged
        if not dry_run:
            # Der einzige Beleg, dass exportiert wurde: die Sidecars liegen neben den
            # ARWs, und danach zu suchen kostet mehr als eine Zeile im Protokoll.
            con.execute(
                """INSERT INTO run (stage, state, items, done, started_at, ended_at)
                   VALUES ('export', 'fertig', ?, ?, ?, ?)""",
                (len(result.written) + len(result.merged),
                 len(result.written) + len(result.merged), score.now(), score.now()))
            con.commit()
        if with_list:
            payload["names"] = export.name_list(con)
        return payload
    finally:
        con.close()


# ------------------------------------------------------------------ Jobs

# Grenzen fuer alles, was aus der Oberflaeche kommt: ein vertippter Wert soll
# nicht das ganze Shooting in einen Cluster werfen oder 40 Bilder je Serie an
# ein Modell schicken. Was hier nicht steht, wird nur auf den Typ der Vorgabe
# gebracht (Zahl, Text, Ja/Nein).
GRENZEN: dict[str, dict[str, tuple]] = {
    "cluster": {"max_seconds": (float, 0.0, 60.0), "max_hamming": (int, 1, 32),
                "scene_seconds": (float, 0.0, 600.0), "min_cosine": (float, 0.5, 1.0),
                "weight_face_quality": (float, 0.0, 1.0),
                "weight_sharpness": (float, 0.0, 1.0),
                "weight_face_count": (float, 0.0, 1.0)},
    "shortlist": {"max_picks": (int, 1, 10), "distinct_cosine": (float, 0.5, 1.0)},
    "select": {"candidates": (int, 10, 500), "role_floor": (float, 0.0, 2.0),
               "mmr_lambda": (float, 0.0, 1.0),
               "weight_emotion": (float, 0.0, 1.0), "weight_moment": (float, 0.0, 1.0),
               "weight_composition": (float, 0.0, 1.0),
               "weight_technical": (float, 0.0, 1.0)},
    "dng": {"side_px": (int, 800, 4000), "batch": (int, 1, 200)},
    "scenes": {"gap_minutes": (float, 1.0, 600.0), "adaptive_k": (float, 1.0, 50.0),
               "max_scene_size": (int, 5, 500)},
    "technical": {"sharpness_soft": (float, 1.0, 5000.0),
                  "exposure_dark": (float, 0.0, 1.0), "exposure_bright": (float, 0.0, 1.0),
                  "clipping_max": (float, 0.0, 1.0), "face_quality_eyes": (float, 0.0, 1.0)},
}

# Was die Einstellungsseite anfassen darf. Alles andere bleibt der Datei
# vorbehalten - `index` etwa aendert man nicht zwischen zwei Klicks.
TABELLEN = ("shortlist", "select", "scenes", "cluster", "dng", "technical", "gewichte")

# "gewichte" ist die Hochzeitsformel der Stufe 4 mit Messung. Sie steht in der
# Konfiguration unter [genre.hochzeit.weights], die Einstellungsseite kennt sie
# unter diesem kurzen Namen und schreibt dorthin.
PFAD = {"gewichte": "genre.hochzeit.weights"}


def _tabelle(cfg: dict, table: str) -> dict:
    """Der Abschnitt ``table`` in ``cfg`` (oder in den Vorgaben), auch verschachtelt."""
    node = cfg
    for teil in PFAD.get(table, table).split("."):
        node = node[teil]
    return node


GRENZEN["gewichte"] = {k: (float, 0.0, 1.0)
                       for k in ("emotion", "moment", "composition", "messung")}


def _wert(table: str, key: str, roh):
    """Einen einzelnen Wert pruefen und in die Form der Vorgabe bringen."""
    vorgabe = _tabelle(config.DEFAULTS, table)[key]
    grenze = GRENZEN.get(table, {}).get(key)
    if grenze:
        cast, low, high = grenze
        try:
            return min(high, max(low, cast(roh)))
        except (TypeError, ValueError):
            raise HTTPException(400, f"{key}: keine Zahl") from None
    if isinstance(vorgabe, bool):
        return bool(roh)
    if isinstance(vorgabe, str):
        text = str(roh).strip()
        if not text and key != "converter":          # leer = der uebliche Ort
            raise HTTPException(400, f"{key}: leer")
        return text
    raise HTTPException(400, f"{key} laesst sich hier nicht setzen")


def schreibe_config(shoot: "Shoot | None", table: str, werte: dict,
                    scope: str = "global") -> list[str]:
    """Die Regler leben in der globalen Konfiguration. Ein Ordner erbt sie oder
    setzt sie selbst (``scope='shoot'``); beim Zurueckschalten auf global wird
    die oertliche Ausnahme geloescht, sonst wuerde sie den neuen Wert verdecken.
    Gibt Warnungen fuer die UI zurueck - ein Schreibfehler stoppt keinen Job."""
    if not werte:
        return []
    if shoot is not None:
        _tabelle(shoot.cfg, table).update(werte)
    lokal = shoot.path / "fotocull.toml" if shoot is not None else None
    pfad = PFAD.get(table, table)
    try:
        if scope == "shoot":
            if lokal is None:
                raise ValueError("kein Shooting offen")
            config.save(lokal, pfad, werte)
        else:
            config.save(config.USER_CONFIG, pfad, werte)
            if lokal is not None:
                config.save(lokal, pfad, dict.fromkeys(werte))   # Ausnahme aufheben
    except (OSError, ValueError) as exc:      # Werte gelten trotzdem, nur nicht dauerhaft
        return [f"Nicht gespeichert: {exc}"]
    if scope != "shoot":
        # Global heisst global: die anderen offenen Tabs haben ihre Konfiguration
        # beim Oeffnen gelesen und wuessten sonst nichts davon.
        for anderes in state.shoots.values():
            if anderes is not shoot:
                anderes.cfg = config.load(anderes.path)
    return []


def apply_cluster_params(shoot: "Shoot | None", params: dict) -> list[str]:
    """Die zwei Serien-Regler, die als Job-Parameter mitkommen."""
    werte = {key: _wert("cluster", key, params[key])
             for key in ("max_seconds", "max_hamming") if params.get(key) is not None}
    if shoot is None:
        return []
    return schreibe_config(shoot, "cluster", werte, params.get("scope", "global"))


def _run_job(job: Job, shoot: Shoot, params: dict) -> None:
    """Eine Stufe als Auftrag der Oberflaeche: Fehler und Abbruch landen im Auftrag.
    ``job.on_done`` gibt die Sperre des Shootings frei, bevor der Abschluss gemeldet wird -
    wer ihn sieht, darf gleich den naechsten Auftrag starten."""
    outcome = "fehler"
    try:
        execute_stage(job, shoot, params)
        outcome = "fertig"
    except KeyboardInterrupt:
        outcome = "abgebrochen"
    except Exception as exc:                    # noqa: BLE001 - landet in der UI
        job.error = f"{type(exc).__name__}: {exc}"
    finally:
        # Erst die Sperre frei, dann den Abschluss sichtbar machen: wer "fertig" sieht,
        # darf gleich den naechsten Auftrag starten und bekommt nie ein Busy.
        if job.on_done:
            job.on_done()
        job.state = outcome
        job.emit()


def execute_stage(job: Job, shoot: Shoot, params: dict, create: bool = True) -> None:
    """Eine Stufe der Pipeline ausfuehren, Ergebnis in ``job.result`` und ``job.notes``.

    Die Ausnahmen gehen an den Aufrufer (``KeyboardInterrupt`` beim Abbruch ueber
    ``job.progress``): die Oberflaeche macht daraus den Zustand des Auftrags, der
    MCP-Server eine Antwort. Eine Stufe, ein Code - hier und nirgends sonst.
    """
    cfg = shoot.cfg
    con = shoot.con(create)
    try:
        if job.stage == "scan":
            total, notes = index.run(shoot.path, con, cfg, job.progress,
                                     retry_failed=bool(params.get("retry")))
            job.notes += [f"{n.rel_path}: {n.reason}" for n in notes]
            measured, tnotes = technical.run(shoot.path, con, cfg, job.progress)
            job.notes += tnotes
            # Die Messung steht vor dem Clustern: die Embedding-Regel der Serien
            # braucht ihre Vektoren. Ohne die Pakete bleibt es bei einer Anmerkung.
            modelled = 0
            if measure.is_enabled(cfg):
                modelled, mnotes = measure.run(shoot.path, con, cfg, job.progress)
                job.notes += mnotes
            images, groups = cluster.run(con, cfg)
            job.result = {"indexed": total, "measured": measured, "modelled": modelled,
                          "images": images, "clusters": groups}
        elif job.stage == "prepare":
            # Beim Oeffnen eines Ordners: Arbeitsbilder (Stufe 0), Technik, und - wenn die
            # Modelle da sind - die Messung. Ohne Gruppieren: dessen Regler bleiben beim
            # Benutzer. Idempotent, ein zweiter Lauf kostet nur, was neu ist.
            total, notes = index.run(shoot.path, con, cfg, job.progress,
                                     retry_failed=bool(params.get("retry")))
            job.notes += [f"{n.rel_path}: {n.reason}" for n in notes]
            measured, tnotes = technical.run(shoot.path, con, cfg, job.progress)
            job.notes += tnotes
            modelled = 0
            if measure.is_enabled(cfg):
                modelled, mnotes = measure.run(shoot.path, con, cfg, job.progress)
                job.notes += mnotes
            job.result = {"indexed": total, "measured": measured, "modelled": modelled}
        elif job.stage == "quick":
            # Der Schnellweg fuer fertig sortierte Reportagen, lokal: einlesen,
            # messen, bewerten (Zero-Shot), waehlen. Kein Gruppieren und keine
            # Vorauswahl: was der Fotograf schon aussortiert hat, muss fotocull
            # nicht noch einmal aussortieren.
            total, notes = index.run(shoot.path, con, cfg, job.progress)
            job.notes += [f"{n.rel_path}: {n.reason}" for n in notes]
            modelled = 0
            if measure.is_enabled(cfg):
                modelled, mnotes = measure.run(shoot.path, con, cfg, job.progress)
                job.notes += mnotes
            bilder = cluster.singles(con)
            scored = score.run(shoot.path, con, cfg, job.progress)
            gewaehlt = select.run(shoot.path, con, cfg, 0,
                                  int(params.get("target", 0)),
                                  params.get("targets") or None,
                                  bool(params.get("exclude_minors")))
            job.result = {"indexed": total, "images": bilder, "modelled": modelled,
                          "scored": scored.get("scored", 0),
                          "excluded": gewaehlt["excluded"],
                          "focus_missed": gewaehlt["focus_missed"],
                          "full": gewaehlt["full"]}
        elif job.stage == "measure":
            modelled, mnotes = measure.run(shoot.path, con, cfg, job.progress,
                                           genre=params.get("genre"),
                                           allow_download=bool(params.get("download")))
            job.notes += mnotes
            # Neue Vektoren koennen Serien verbinden. Neu gruppiert wird nur, wo es
            # schon Serien gibt; Serien mit unveraenderten Bildern behalten ihre
            # Vorauswahl (cluster.run), die Auswahl wird also nicht neu bezahlt.
            reclustered = cluster.rebuild(con, cfg) if modelled else None
            job.result = {"modelled": modelled,
                          "clusters": reclustered[1] if reclustered else None}
        elif job.stage == "cluster":
            images, groups = cluster.run(con, cfg)
            job.result = {"images": images, "clusters": groups}
        elif job.stage == "shortlist":
            job.result = shortlist.run(shoot.path, con, cfg, None, job.progress)
        elif job.stage == "score":
            job.result = score.run(shoot.path, con, cfg, job.progress)
        elif job.stage == "rescore":
            # "Neu bewerten": alles neu rechnen und die alten Bewertungen erst am Ende ersetzen
            # (bei Abbruch oder ohne Embeddings bleiben sie); Entscheidungen von Hand bleiben.
            job.result = score.run(shoot.path, con, cfg, job.progress, rescore=True)
            if job.result.get("note"):
                job.notes.append(job.result["note"])
        elif job.stage == "select":
            job.result = select.run(shoot.path, con, cfg,
                                    int(params.get("highlights", 30)),
                                    int(params.get("full", 550)))
        else:
            raise ValueError(f"Unbekannte Stufe: {job.stage}")
    finally:
        con.close()


@app.post("/api/jobs")
def api_job(body: JobBody, shoot: Shoot = Depends(current)) -> dict:
    # Pruefen und eintragen in einem Zug unter dem Schloss: zwei gleichzeitige Anfragen
    # (ein Doppelklick, ein zweiter Tab) duerfen nicht beide "frei" sehen.
    with state.lock:
        if state.job_of(shoot):
            raise HTTPException(400, "In diesem Shooting läuft schon etwas")
        job = Job(id=state.next_job, stage=body.stage, shoot=shoot.key)
        state.jobs[job.id] = job
        state.next_job += 1
    # Auch ein anderer Prozess (zweite Oberflaeche, Kommandozeile, MCP-Server) darf in
    # diesem Shooting nicht zugleich laufen: die Dateisperre gilt ueber Prozesse.
    flock = lock.shoot_lock(shoot.path)
    try:
        flock.acquire()
        if body.stage in ("scan", "cluster"):
            job.notes += apply_cluster_params(shoot, body.params)
    except lock.Busy as exc:
        with state.lock:
            state.jobs.pop(job.id, None)
        raise HTTPException(400, str(exc)) from exc
    except BaseException:
        flock.release()
        with state.lock:
            state.jobs.pop(job.id, None)
        raise

    job.on_done = flock.release

    def run() -> None:
        try:
            _run_job(job, shoot, body.params)
        finally:
            flock.release()                  # idempotent; falls _run_job es nicht mehr schaffte

    threading.Thread(target=run, daemon=True).start()
    return {"id": job.id, "stage": job.stage, "shoot": job.shoot}


@app.get("/api/jobs/{job_id}/events")
def api_job_events(job_id: int) -> StreamingResponse:
    job = state.jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "Unbekannter Auftrag")
    listener: queue.Queue = queue.Queue()
    job.listeners.append(listener)
    job.emit()

    def stream():
        try:
            while True:
                try:
                    payload = listener.get(timeout=15)
                except queue.Empty:
                    yield ": ping\n\n"
                    continue
                yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                if payload["state"] in ("fertig", "fehler", "abgebrochen"):
                    return
        finally:
            if listener in job.listeners:
                job.listeners.remove(listener)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache"})


@app.delete("/api/jobs/{job_id}")
def api_job_cancel(job_id: int) -> dict:
    job = state.jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "Unbekannter Auftrag")
    job.cancel.set()
    return {"ok": True}



# ------------------------------------------------- Lokale Modelle installieren

class Install:
    """Die Installation der lokalen Modelle. Global, an kein Shooting gebunden;
    hoechstens eine zugleich (und keine, solange gemessen wird: ``measure.exclusive``)."""

    def __init__(self, passes: list[str] | None) -> None:
        self.passes = passes
        self.state = "läuft"
        self.step = "runtime"
        self.label = "Start"
        self.done = 0.0
        self.total: float | None = None
        self.unit: str | None = None
        self.result: dict | None = None
        self.error: str | None = None
        self.cancel = threading.Event()
        self.listeners: list[queue.Queue] = []
        self.last_emit = 0.0
        self.started = time.monotonic()
        self.ended: float | None = None
        self.extra: dict = {}                    # Schritt n von m, Hinweis bei Stille, Durchgaenge ...

    # Was der Rahmen (fortschritt.Frame) zusaetzlich meldet; eine alte Seite ignoriert es.
    EXTRA = ("n", "of", "title", "step_seconds", "idle", "note", "plan_mb", "detail",
             "passes_state", "pass", "pass_done", "pass_total")

    def payload(self) -> dict:
        end = self.ended if self.ended is not None else time.monotonic()
        return {"state": self.state, "step": self.step, "label": self.label,
                "done": round(self.done, 1), "total": self.total, "unit": self.unit,
                **self.extra, "elapsed": int(end - self.started),
                "passes": self.passes, "result": self.result, "error": self.error,
                # Das Protokoll dieses Laufs: die Oberflaeche nennt den Pfad beim Fehler.
                "log": str(installlog.path())}

    def emit(self) -> None:
        for listener in list(self.listeners):
            listener.put(self.payload())

    def progress(self, ev: dict) -> None:
        self.step = ev.get("step", self.step)
        self.label = ev.get("label", self.label)
        self.done = ev.get("done") or 0.0
        self.total = ev.get("total")
        self.unit = ev.get("unit")
        self.extra = {k: ev[k] for k in self.EXTRA if k in ev}
        now = time.monotonic()
        if now - self.last_emit > 0.4:          # nicht bei jedem Byte
            self.last_emit = now
            self.emit()


def _install_info() -> dict:
    """Was ins Protokoll gehoert, bevor etwas schiefgeht: System, Python, Zertifikate, uv."""
    info = netz.diagnose()
    return {"fotocull": __version__, "system": f"{platform.system()} {platform.release()} {platform.machine()}",
            "python": f"{sys.version.split()[0]}, frozen={bool(getattr(sys, 'frozen', False))}",
            "uv": f"{runtime.UV_VERSION}, Ziel {runtime.uv_target()}",
            "zertifikate": info["certifi_cafile"] or "(certifi fehlt, Systemzertifikate)",
            "ssl_standard": f"{info['openssl_cafile']} (da: {info['openssl_cafile_exists']})",
            "runtime": runtime.state()["state"]}


def _install_thread(inst: Install, cfg: dict) -> None:
    """Jeder Ausgang landet im Zustand (``fertig``, ``abgebrochen``, ``fehler``) und im Protokoll:
    auch ein Fehler, den niemand erwartet hat, darf die Oberflaeche nicht auf "laeuft" stehen lassen."""
    try:
        installlog.start(inst.passes, _install_info())
    except Exception:                           # noqa: BLE001 - das Protokoll darf nichts kippen
        pass

    def progress(ev: dict) -> None:
        installlog.step(ev)
        inst.progress(ev)

    try:
        inst.result = installer.run(inst.passes, cfg, progress, inst.cancel)
        inst.state = "fertig"
    except runtime.Cancelled:
        inst.state = "abgebrochen"
    except (runtime.InstallError, measure.Busy, ValueError) as exc:
        inst.state, inst.error = "fehler", str(exc) or type(exc).__name__
        installlog.error(exc)
    except BaseException as exc:                # noqa: BLE001 - landet in der UI
        inst.state, inst.error = "fehler", f"{type(exc).__name__}: {exc}"
        installlog.error(exc)
    finally:
        inst.ended = time.monotonic()
        installlog.finish(inst.state + (f": {inst.error}" if inst.error else ""))
        inst.emit()


class InstallBody(BaseModel):
    passes: list[str] | None = None
    accept_licence: bool = False


def _install_state() -> "Install | None":
    return state.install


@app.get("/api/models")
def api_models() -> dict:
    """Was installiert ist und was ein Klick kosten wuerde. Global: die Modelle
    gehoeren der App, nicht einem Shooting."""
    cfg = config.load()
    rt = runtime.state()
    rows = []
    for r in measure.info(cfg):
        if not r["size_mb"]:
            continue
        rows.append({**r, "packages_ok": not r["missing"],
                     "commercial_ok": "nicht-kommerziell" not in r["licence"]
                     and "unklar" not in r["licence"]})
    plan = installer.plan(cfg)
    inst = _install_state()
    mode = measure.mode()
    return {
        "mode": mode, "runtime": {**rt, "size_mb": round(runtime.dir_mb(runtime.runtime_dir()))
                                  if rt["state"] != "none" else 0},
        # Welcher Paketsatz auf diesem Rechner gebaut wird; "note" nennt Einschraenkungen.
        "platform": {"system": platform.system(), "machine": platform.machine(),
                     # Nicht installierbar (macOS zu alt fuer die Pakete): der Text sagt warum.
                     "blocked": runtime.install_block()},
        # NVIDIA-Karte da, aber die Modelle rechnen auf dem Prozessor (Treiber unter 580).
        "gpu_note": measure.gpu_note(),
        "device": measure.device_words(cfg), "passes": rows, "plan": plan,
        "total_mb": sum(r["size_mb"] for r in rows if not r["optional"]),
        "vlm_on": bool((cfg.get("measure") or {}).get("vlm_tags")),
        "free_mb": round(runtime.free_mb(weights.models_dir(cfg))),
        "offline": bool(cfg.get("offline")),
        "uv_ok": bool(runtime.find_uv() or runtime.uv_target() in runtime.UV_SHA256),
        "busy": measure.busy(),
        # Adobe DNG Converter: macht die Arbeitsbilder (siehe dng.py). Auf Linux gibt es ihn nicht.
        "dng": {"found": dng.converter_path(cfg) is not None,
                "path": str(dng.converter_path(cfg) or ""),
                "supported": platform.system() in ("Darwin", "Windows") or bool(
                    (cfg.get("dng") or {}).get("converter")),
                "url": dng.DOWNLOAD_PAGE},
        "install": inst.payload() if inst else None,
        "install_log": str(installlog.path()) if installlog.path().is_file() else None,
        "installed": measure.mode() != "missing" and all(r["cached"] for r in rows),
    }


class VlmBody(BaseModel):
    enabled: bool


@app.post("/api/models/vlm")
def api_models_vlm(body: VlmBody) -> dict:
    """Den optionalen Durchgang vlm_tags ein- oder ausschalten (er muss installiert sein,
    um eingeschaltet zu werden). Gilt fuer alle Shootings; gemessen wird beim naechsten Lauf."""
    cfg = config.load()
    p = measure._make(measure.REGISTRY["vlm_tags"], weights.models_dir(cfg), cfg)
    if body.enabled and not p.cached():
        raise HTTPException(400, "Die Bildbeschreibung ist nicht installiert.")
    config.save(config.USER_CONFIG, "measure", {"vlm_tags": body.enabled})
    return {"vlm_on": body.enabled}


@app.post("/api/models/install")
def api_models_install(body: InstallBody) -> dict:
    def refuse(code: int, text: str) -> HTTPException:
        installlog.write(f"Installation abgelehnt ({code}): {text}")
        return HTTPException(code, text)

    if not body.accept_licence:
        raise refuse(400, "Der Lizenzhinweis muss bestätigt werden.")
    try:
        cfg = config.load()
        installer.pass_names(body.passes)
    except ValueError as exc:
        raise refuse(400, str(exc)) from exc
    except Exception as exc:                    # noqa: BLE001 - als Text zur Oberflaeche, nicht als nackte 500
        installlog.error(exc)
        raise HTTPException(500, f"Die Installation konnte nicht vorbereitet werden: {type(exc).__name__}: {exc}") from exc
    if cfg.get("offline"):
        raise refuse(400, "--offline ist gesetzt: Die Installation braucht das Netz.")
    try:
        blocked = runtime.install_block() and (runtime.intel_mac() or installer.plan(cfg, body.passes)["needs_runtime"])
    except Exception as exc:                    # noqa: BLE001
        installlog.error(exc)
        raise HTTPException(500, f"Die Installation konnte nicht vorbereitet werden: {type(exc).__name__}: {exc}") from exc
    if blocked:
        raise refuse(400, runtime.install_block())       # vorab, nicht als Fehler von uv
    with state.lock:
        old = _install_state()
        if old and old.state == "läuft":
            raise refuse(409, "Es läuft schon eine Installation.")
        if measure.busy():
            raise refuse(409, "Es läuft gerade eine Messung. Erst warten, bis sie fertig ist.")
        inst = state.install = Install(body.passes)
    threading.Thread(target=_install_thread, args=(inst, cfg), daemon=True).start()
    return inst.payload()


@app.get("/api/models/install/events")
def api_models_install_events() -> StreamingResponse:
    inst = _install_state()
    if inst is None:
        raise HTTPException(404, "Es wurde noch nichts installiert.")
    listener: queue.Queue = queue.Queue()
    inst.listeners.append(listener)
    listener.put(inst.payload())

    def stream():
        try:
            while True:
                try:
                    payload = listener.get(timeout=15)
                except queue.Empty:
                    yield ": ping\n\n"
                    continue
                yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                if payload["state"] != "läuft":
                    return
        finally:
            if listener in inst.listeners:
                inst.listeners.remove(listener)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache"})


@app.delete("/api/models/install")
def api_models_install_cancel() -> dict:
    inst = _install_state()
    if inst is None or inst.state != "läuft":
        raise HTTPException(404, "Es läuft keine Installation.")
    inst.cancel.set()
    return {"ok": True}


@app.post("/api/dng/download-page")
def api_dng_download_page() -> dict:
    """Adobes Seite zum DNG Converter im Browser oeffnen. fotocull laedt Adobes Installer
    nicht selbst: er braucht Administratorrechte und Adobes Bedingungen."""
    import webbrowser

    opened = webbrowser.open(dng.DOWNLOAD_PAGE)
    return {"opened": bool(opened), "url": dng.DOWNLOAD_PAGE}


@app.delete("/api/models/runtime")
def api_models_runtime_remove() -> dict:
    """Die Laufzeit entfernen. Die Gewichte bleiben liegen."""
    inst = _install_state()
    if (inst and inst.state == "läuft") or measure.busy():
        raise HTTPException(409, "Erst abwarten, bis Installation oder Messung fertig ist.")
    measure.remote.stop_text()
    runtime.remove()
    return {"ok": True}

@app.get("/")
def api_root() -> FileResponse:
    return FileResponse(STATIC / "index.html")


def serve(shoot: Path | None, port: int, open_browser: bool = False) -> None:
    import uvicorn

    migrate_recent()
    restore(shoot)
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
