"""Stufe 1 - Technik. Alles auf dem Preview, kein ARW-Zugriff."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np
from PIL import Image

from .db import cache_dir

_DCT: dict[int, np.ndarray] = {}


def _dct_matrix(n: int) -> np.ndarray:
    """DCT-II-Matrix. Zwei Matrixmultiplikationen statt einer scipy-Abhaengigkeit."""
    if n not in _DCT:
        k = np.arange(n).reshape(-1, 1)
        x = np.arange(n).reshape(1, -1)
        m = np.cos(np.pi * (2 * x + 1) * k / (2 * n))
        m[0] *= np.sqrt(1 / 2)
        _DCT[n] = m * np.sqrt(2 / n)
    return _DCT[n]


def phash(gray: np.ndarray, size: int = 8, sample: int = 32) -> str:
    """64-Bit-pHash: 32x32 verkleinern, DCT, linke obere 8x8 ohne DC gegen den Median."""
    small = np.asarray(
        Image.fromarray(gray).resize((sample, sample), Image.Resampling.BILINEAR),
        dtype=np.float64,
    )
    m = _dct_matrix(sample)
    coeff = m @ small @ m.T
    block = coeff[:size, :size].flatten()
    median = np.median(block[1:])          # DC-Anteil traegt nur die Helligkeit
    bits = (block > median).astype(np.uint8)
    bits[0] = 0
    return f"{int(''.join(map(str, bits)), 2):016x}"


def hamming(a: str, b: str) -> int:
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def laplacian_variance(gray: np.ndarray) -> float:
    """Varianz des Laplacian. Der 4er-Stern als Slicing, das ist die ganze Faltung."""
    g = gray.astype(np.float64)
    lap = (
        -4 * g[1:-1, 1:-1]
        + g[:-2, 1:-1] + g[2:, 1:-1] + g[1:-1, :-2] + g[1:-1, 2:]
    )
    return float(lap.var()) if lap.size else 0.0


VERDIKT = {"ok": "in Ordnung", "soft": "unscharf", "dark": "zu dunkel",
           "eyes": "Augen zu", "noface": "kein Gesicht", "nopreview": "kein Preview"}


def labels_of(row: dict, cfg: dict) -> dict[str, str]:
    """Die Messwerte in Worten, aus denselben Schwellen wie ``verdict_of``.
    Die Rohzahl sagt niemandem, ob 1834 gut ist."""
    t = cfg["technical"]
    sharp, exposure = row.get("sharpness"), row.get("exposure")
    clipping, faces = row.get("clipping") or 0.0, row.get("face_count")
    quality = row.get("face_quality")
    out: dict[str, str] = {}
    if sharp is not None:
        out["sharpness"] = ("unscharf" if sharp < t["sharpness_soft"]
                            else "leicht weich" if sharp < 2 * t["sharpness_soft"]
                            else "scharf")
    if exposure is not None:
        out["exposure"] = ("zu dunkel" if exposure < t["exposure_dark"]
                           else "zu hell" if exposure > t["exposure_bright"]
                           else "ausgefressene Lichter" if clipping > t["clipping_max"]
                           else "ausgewogen")
    if faces is not None:
        out["eyes"] = ("kein Gesicht" if not faces
                       else "zu oder unscharf" if (quality or 0) < t["face_quality_eyes"]
                       else "offen")
    return out


@dataclass
class Faces:
    count: int
    quality: float | None
    boxes: list[tuple[int, int, int, int]]


def detect_faces(image: Image.Image) -> Faces:
    """Apple Vision ueber pyobjc. Fehlt es, gibt es eben keine Gesichter -
    die Messung laeuft dann global weiter, statt auszufallen."""
    try:
        import Quartz
        import Vision
        from Foundation import NSData
    except ImportError:
        return Faces(0, None, [])

    import io

    buf = io.BytesIO()
    image.convert("RGB").save(buf, format="JPEG", quality=90)
    data = NSData.dataWithBytes_length_(buf.getvalue(), len(buf.getvalue()))
    handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data, None)

    rects = Vision.VNDetectFaceRectanglesRequest.alloc().init()
    quality = Vision.VNDetectFaceCaptureQualityRequest.alloc().init()
    ok, _err = handler.performRequests_error_([rects, quality], None)
    if not ok:
        return Faces(0, None, [])

    w, h = image.size
    boxes: list[tuple[int, int, int, int]] = []
    for obs in rects.results() or []:
        box = obs.boundingBox()
        # Vision rechnet normiert mit Ursprung unten links.
        x = int(box.origin.x * w)
        y = int((1.0 - box.origin.y - box.size.height) * h)
        boxes.append((x, y, max(1, int(box.size.width * w)), max(1, int(box.size.height * h))))

    best = None
    for obs in quality.results() or []:
        value = obs.faceCaptureQuality()
        if value is not None:
            best = value if best is None else max(best, float(value))
    return Faces(len(boxes), float(best) if best is not None else None, boxes)


def verdict_of(sharp: float, exposure: float, clipping: float,
               faces: Faces, cfg: dict) -> str:
    """Eine Ampel, kein Urteil: ein Bild fliegt hier nicht raus, es startet
    in Stufe 3 mit Nachteil (Design, Stufe 1)."""
    t = cfg["technical"]
    if sharp < t["sharpness_soft"]:
        return "soft"
    if exposure < t["exposure_dark"] or exposure > t["exposure_bright"]:
        return "dark"
    if clipping > t["clipping_max"]:
        return "dark"
    # In der Landschaft ist ein fehlendes Gesicht kein Hinweis.
    if faces.count == 0 and (cfg.get("shoot") or {}).get("genre") != "landschaft":
        return "noface"
    if faces.count and faces.quality is not None and faces.quality < t["face_quality_eyes"]:
        return "eyes"
    return "ok"


def measure(path: Path, cfg: dict) -> dict:
    image = Image.open(path)
    image.load()
    gray_img = image.convert("L")
    gray = np.asarray(gray_img, dtype=np.uint8)

    faces = detect_faces(image) if cfg["technical"]["faces"] else Faces(0, None, [])
    if faces.boxes:
        # Ein Portrait mit unscharfem Hintergrund ist scharf. Global gemessen
        # sagt die Varianz das Gegenteil, also nur auf den Gesichtern messen.
        values = []
        for x, y, w, h in faces.boxes:
            crop = gray[max(0, y):y + h, max(0, x):x + w]
            if crop.size > 64:
                values.append(laplacian_variance(crop))
        sharp = max(values) if values else laplacian_variance(gray)
    else:
        sharp = laplacian_variance(gray)

    exposure = float(np.median(gray)) / 255.0
    clipping = float(((gray <= 2) | (gray >= 253)).mean())
    return {
        "sharpness": sharp,
        "exposure": exposure,
        "clipping": clipping,
        "face_count": faces.count,
        "face_quality": faces.quality,
        "phash": phash(gray),
        "verdict": verdict_of(sharp, exposure, clipping, faces, cfg),
    }


def run(shoot: Path, con: sqlite3.Connection, cfg: dict,
        progress: Callable[[int, int, str], None] | None = None) -> tuple[int, list[str]]:
    cache = cache_dir(shoot)
    rows = con.execute(
        """SELECT i.id, i.filename, i.preview_sha1 FROM image i
           LEFT JOIN technical t ON t.image_id = i.id
           WHERE i.preview_sha1 IS NOT NULL AND t.image_id IS NULL"""
    ).fetchall()

    notes: list[str] = []
    for done, row in enumerate(rows, start=1):
        path = cache / f"{row['preview_sha1']}.jpg"
        try:
            values = measure(path, cfg)
        except (OSError, ValueError) as exc:
            notes.append(f"{row['filename']}: {exc}")
            continue
        values["image_id"] = row["id"]
        con.execute(
            """INSERT INTO technical (image_id, sharpness, exposure, clipping, face_count,
                                      face_quality, phash, verdict)
               VALUES (:image_id, :sharpness, :exposure, :clipping, :face_count,
                       :face_quality, :phash, :verdict)
               ON CONFLICT(image_id) DO UPDATE SET
                 sharpness=excluded.sharpness, exposure=excluded.exposure,
                 clipping=excluded.clipping, face_count=excluded.face_count,
                 face_quality=excluded.face_quality, phash=excluded.phash,
                 verdict=excluded.verdict""",
            values,
        )
        if progress:
            progress(done, len(rows), row["filename"])
    # Bilder ohne Preview verschwinden nicht, sie bekommen ihren Vermerk.
    con.execute(
        """INSERT INTO technical (image_id, verdict) SELECT i.id, 'nopreview' FROM image i
           LEFT JOIN technical t ON t.image_id = i.id
           WHERE i.preview_sha1 IS NULL AND t.image_id IS NULL"""
    )
    con.commit()
    return len(rows), notes
