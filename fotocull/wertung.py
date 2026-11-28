"""Wertung der Arbeitsweise aus den Messgroessen der Stufe 1b.

Die Modelle haben verschiedene Skalen (Aesthetik 1..10, Qualitaet 1..5,
Laplacian-Varianz offen nach oben), und ein dunkles Kirchenshooting soll nicht
gegen eine Sommerwiese verlieren. Darum wird jede Messgroesse *innerhalb des
Shootings* auf 0..1 gerankt (Perzentilrang), bevor gewichtet wird. Das Ergebnis
haengt nur von der Reihenfolge der Werte ab, nicht von ihrer Skala.

Fehlt eine Groesse fuer ein Bild (Landschaft hat keine Augen, ein Portrait
ohne Gesicht keine Augenschaerfe), faellt ihr Gewicht weg und die uebrigen
werden auf 1 umgelegt, statt dass das Bild mit 0 bestraft wird.
"""

from __future__ import annotations

import sqlite3

from . import technical

GENRES = ("hochzeit", "portrait", "landschaft")
DEFAULT_GENRE = "hochzeit"

# Gerankt werden diese Spalten aus `measure`. Alles andere (exposure_ok) ist
# schon eine Zahl in 0..1 und geht unveraendert ein.
RANKED = ("aesthetic", "eye_sharpness", "face_iqa", "subject_sharpness", "quality",
          "composition", "contrast", "dynamic_range")
COLUMNS = ("faces", "face_ratio", "eyes_closed", "main_eyes_closed", "eye_sharpness",
           "face_iqa", "subject_sharpness", "subject_ratio", "aesthetic", "quality",
           "composition", "dynamic_range", "contrast", "min_age")


# Das Modell, ohne das es keine Wertung gibt. Dynamikumfang und Kontrast kommen
# ohne Modell und laufen immer; eine Wertung allein daraus waere Rauschen: ein
# Portrait waehlt dann nach Kontrast. Die Aesthetik traegt in allen drei
# Arbeitsweisen das groesste Gewicht und ist darum die Schwelle.
MAIN = "aesthetic"


def model_measured(con: sqlite3.Connection) -> bool:
    """Ist mindestens ein Bild von einem Messmodell (nicht nur von ``tonal``)
    gemessen? Die eine Stelle, an der `lokal` angeboten und von `auto` gewaehlt wird."""
    return con.execute(
        "SELECT 1 FROM measure WHERE passes LIKE ? LIMIT 1",
        (f'%"{MAIN}"%',)).fetchone() is not None


LOKAL_REASON = ("Die Modelle haben noch nichts gemessen (nur Dynamik und Kontrast). "
                "Erst die lokalen Modelle installieren (Einstellungen › Lokale Modelle) und messen.")


def lokal_reason(con: sqlite3.Connection) -> str | None:
    """Warum `lokal` nicht angeboten wird, fuer die Oberflaeche; ``None`` wenn es geht."""
    return None if model_measured(con) else LOKAL_REASON


def genre_of(cfg: dict) -> str:
    g = ((cfg.get("shoot") or {}).get("genre") or DEFAULT_GENRE).lower()
    return g if g in GENRES else DEFAULT_GENRE


def percentile_ranks(values: dict[int, float | None]) -> dict[int, float]:
    """Perzentilrang 0..1 je Schluessel; gleiche Werte teilen sich den mittleren
    Rang, ``None`` bekommt keinen. Ein einzelner Wert steht in der Mitte (0,5):
    ohne Vergleich weder gut noch schlecht."""
    items = sorted((v, k) for k, v in values.items() if v is not None)
    n = len(items)
    if n == 0:
        return {}
    if n == 1:
        return {items[0][1]: 0.5}
    out: dict[int, float] = {}
    i = 0
    while i < n:
        j = i
        while j + 1 < n and items[j + 1][0] == items[i][0]:
            j += 1
        mid = (i + j) / 2.0
        for _v, k in items[i:j + 1]:
            out[k] = mid / (n - 1)
        i = j + 1
    return out


def weighted(parts: dict[str, float | None], weights: dict[str, float]) -> float | None:
    """Gewichtete Summe der vorhandenen Teile, Gewichte auf 1 umgelegt.
    ``None`` ohne einen einzigen Teil: kein Messwert ist kein Wert 0."""
    present = {k: w for k, w in weights.items() if parts.get(k) is not None and w > 0}
    total = sum(present.values())
    if total <= 0:
        return None
    return sum(parts[k] * w for k, w in present.items()) / total


def exposure_ok(exposure: float | None, clipping: float | None, cfg: dict) -> float | None:
    """Wie gut die Belichtung sitzt, 0..1, aus denselben Schwellen wie die Ampel
    der Stufe 1. Innerhalb der Grenzen und ohne ausgefressene Lichter ist es 1;
    je weiter darueber hinaus, desto weniger, bei 0,15 Abstand ist es 0."""
    if exposure is None:
        return None
    t = cfg["technical"]
    off = max(0.0, t["exposure_dark"] - exposure, exposure - t["exposure_bright"])
    ok = 1.0 - min(1.0, off / 0.15)
    clip = clipping or 0.0
    if clip > t["clipping_max"]:
        ok = min(ok, 1.0 - min(1.0, (clip - t["clipping_max"]) / t["clipping_max"]))
    return ok


