"""SQLite-Zustand, gebuendelt unter ``~/.fotocull`` (Design, Abschnitt 5).

Frueher lag der Index als ``<shoot>/.fotocull/index.sqlite`` im Shooting-Ordner.
Das ist gescheitert, sobald der Ordner auf einem Netzlaufwerk liegt: macOS
verweigert Prozessen ohne die Freigabe fuer Netzwerkbaende jeden Zugriff, und
dann war nicht nur das Bild unerreichbar, sondern auch alles, was fotocull
darueber schon wusste. Jetzt liegt der Zustand im Heimatverzeichnis, benannt
nach dem Hash des Shooting-Pfads. Preis dafuer: wer den Ordner verschiebt,
verliert die Zuordnung. Deshalb steht der Pfad in ``shoot.txt`` daneben.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import sqlite3
from pathlib import Path

STATE = Path.home() / ".fotocull"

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
  role          TEXT,
  tags          TEXT,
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
    """Hash des absoluten Shooting-Pfads, benennt das Zustandsverzeichnis."""
    return hashlib.sha1(str(shoot.resolve()).encode("utf-8")).hexdigest()[:16]


def state_dir(shoot: Path) -> Path:
    return STATE / shoot_id(shoot)


def db_path(shoot: Path) -> Path:
    return state_dir(shoot) / "index.sqlite"


def cache_dir(shoot: Path) -> Path:
    return state_dir(shoot) / "previews"


def relocate(shoot: Path) -> None:
    """Alten Zustand einmalig einsammeln: Index aus dem Shooting-Ordner,
    Previews aus dem Cache-Verzeichnis. Laeuft ins Leere, wenn beides schon
    umgezogen ist oder der Shooting-Ordner gerade nicht lesbar ist."""
    ziel = state_dir(shoot)
    alt_index = shoot / ".fotocull"
    try:
        umziehen = (alt_index / "index.sqlite").is_file() and not db_path(shoot).exists()
    except OSError:                      # Netzlaufwerk nicht erreichbar
        umziehen = False
    if umziehen:
        ziel.mkdir(parents=True, exist_ok=True)
        # -wal und -shm gehoeren dazu: ohne sie fehlen die letzten Schreibvorgaenge.
        for datei in sorted(alt_index.glob("index.sqlite*")):
            shutil.move(str(datei), ziel / datei.name)

    alt_cache = Path.home() / "Library" / "Caches" / "fotocull" / shoot_id(shoot)
    if alt_cache.is_dir() and not cache_dir(shoot).exists():
        ziel.mkdir(parents=True, exist_ok=True)
        shutil.move(str(alt_cache), cache_dir(shoot))



def _lies(pfad: Path) -> tuple[list[str], int]:
    """rel_paths und Bewertungszahl aus einem fremden Index, nur lesend."""
    con = sqlite3.connect(f"file:{pfad}?mode=ro", uri=True)
    try:
        rels = [r[0] for r in con.execute("SELECT rel_path FROM image ORDER BY id")]
        scored = con.execute("SELECT COUNT(*) FROM score").fetchone()[0]
    finally:
        con.close()
    return rels, scored


def orphans() -> list[dict]:
    """Zustaende, deren Shooting-Ordner nicht mehr da ist.

    "Nicht mehr da" heisst auch "gerade nicht eingebunden" - ein Ordner auf
    einem abgemeldeten Netzlaufwerk sieht genauso aus wie ein verschobener.
    Deshalb ist das hier nur eine Vorauswahl; welcher Zustand wirklich passt,
    entscheidet ``match`` am Dateibestand.
    """
    out = []
    if not STATE.is_dir():
        return out
    for ordner in sorted(STATE.iterdir()):
        index = ordner / "index.sqlite"
        if not index.is_file():
            continue
        marke = ordner / "shoot.txt"
        alt = marke.read_text("utf-8").strip() if marke.is_file() else ""
        if alt and Path(alt).is_dir():
            continue
        try:
            rels, scored = _lies(index)
        except sqlite3.Error:
            continue
        out.append({"id": ordner.name, "shoot": alt, "images": len(rels),
                    "scored": scored, "rels": rels})
    return out


def match(shoot: Path, probe: int = 25) -> list[dict]:
    """Verwaiste Zustaende, die zu diesem Ordner gehoeren koennten.

    Der Abgleich laeuft ueber die Dateien, nicht ueber den Namen: aus dem alten
    Index werden gleichmaessig verteilte ``rel_path`` gezogen und unter dem
    neuen Ordner gesucht. Ein umbenannter Ordner mit denselben ARWs trifft
    damit voll, ein fremdes Shooting mit gleichem Namen gar nicht.
    """
    gefunden = []
    for kandidat in orphans():
        rels = kandidat.pop("rels")
        if not rels:
            continue
        schritt = max(1, len(rels) // probe)
        stichprobe = rels[::schritt][:probe]
        treffer = sum(1 for rel in stichprobe if (shoot / rel).exists())
        if treffer * 2 <= len(stichprobe):       # weniger als die Haelfte: kein Kandidat
            continue
        gefunden.append({**kandidat, "hits": treffer, "probed": len(stichprobe)})
    gefunden.sort(key=lambda k: (k["hits"] / k["probed"], k["images"]), reverse=True)
    return gefunden


def adopt(shoot: Path, quelle: str) -> str:
    """Einen verwaisten Zustand auf ``shoot`` umhaengen. Gibt den alten Pfad
    zurueck. Die Previews wandern mit, sie liegen im selben Ordner."""
    if not re.fullmatch(r"[0-9a-f]{16}", quelle):
        raise ValueError(f"Keine Zustands-Kennung: {quelle!r}")
    alt = STATE / quelle
    if not (alt / "index.sqlite").is_file():
        raise ValueError(f"Kein Index unter {alt}")
    ziel = state_dir(shoot)
    if ziel.exists():
        raise ValueError(f"{shoot} hat schon einen Zustand - erst den entfernen")
    marke = alt / "shoot.txt"
    voriger = marke.read_text("utf-8").strip() if marke.is_file() else ""
    alt.rename(ziel)
    (ziel / "shoot.txt").write_text(f"{shoot}\n", "utf-8")
    return voriger


def connect(shoot: Path, create: bool = True) -> sqlite3.Connection:
    relocate(shoot)
    path = db_path(shoot)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Der Ordnername ist ein Hash. Ohne diese Datei weiss niemand, wozu er gehoert.
        (path.parent / "shoot.txt").write_text(f"{shoot}\n", "utf-8")
    elif not path.exists():
        raise FileNotFoundError(
            f"Kein Index für {shoot} unter {path.parent} — erst `fotocull scan` laufen lassen"
        )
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
    have = {r["name"] for r in con.execute("PRAGMA table_info(score)")}
    if have and "role" not in have:
        # Bleibt leer, bis das Shooting neu bewertet wird - Stufe 4 liest ein
        # fehlendes Feld als 'anchor' und waehlt dann wie vor der Rollenachse.
        con.execute("ALTER TABLE score ADD COLUMN role TEXT")
