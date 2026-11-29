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
import os
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Callable

from .pathutil import path_key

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
  -- 'adobe-dng' (Preview aus dem DNG-Sidecar des Adobe DNG Converters) oder 'embedded'
  -- (der eingebettete Preview des Raws, Rueckfall ohne Converter). NULL: aelterer Index.
  preview_source TEXT,
  -- Stand des Raws, als sein DNG-Sidecar entstand: aendert er sich, wird neu gewandelt.
  raw_mtime     REAL,
  raw_size      INTEGER,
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

-- Stand der DNG-Sidecars je Raw (dng.py): was gewandelt ist, und was scheiterte, damit ein
-- Scan nicht jedes Mal von neuem versucht. Aendert sich Groesse, Zeit oder der Stand des
-- Converters (fingerprint), gilt der Eintrag nicht mehr.
CREATE TABLE IF NOT EXISTS dng_state (
  rel_path    TEXT PRIMARY KEY,
  raw_size    INTEGER,
  raw_mtime   REAL,
  fingerprint TEXT,
  state       TEXT,              -- 'ok' | 'failed'
  note        TEXT
);

CREATE TABLE IF NOT EXISTS cluster (
  id             INTEGER PRIMARY KEY,
  representative INTEGER REFERENCES image(id)
);

CREATE TABLE IF NOT EXISTS cluster_member (
  cluster_id    INTEGER REFERENCES cluster(id),
  image_id      INTEGER REFERENCES image(id),
  -- Rang in der Vorauswahl (Stufe 2.5). NULL = nicht gewaehlt oder nie gelaufen.
  pick_rank     INTEGER,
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
  -- Kinder oder Jugendliche im Bild. NULL = das Modell hat nichts gesagt.
  minors        INTEGER,
  scored_at     TEXT,
  -- Woraus die Bewertung entstand (Gesichts- und Vektormessung): aendert sie sich, ist
  -- die Bewertung veraltet (score.pending).
  basis         TEXT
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

-- Stufe 1b: Messung mit lokalen Modellen (Design 2026-11-28, Abschnitt 4).
CREATE TABLE IF NOT EXISTS measure (
  image_id          INTEGER PRIMARY KEY REFERENCES image(id),
  -- faces
  faces             INTEGER,   -- Anzahl, InsightFace. 0 ist ein Messwert, kein Fehlen
  face_ratio        REAL,      -- Flaeche des groessten Gesichts / Bildflaeche
  eyes_closed       INTEGER,   -- Gesichter mit geschlossenen Augen (EAR)
  main_eyes_closed  INTEGER,   -- 1: beim groessten Gesicht sind die Augen zu
  min_age           INTEGER,   -- Alter des juengsten erkannten Gesichts (genderage)
  eye_sharpness     REAL,      -- Laplacian auf den Augen des groessten Gesichts
  -- face_iqa
  face_iqa          REAL,      -- 0..1
  -- saliency
  subject_sharpness REAL,      -- Laplacian-Varianz innerhalb der Motivmaske
  subject_ratio     REAL,      -- Anteil der Maske am Bild
  -- aesthetic / quality / composition
  aesthetic         REAL,      -- 1..10 (AVA)
  quality           REAL,      -- 1..5
  composition       REAL,      -- SAMP-Net, roh 1..5
  -- vlm_tags (optional): JSON-Liste der Tags, Rolle, Minderjaehrige
  vlm_tags          TEXT,
  vlm_role          TEXT,
  vlm_minors        INTEGER,
  -- ohne Modell
  dynamic_range     REAL,      -- 0..1
  contrast          REAL,      -- 0..1
  -- welcher Durchgang gelaufen ist: JSON-Objekt Name -> Modellkennung
  passes            TEXT,
  -- Wertung der Arbeitsweise (wertung.py), 0..1, im Shooting gerankt
  score             REAL,
  score_genre       TEXT,
  -- Motiv unscharf (Fokus daneben), abgeleitet in wertung.py, nie gemessen:
  -- focus_signal ist die Kennzahl, focus_miss 1/0 ihr Urteil (NULL: nicht beurteilbar)
  focus_signal      REAL,
  focus_miss        INTEGER
);

CREATE TABLE IF NOT EXISTS embedding (
  image_id  INTEGER PRIMARY KEY REFERENCES image(id),
  model     TEXT,
  vector    BLOB               -- float16, L2-normiert
);

CREATE INDEX IF NOT EXISTS image_phase ON image(phase);
CREATE INDEX IF NOT EXISTS image_captured ON image(captured_at);
CREATE INDEX IF NOT EXISTS cluster_member_image ON cluster_member(image_id);
"""


def shoot_id(shoot: Path) -> str:
    """Hash des absoluten Shooting-Pfads, benennt das Zustandsverzeichnis (unter Windows ohne
    Beachtung der Schreibweise: ``C:\\Fotos`` und ``c:\\fotos`` sind derselbe Ordner)."""
    return hashlib.sha1(path_key(shoot).encode("utf-8")).hexdigest()[:16]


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


def known() -> list[Path]:
    """Shooting-Ordner, zu denen ein Zustand existiert - egal ob erreichbar."""
    out: list[Path] = []
    if not STATE.is_dir():
        return out
    for ordner in sorted(STATE.iterdir()):
        marke = ordner / "shoot.txt"
        if not (ordner / "index.sqlite").is_file() or not marke.is_file():
            continue
        pfad = marke.read_text("utf-8").strip()
        if pfad:
            out.append(Path(pfad))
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


BILD_SPALTEN = ("filename", "phase", "captured_at", "camera_serial",
                "preview_sha1", "width", "height", "orientation", "preview_source", "raw_mtime", "raw_size", "seen_at")


def merge(ziel: Path, quelle: Path,
          phase_of: Callable[[str], str | None] | None = None) -> dict:
    """Den Zustand eines Unter-Shootings in den Index darueber ziehen.

    Der Ueberordner sieht dieselben Dateien, nur unter einem laengeren
    ``rel_path``. Also wandern Bilder, Technik, Serien, Bewertungen und
    Entscheidungen mit vorgesetztem Ordnernamen hinueber; die Previews werden
    hart verlinkt, wo das geht. Was im Ziel schon steht, bleibt stehen - eine
    Uebernahme darf keine eigene Arbeit ueberschreiben. Der Zustand der Quelle
    bleibt unberuehrt, das Zusammenfuehren ist damit wiederholbar.
    """
    if ziel == quelle or ziel not in quelle.parents:
        raise ValueError(f"{quelle} liegt nicht unter {ziel}")
    if not db_path(quelle).is_file():
        raise ValueError(f"Kein Index für {quelle}")
    prefix = quelle.relative_to(ziel).as_posix()

    con = connect(ziel)
    src = sqlite3.connect(f"file:{db_path(quelle)}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    try:
        karte: dict[int, int] = {}
        spalten = ", ".join(BILD_SPALTEN)
        platz = ", ".join("?" * (len(BILD_SPALTEN) + 1))
        setzen = ", ".join(f"{c}=excluded.{c}" for c in BILD_SPALTEN)
        for r in src.execute("SELECT * FROM image ORDER BY id"):
            rel = f"{prefix}/{r['rel_path']}"
            werte = [rel] + [r[c] if c in r.keys() else None for c in BILD_SPALTEN]
            werte[1 + BILD_SPALTEN.index("phase")] = (
                phase_of(rel) if phase_of else prefix.split("/")[0])
            con.execute(
                f"INSERT INTO image (rel_path, {spalten}) VALUES ({platz}) "
                f"ON CONFLICT(rel_path) DO UPDATE SET {setzen}", werte)
            karte[r["id"]] = con.execute(
                "SELECT id FROM image WHERE rel_path = ?", (rel,)).fetchone()[0]

        for tabelle in ("technical", "score", "decision", "measure", "embedding"):
            namen = [c["name"] for c in src.execute(f"PRAGMA table_info({tabelle})")]
            if not namen:                    # Quelle aelter als diese Tabelle
                continue
            felder = ", ".join(namen)
            platz = ", ".join("?" * len(namen))
            for r in src.execute(f"SELECT * FROM {tabelle}"):
                bild = karte.get(r["image_id"])
                if bild is None:
                    continue
                werte = [bild if n == "image_id" else r[n] for n in namen]
                con.execute(
                    f"INSERT OR IGNORE INTO {tabelle} ({felder}) VALUES ({platz})", werte)

        # Ein Bild gehoert in genau eine Serie. Was im Ziel schon gruppiert ist,
        # bleibt, wo es ist - sonst haette es zwei.
        vergeben = {r[0] for r in con.execute("SELECT image_id FROM cluster_member")}
        serien = 0
        hat_rang = "pick_rank" in {c["name"] for c in src.execute(
            "PRAGMA table_info(cluster_member)")}
        rang_feld = "pick_rank" if hat_rang else "NULL"
        for c in src.execute("SELECT * FROM cluster ORDER BY id"):
            glieder = [(karte[m[0]], m[1]) for m in src.execute(
                f"SELECT image_id, {rang_feld} FROM cluster_member WHERE cluster_id = ?",
                (c["id"],)) if m[0] in karte]
            glieder = [g for g in glieder if g[0] not in vergeben]
            if not glieder:
                continue
            rep = karte.get(c["representative"])
            ids = [g[0] for g in glieder]
            cur = con.execute("INSERT INTO cluster (representative) VALUES (?)",
                              (rep if rep in ids else ids[0],))
            for bild, rang in glieder:
                con.execute(
                    "INSERT INTO cluster_member (cluster_id, image_id, pick_rank) VALUES (?, ?, ?)",
                    (cur.lastrowid, bild, rang))
                vergeben.add(bild)
            serien += 1

        namen = [c["name"] for c in src.execute("PRAGMA table_info(run)") if c["name"] != "id"]
        felder = ", ".join(namen)
        platz = ", ".join("?" * len(namen))
        for r in src.execute("SELECT * FROM run ORDER BY id"):
            # Zweimal uebernehmen darf die Kostenliste nicht verdoppeln.
            schon = con.execute(
                "SELECT 1 FROM run WHERE stage IS ? AND backend IS ? AND started_at IS ?",
                (r["stage"], r["backend"], r["started_at"])).fetchone()
            if schon:
                continue
            con.execute(f"INSERT INTO run ({felder}) VALUES ({platz})",
                        [r[n] for n in namen])
        con.commit()
    finally:
        src.close()
        con.close()

    previews = _previews_uebernehmen(quelle, ziel)
    return {"images": len(karte), "clusters": serien, "previews": previews}


def _previews_uebernehmen(quelle: Path, ziel: Path) -> int:
    """Hartlink statt Kopie: dieselbe Datei, zweiter Name, kein zweiter Platz.
    Ueber Dateisystemgrenzen hinweg geht das nicht, dann wird kopiert."""
    von, nach = cache_dir(quelle), cache_dir(ziel)
    if not von.is_dir():
        return 0
    nach.mkdir(parents=True, exist_ok=True)
    n = 0
    for datei in von.glob("*.jpg"):
        ziel_datei = nach / datei.name
        if ziel_datei.exists():
            continue
        try:
            os.link(datei, ziel_datei)
        except OSError:
            shutil.copy2(datei, ziel_datei)
        n += 1
    return n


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
    # Auch ein vorhandener Index (create=False) bekommt neue Tabellen und
    # Spalten: sonst scheitert `measure` oder `score` an einem Shooting, das vor
    # der Messung eingelesen wurde, mit "no such table". Ein fehlender Index
    # wurde oben schon abgewiesen, hier entsteht also kein neuer Zustand.
    con.executescript(SCHEMA)
    _migrate(con)
    con.commit()
    return con


def _migrate(con: sqlite3.Connection) -> None:
    """Spalten, die spaeter dazugekommen sind, in alte Indizes nachziehen."""
    have = {r["name"] for r in con.execute("PRAGMA table_info(image)")}
    if "orientation" not in have:
        con.execute("ALTER TABLE image ADD COLUMN orientation INTEGER")
    for col, typ in (("preview_source", "TEXT"), ("raw_mtime", "REAL"), ("raw_size", "INTEGER")):
        if col not in have:
            con.execute(f"ALTER TABLE image ADD COLUMN {col} {typ}")
    have = {r["name"] for r in con.execute("PRAGMA table_info(cluster_member)")}
    if "pick_rank" not in have:
        # Leer heisst: fuer diese Serie hat die Vorauswahl nie gelaufen. Die
        # naechsten Stufen nehmen dann den Repraesentanten, wie vorher.
        con.execute("ALTER TABLE cluster_member ADD COLUMN pick_rank INTEGER")
    have = {r["name"] for r in con.execute("PRAGMA table_info(measure)")}
    for col, typ in (("main_eyes_closed", "INTEGER"), ("min_age", "INTEGER"),
                     ("score", "REAL"), ("score_genre", "TEXT"),
                     ("vlm_tags", "TEXT"), ("vlm_role", "TEXT"), ("vlm_minors", "INTEGER"),
                     ("focus_signal", "REAL"), ("focus_miss", "INTEGER")):
        if have and col not in have:
            # Indizes aus der ersten Fassung der Messung: leer, bis Stufe 1b neu laeuft.
            con.execute(f"ALTER TABLE measure ADD COLUMN {col} {typ}")
    have = {r["name"] for r in con.execute("PRAGMA table_info(score)")}
    if have and "basis" not in have:
        con.execute("ALTER TABLE score ADD COLUMN basis TEXT")
    if have and "role" not in have:
        # Bleibt leer, bis das Shooting neu bewertet wird - Stufe 4 liest ein
        # fehlendes Feld als 'anchor' und waehlt dann wie vor der Rollenachse.
        con.execute("ALTER TABLE score ADD COLUMN role TEXT")
    if have and "minors" not in have:
        # Bleibt ebenfalls leer. Der Filter faellt fuer diese Bewertungen auf
        # den Tag 'child' zurueck, statt sie stumm durchzulassen.
        con.execute("ALTER TABLE score ADD COLUMN minors INTEGER")
