"""Stufe 5 - lokaler Server fuer die Oberflaeche.

Gebunden an 127.0.0.1, keine Authentifizierung, weil er nicht erreichbar ist.
Das gilt, solange die Bindung bleibt.
"""

from __future__ import annotations

import io
import json
import queue
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import backends, cluster, config, db, export, index, score, select, technical

STATIC = Path(__file__).parent / "static"
RECENT = Path.home() / "Library" / "Application Support" / "fotocull" / "recent.json"


# ------------------------------------------------------------------ Zustand

class State:
    def __init__(self) -> None:
        self.shoot: Path | None = None
        self.cfg: dict = config.load()
        self.on_disk: int | None = None      # ARWs im Ordner, unabhaengig vom Index
        self.jobs: dict[int, "Job"] = {}
        self.next_job = 1
        self.lock = threading.Lock()

    def con(self, create: bool = True) -> sqlite3.Connection:
        if self.shoot is None:
            raise HTTPException(400, "Kein Shooting geoeffnet")
        return db.connect(self.shoot, create=create)


state = State()


@dataclass
class Job:
    id: int
    stage: str
    state: str = "läuft"
    done: int = 0
    total: int = 0
    current: str = ""
    notes: list[str] = field(default_factory=list)
    result: dict | None = None
    error: str | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    listeners: list[queue.Queue] = field(default_factory=list)

    def emit(self) -> None:
        payload = {
            "id": self.id, "stage": self.stage, "state": self.state,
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

def read_recent() -> list[dict]:
    if not RECENT.exists():
        return []
    try:
        return json.loads(RECENT.read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        return []


def touch_recent(shoot: Path, name: str, count: int) -> None:
    RECENT.parent.mkdir(parents=True, exist_ok=True)
    entries = [e for e in read_recent() if e.get("path") != str(shoot)]
    entries.insert(0, {
        "path": str(shoot), "name": name, "images": count,
        "opened_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    })
    RECENT.write_text(json.dumps(entries[:20], ensure_ascii=False, indent=1), "utf-8")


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
        return {"ok": False, "reason": "Keine ARW in diesem Ordner oder darunter."}
    phases = sorted({index.phase_of(p.relative_to(path), cfg) or "ohne Phase" for p in raws})
    return {
        "ok": True, "images": len(raws), "phases": phases,
        "indexed": db.db_path(path).exists(), "name": path.name, "path": str(path),
    }


# ------------------------------------------------------------------ App

app = FastAPI(title="fotocull")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


class OpenBody(BaseModel):
    path: str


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


@app.get("/api/recent")
def api_recent() -> list[dict]:
    out = []
    for entry in read_recent():
        path = Path(entry["path"])
        out.append({**entry, "available": path.is_dir()})
    return out


@app.get("/api/inspect")
def api_inspect(path: str) -> dict:
    return inspect(Path(path).expanduser())


@app.post("/api/shoot/open")
def api_open(body: OpenBody) -> dict:
    path = Path(body.path).expanduser().resolve()
    found = inspect(path)
    if not found["ok"]:
        raise HTTPException(400, found["reason"])
    state.shoot = path
    state.cfg = config.load(path)
    state.on_disk = found["images"]
    con = db.connect(path)
    con.close()
    touch_recent(path, path.name, found["images"])
    return api_shoot()


@app.get("/api/shoot")
def api_shoot() -> dict:
    if state.shoot is None:
        return {"open": False, "backends": backends.available()}
    if state.on_disk is None:
        # Beim Start mit Pfadargument gab es kein Oeffnen, also jetzt einmal zaehlen.
        state.on_disk = len(index.find_raws(state.shoot, state.cfg))
    con = state.con()
    counts = {
        "on_disk": state.on_disk,
        "images": con.execute("SELECT COUNT(*) FROM image").fetchone()[0],
        "technical": con.execute("SELECT COUNT(*) FROM technical").fetchone()[0],
        "clusters": con.execute("SELECT COUNT(*) FROM cluster").fetchone()[0],
        "scored": con.execute("SELECT COUNT(*) FROM score").fetchone()[0],
        "seen": con.execute("SELECT COUNT(*) FROM image WHERE seen_at IS NOT NULL").fetchone()[0],
        "human": con.execute("SELECT COUNT(*) FROM decision WHERE source='human'").fetchone()[0],
        "highlight": con.execute("SELECT COUNT(*) FROM decision WHERE tier='highlight'").fetchone()[0],
        "full": con.execute("SELECT COUNT(*) FROM decision WHERE tier='full'").fetchone()[0],
    }
    phases = [
        {"phase": r["phase"] or "ohne Phase", "count": r["n"]}
        for r in con.execute(
            "SELECT phase, COUNT(*) n FROM image GROUP BY phase ORDER BY phase")
    ]
    runs = [dict(r) for r in con.execute(
        "SELECT * FROM run ORDER BY id DESC LIMIT 10")]
    con.close()
    running = next((j for j in state.jobs.values() if j.state == "läuft"), None)
    return {
        "open": True, "name": state.shoot.name, "path": str(state.shoot),
        "counts": counts, "phases": phases, "runs": runs,
        "offline": state.cfg.get("offline", False),
        "backends": backends.available(),
        "backend_choice": state.cfg["score"]["backend"],
        "cluster": state.cfg["cluster"],
        "job": {"id": running.id, "stage": running.stage} if running else None,
    }


@app.get("/api/images")
def api_images(
    phase: str | None = None, tier: str | None = None, tag: str | None = None,
    verdict: str | None = None, seen: bool | None = None,
    sort: str = "time", limit: int = 2000, offset: int = 0,
) -> list[dict]:
    """Liefert alles, was eine Kachel braucht. Ein Nachladen pro Kachel waere bei
    1000 Kacheln eine Kaskade von 1000 Anfragen."""
    con = state.con()
    where, args = ["1=1"], []
    if phase:
        where.append("IFNULL(i.phase,'ohne Phase') = ?"); args.append(phase)
    if tier:
        where.append("d.tier = ?"); args.append(tier)
    if verdict:
        where.append("t.verdict = ?"); args.append(verdict)
    if tag:
        where.append("s.tags LIKE ?"); args.append(f'%"{tag}"%')
    if seen is not None:
        where.append("i.seen_at IS NOT NULL" if seen else "i.seen_at IS NULL")
    order = "s.emotion DESC, s.moment DESC" if sort == "score" else "i.captured_at"
    rows = con.execute(
        f"""SELECT i.id, i.filename, i.phase, i.captured_at, i.preview_sha1, i.seen_at,
                   d.tier, d.source, d.rank,
                   s.emotion, s.moment, s.composition, s.tags, s.reason,
                   t.verdict, t.sharpness, t.face_count, t.face_quality,
                   (SELECT COUNT(*) FROM cluster_member m
                    WHERE m.cluster_id = (SELECT cluster_id FROM cluster_member
                                          WHERE image_id = i.id)) AS cluster_size,
                   EXISTS(SELECT 1 FROM cluster c WHERE c.representative = i.id) AS is_rep
            FROM image i
            LEFT JOIN decision d ON d.image_id = i.id
            LEFT JOIN score s ON s.image_id = i.id
            LEFT JOIN technical t ON t.image_id = i.id
            WHERE {' AND '.join(where)}
            ORDER BY {order} LIMIT ? OFFSET ?""",
        (*args, limit, offset),
    ).fetchall()
    con.close()
    out = []
    for r in rows:
        item = dict(r)
        item["tags"] = json.loads(item["tags"] or "[]")
        out.append(item)
    return out


@app.get("/api/images/{image_id}")
def api_image(image_id: int) -> dict:
    con = state.con()
    row = con.execute(
        """SELECT i.*, d.tier, d.source, d.rank, s.emotion, s.moment, s.composition,
                  s.tags, s.reason, t.*
           FROM image i
           LEFT JOIN decision d ON d.image_id = i.id
           LEFT JOIN score s ON s.image_id = i.id
           LEFT JOIN technical t ON t.image_id = i.id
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
    con.execute("UPDATE image SET seen_at = ? WHERE id = ? AND seen_at IS NULL",
                (score.now(), image_id))
    con.commit()
    con.close()
    item = dict(row)
    item["tags"] = json.loads(item.get("tags") or "[]")
    item["siblings"] = siblings
    return item


@app.get("/api/preview/{image_id}")
def api_preview(image_id: int, w: int = Query(800)) -> Response:
    con = state.con()
    row = con.execute("SELECT preview_sha1 FROM image WHERE id = ?", (image_id,)).fetchone()
    con.close()
    if row is None or not row["preview_sha1"]:
        raise HTTPException(404, "Kein Preview")
    path = db.cache_dir(state.shoot) / f"{row['preview_sha1']}.jpg"
    if not path.exists():
        raise HTTPException(404, "Preview nicht im Cache. `scan` holt ihn nach.")
    if w >= 1600:
        return FileResponse(path, media_type="image/jpeg")
    from PIL import Image
    with Image.open(path) as im:
        im = im.convert("RGB")
        im.thumbnail((w, w), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=82)
    return Response(buf.getvalue(), media_type="image/jpeg",
                    headers={"Cache-Control": "max-age=86400"})


@app.put("/api/images/{image_id}/decision")
def api_decision(image_id: int, body: DecisionBody) -> dict:
    if body.tier not in ("highlight", "full", "out", "clear"):
        raise HTTPException(400, "tier muss highlight, full, out oder clear sein")
    con = state.con()
    if body.tier == "clear":
        # Markierung loeschen: zurueck auf die Entscheidung des Modells.
        con.execute("UPDATE decision SET source='model' WHERE image_id=?", (image_id,))
    else:
        con.execute(
            """INSERT INTO decision (image_id, tier, source, rank, decided_at)
               VALUES (?, ?, 'human', ?, ?)
               ON CONFLICT(image_id) DO UPDATE SET
                 tier=excluded.tier, source='human', rank=excluded.rank,
                 decided_at=excluded.decided_at""",
            (image_id, body.tier, body.rank, score.now()))
    con.execute("UPDATE image SET seen_at=? WHERE id=? AND seen_at IS NULL",
                (score.now(), image_id))
    con.commit()
    con.close()
    return {"ok": True}


@app.put("/api/highlights/order")
def api_order(body: OrderBody) -> dict:
    con = state.con()
    for rank, image_id in enumerate(body.ids, start=1):
        con.execute("UPDATE decision SET rank=?, source='human' WHERE image_id=?",
                    (rank, image_id))
    con.commit()
    con.close()
    return {"ok": True}


@app.post("/api/export")
def api_export(body: ExportBody) -> dict:
    con = state.con()
    result = export.run(state.shoot, con, dry_run=body.dry_run)
    payload = result.as_dict()
    payload["dry_run"] = body.dry_run
    if body.list:
        payload["names"] = export.name_list(con)
    con.close()
    return payload


# ------------------------------------------------------------------ Jobs

# Zeitklammer und Hamming-Abstand kommen aus der UI. Grenzen, damit ein
# vertippter Wert nicht das ganze Shooting in einen Cluster wirft.
CLUSTER_LIMITS = {"max_seconds": (float, 0.0, 60.0), "max_hamming": (int, 1, 32)}


def apply_cluster_params(params: dict) -> None:
    """Gilt fuer diese Sitzung. Dauerhaft: <shoot>/fotocull.toml."""
    for key, (cast, low, high) in CLUSTER_LIMITS.items():
        if params.get(key) is None:
            continue
        try:
            value = cast(params[key])
        except (TypeError, ValueError):
            raise HTTPException(400, f"{key}: keine Zahl") from None
        state.cfg["cluster"][key] = min(high, max(low, value))


def _run_job(job: Job, params: dict) -> None:
    shoot = state.shoot
    cfg = state.cfg
    con = db.connect(shoot)
    try:
        if job.stage == "scan":
            total, notes = index.run(shoot, con, cfg, job.progress)
            job.notes += [f"{n.rel_path}: {n.reason}" for n in notes]
            measured, tnotes = technical.run(shoot, con, cfg, job.progress)
            job.notes += tnotes
            images, groups = cluster.run(con, cfg)
            job.result = {"indexed": total, "measured": measured,
                          "images": images, "clusters": groups}
        elif job.stage == "cluster":
            images, groups = cluster.run(con, cfg)
            job.result = {"images": images, "clusters": groups}
        elif job.stage == "score":
            job.result = score.run(shoot, con, cfg, params.get("backend"), job.progress)
        elif job.stage == "collect":
            job.result = score.collect_batch(shoot, con, cfg, int(params["run_id"]))
        elif job.stage == "select":
            job.result = select.run(shoot, con, cfg,
                                    int(params.get("highlights", 30)),
                                    int(params.get("full", 550)),
                                    params.get("backend"))
        else:
            raise ValueError(f"Unbekannte Stufe: {job.stage}")
        job.state = "fertig"
    except KeyboardInterrupt:
        job.state = "abgebrochen"
    except Exception as exc:                    # noqa: BLE001 - landet in der UI
        job.state = "fehler"
        job.error = f"{type(exc).__name__}: {exc}"
    finally:
        con.close()
        job.emit()


@app.post("/api/jobs")
def api_job(body: JobBody) -> dict:
    if state.shoot is None:
        raise HTTPException(400, "Kein Shooting geoeffnet")
    if body.stage in ("scan", "cluster"):
        apply_cluster_params(body.params)
    with state.lock:
        job = Job(id=state.next_job, stage=body.stage)
        state.jobs[job.id] = job
        state.next_job += 1
    threading.Thread(target=_run_job, args=(job, body.params), daemon=True).start()
    return {"id": job.id, "stage": job.stage}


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


@app.get("/")
def api_root() -> FileResponse:
    return FileResponse(STATIC / "index.html")


def serve(shoot: Path | None, port: int, open_browser: bool = False) -> None:
    import uvicorn

    if shoot:
        state.shoot = shoot.resolve()
        state.cfg = config.load(state.shoot)
        db.connect(state.shoot).close()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