def load_rows(con: sqlite3.Connection) -> list[dict]:
    """Eine Zeile je gemessenem Bild: Messgroessen plus Belichtung aus Stufe 1."""
    cols = ", ".join(f"m.{c}" for c in COLUMNS)
    return [dict(r) for r in con.execute(
        f"""SELECT m.image_id AS id, {cols}, t.exposure, t.clipping
            FROM measure m LEFT JOIN technical t ON t.image_id = m.image_id
            ORDER BY m.image_id""")]


def parts_of(rows: list[dict], cfg: dict) -> dict[int, dict[str, float | None]]:
    """Alle Teile je Bild auf 0..1: die Messgroessen als Perzentilrang."""
    parts: dict[int, dict[str, float | None]] = {r["id"]: {} for r in rows}
    for col in RANKED:
        ranks = percentile_ranks({r["id"]: r.get(col) for r in rows})
        for r in rows:
            parts[r["id"]][col] = ranks.get(r["id"])
    for r in rows:
        parts[r["id"]]["exposure_ok"] = exposure_ok(r.get("exposure"), r.get("clipping"), cfg)
    return parts


def weights_of(genre: str, cfg: dict) -> dict[str, float]:
    """Die Gewichte, mit denen ``measure.score`` gerechnet wird. Bei der Hochzeit
    ist das die ``messung``; ihre drei LLM-Anteile kommen erst in Stufe 4."""
    g = cfg["genre"][genre]
    return dict(g["messung"] if genre == "hochzeit" else g["weights"])


def scores(rows: list[dict], genre: str, cfg: dict) -> dict[int, float | None]:
    w = weights_of(genre, cfg)
    # Ohne Aesthetik keine Wertung: sonst wuerden Bilder allein nach Kontrast
    # oder Belichtung gewertet, solange die Modelle fehlen.
    return {i: (weighted(p, w) if p.get(MAIN) is not None else None)
            for i, p in parts_of(rows, cfg).items()}


def run(con: sqlite3.Connection, cfg: dict) -> int:
    """Wertung aller gemessenen Bilder in ``measure.score`` schreiben. Billig und
    idempotent; laeuft nach jeder Messung und vor jeder Stufe, die sie liest, denn
    der Rang aendert sich mit jedem Bild, das dazukommt."""
    genre = genre_of(cfg)
    rows = load_rows(con)
    result = scores(rows, genre, cfg)
    con.executemany("UPDATE measure SET score = ?, score_genre = ? WHERE image_id = ?",
                    [(s, genre, i) for i, s in result.items()])
    con.commit()
    return len(rows)


def eyes_closed(faces: int | None, closed: int | None, main_closed: int | None) -> bool:
    """Augen zu beim groessten Gesicht, oder bei mehr als einem Drittel einer Gruppe."""
    if main_closed:
        return True
    return bool(faces and faces >= 2 and (closed or 0) / faces > 1 / 3)


def apply_verdicts(con: sqlite3.Connection, cfg: dict) -> int:
    """Die Ampel der Stufe 1 neu aus ihren Zahlen rechnen und die Messung
    daruebergelegen: geschlossene Augen setzen 'eyes', und InsightFace sieht
    Gesichter, auch wo Apple Vision nicht laeuft ('noface' waere dann ueberall).
    Landschaft kennt kein 'noface'. Gerechnet statt ueberschrieben, damit ein
    zweiter Lauf mit anderer Arbeitsweise nicht den Stand des ersten erbt."""
    genre = genre_of(cfg)
    cfg = {**cfg, "shoot": {**(cfg.get("shoot") or {}), "genre": genre}}
    changed = 0
    for r in con.execute(
            """SELECT t.image_id, t.sharpness, t.exposure, t.clipping, t.face_count,
                      t.face_quality, t.verdict, m.faces, m.eyes_closed, m.main_eyes_closed
               FROM technical t LEFT JOIN measure m ON m.image_id = t.image_id
               WHERE t.sharpness IS NOT NULL AND t.exposure IS NOT NULL
                 AND t.clipping IS NOT NULL""").fetchall():
        seen = r["faces"] if r["faces"] is not None else r["face_count"]
        verdict = technical.verdict_of(
            r["sharpness"], r["exposure"], r["clipping"],
            technical.Faces(seen or 0, r["face_quality"], []), cfg)
        if (verdict in ("ok", "noface", "eyes") and genre != "landschaft"
                and eyes_closed(r["faces"], r["eyes_closed"], r["main_eyes_closed"])):
            verdict = "eyes"
        if verdict != r["verdict"]:
            con.execute("UPDATE technical SET verdict = ? WHERE image_id = ?",
                        (verdict, r["image_id"]))
            changed += 1
    con.commit()
    return changed


def refresh(con: sqlite3.Connection, cfg: dict) -> None:
    """Wertung und Ampel auf den Stand der Arbeitsweise bringen. Ohne Messung
    gibt es nichts zu tun, und aeltere Shootings bleiben, wie sie waren."""
    if con.execute("SELECT 1 FROM measure LIMIT 1").fetchone() is None:
        return
    run(con, cfg)
    apply_verdicts(con, cfg)
