"""SQLite-Zustand, der mit dem Shooting wandert (Design, Abschnitt 5)."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS image (
  id            INTEGER PRIMARY KEY,
  rel_path      TEXT NOT NULL UNIQUE,
  filename      TEXT NOT NULL,
  phase         TEXT,
  captured_at   TEXT,
  camera_serial TEXT,
  preview_sha1  TEXT,
  width         INTEGER,
  height        INTEGER,
  orientation   INTEGER,
  seen_at       TEXT
);

CREATE TABLE IF NOT EXISTS technical (
  image_id      INTEGER PRIMARY KEY REFERENCES image(id),
  sharpness     REAL,
  exposure      REAL,
  clipping      REAL,
  face_count    INTEGER,
  face_quality  REAL,
  phash         TEXT,
  verdict       TEXT
);

CREATE TABLE IF NOT EXISTS cluster (
  id             INTEGER PRIMARY KEY,
  representative INTEGER REFERENCES image(id)
);

CREATE TABLE IF NOT EXISTS cluster_member (
  cluster_id    INTEGER REFERENCES cluster(id),
  image_id      INTEGER REFERENCES image(id),
  PRIMARY KEY (cluster_id, image_id)
);

CREATE TABLE IF NOT EXISTS score (
  image_id      INTEGER PRIMARY KEY REFERENCES image(id),
  model         TEXT,
  emotion       INTEGER,
  moment        INTEGER,
  composition   INTEGER,
  tags          TEXT,
  reason        TEXT,
  scored_at     TEXT
);

CREATE TABLE IF NOT EXISTS decision (
  image_id      INTEGER PRIMARY KEY REFERENCES image(id),
  tier          TEXT,
  source        TEXT,
  rank          INTEGER,
  decided_at    TEXT
);

-- Laeufe, die Geld oder Zeit kosten: fuer `status` und fuer das Wiedereinsammeln
-- eines Batches nach einem Neustart (UI-Flow, offener Punkt 5).
CREATE TABLE IF NOT EXISTS run (
  id            INTEGER PRIMARY KEY,
  stage         TEXT NOT NULL,
  backend       TEXT,
  model         TEXT,
  external_id   TEXT,
  state         TEXT,
  items         INTEGER,
  done          INTEGER DEFAULT 0,
  input_tokens  INTEGER DEFAULT 0,
  output_tokens INTEGER DEFAULT 0,
  cost_usd      REAL DEFAULT 0,
  note          TEXT,
  started_at    TEXT,
  ended_at      TEXT
);

CREATE INDEX IF NOT EXISTS image_phase ON image(phase);
CREATE INDEX IF NOT EXISTS image_captured ON image(captured_at);
CREATE INDEX IF NOT EXISTS cluster_member_image ON cluster_member(image_id);
"""


def shoot_id(shoot: Path) -> str:
    """Hash des absoluten Shooting-Pfads, benennt das Preview-Verzeichnis."""
    return hashlib.sha1(str(shoot.resolve()).encode("utf-8")).hexdigest()[:16]


def db_path(shoot: Path) -> Path:
    return shoot / ".fotocull" / "index.sqlite"


def cache_dir(shoot: Path) -> Path:
    return Path.home() / "Library" / "Caches" / "fotocull" / shoot_id(shoot)


def connect(shoot: Path, create: bool = True) -> sqlite3.Connection:
    path = db_path(shoot)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    elif not path.exists():
        raise FileNotFoundError(f"Kein Index in {shoot} — erst `fotocull scan` laufen lassen")
    con = sqlite3.connect(path, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    if create:
        con.executescript(SCHEMA)
        _migrate(con)
        con.commit()
    return con


def _migrate(con: sqlite3.Connection) -> None:
    """Spalten, die spaeter dazugekommen sind, in alte Indizes nachziehen."""
    have = {r["name"] for r in con.execute("PRAGMA table_info(image)")}
    if "orientation" not in have:
        con.execute("ALTER TABLE image ADD COLUMN orientation INTEGER")
