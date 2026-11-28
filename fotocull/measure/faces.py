"""Gesichter, Alter, geschlossene Augen, Augenschaerfe: InsightFace buffalo_l, ohne das Paket.

Augen-Seitenverhaeltnis (EAR) und Augen-ROI sind aus Facets ``analyzers/face.py``
uebernommen (MIT, Copyright (c) 2026 Nicolas Coevoet, https://github.com/ncoevoet/facet).
Detektor, Landmarks und Alter laufen ueber ``_insightface.py``. Weggelassen:
Embeddings fuer Personen (keine Identifikation), Thumbnails, Blendshapes, Laecheln.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from ..technical import laplacian_variance
from .base import Pass, open_rgb
from .device import Device

# Namen und Reihenfolge der 106 Landmarks von InsightFace:
# [aussen, innen, oben, oben2, unten, unten2] je Auge.
LEFT_EYE = (35, 39, 37, 38, 41, 40)
RIGHT_EYE = (89, 93, 91, 92, 95, 94)
EAR_CLOSED_BELOW = 0.21          # Facets "ausgewogen"; 0,16 waere streng, 0,25 empfindlich
MIN_CONFIDENCE = 0.7
MIN_FACE_PX = 30

URL = "https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_l.zip"
# Die Pruefsumme der Release-Datei buffalo_l.zip (288 621 354 Bytes), berechnet aus der
# frisch von URL geladenen Datei und gegen eine zuvor von insightface geholte
# verglichen: beide gleich.
SHA256 = "80ffe37d8a5940d59a7384c201a2a38d4741f2f3c51eef46ebb28218a7b0ca2f"
FILES = ("det_10g.onnx", "2d106det.onnx", "genderage.onnx")


def _ear(lm: np.ndarray, idx: tuple[int, ...]) -> float:
    v1 = np.linalg.norm(lm[idx[2]] - lm[idx[4]])
    v2 = np.linalg.norm(lm[idx[3]] - lm[idx[5]])
    h = np.linalg.norm(lm[idx[0]] - lm[idx[1]])
    return float((v1 + v2) / (2.0 * h)) if h > 0 else 0.3


def _eye_width(lm: np.ndarray, idx: tuple[int, ...]) -> float:
    return float(np.linalg.norm(lm[idx[0]] - lm[idx[1]]))


def eyes_closed(lm: np.ndarray, threshold: float = EAR_CLOSED_BELOW) -> bool:
    """Augen zu, wenn das mittlere EAR unter der Schwelle liegt.

    Ein stark gedrehter Kopf verkuerzt ein Auge so, dass das EAR nichts mehr
    aussagt. Dann ist die ehrliche Antwort "nicht zu", nicht "vielleicht".
    Erkannt wird das an den Augenbreiten (eine unter 45 % der anderen).
    """
    lm = np.asarray(lm, dtype=np.float32)
    if lm.shape[0] < 96:
        return False
    lw, rw = _eye_width(lm, LEFT_EYE), _eye_width(lm, RIGHT_EYE)
    if lw > 0 and rw > 0 and min(lw, rw) / max(lw, rw) < 0.45:
        return False
    return (_ear(lm, LEFT_EYE) + _ear(lm, RIGHT_EYE)) / 2.0 < threshold


def eye_sharpness(gray: np.ndarray, lm: np.ndarray) -> float | None:
    """Laplacian-Varianz in einem Fenster um jedes Auge, durch die mittlere
    Helligkeit geteilt (dunkle Augen sind nicht unscharf), das schaerfere Auge zaehlt."""
    lm = np.asarray(lm, dtype=np.float32)
    if lm.shape[0] < 96:
        return None
    h, w = gray.shape
    l_eye, r_eye = lm[38], lm[92]
    offset = int(np.linalg.norm(l_eye - r_eye) * 0.15)
    values = []
    for ex, ey in (l_eye, r_eye):
        roi = gray[max(0, int(ey) - offset):min(h, int(ey) + offset),
                   max(0, int(ex) - offset):min(w, int(ex) + offset)]
        if roi.size > 16:
            values.append(laplacian_variance(roi) / (float(roi.mean()) + 1.0))
    return max(values) if values else None


class Faces(Pass):
    name = "faces"
    licence = "nur nicht-kommerziell (InsightFace-Gewichte)"
    model_id = "buffalo_l-onnx-3"             # -3: ohne das Paket insightface, mit Alter
    source = "InsightFace buffalo_l: SCRFD, 106 Landmarks, Alter (ONNX Runtime, CPU)"
    size = "rund 290 MB"
    size_mb = 290
    columns = ("faces", "face_ratio", "eyes_closed", "main_eyes_closed", "eye_sharpness",
               "min_age")
    packages = (("onnxruntime", "onnxruntime"), ("cv2", "opencv-python-headless"))
    batch = 1                        # ein Bild je Aufruf

    def __init__(self, models_dir: Path | None = None, options: dict | None = None):
        super().__init__(models_dir, options)
        self.det = self.lmk = self.age = None

    @property
    def folder(self) -> Path:
        # Frueher legte das Paket insightface sie unter insightface/models/buffalo_l ab;
        # wer die Dateien dort hat, braucht sie nicht noch einmal.
        for sub in (("insightface", "buffalo_l"), ("insightface", "models", "buffalo_l")):
            d = self.models_dir.joinpath(*sub)
            if all((d / f).is_file() for f in FILES):
                return d
        return self.models_dir / "insightface" / "buffalo_l"

    def cached(self) -> bool:
        return all((self.folder / f).is_file() for f in FILES)

    def _fetch(self) -> None:
        """buffalo_l.zip laden (feste SHA-256), die drei benoetigten Dateien auspacken,
        das Archiv wieder loeschen."""
        import zipfile

        from . import weights

        dest = self.models_dir / "insightface" / "buffalo_l"
        zpath = self.models_dir / "insightface" / "buffalo_l.zip"
        weights.download(URL, zpath, SHA256)
        try:
            with zipfile.ZipFile(zpath) as z:
                for name in FILES:
                    dest.mkdir(parents=True, exist_ok=True)
                    (dest / name).write_bytes(z.read(name))
        finally:
            zpath.unlink(missing_ok=True)

    def load(self, device: Device) -> None:
        if not self.cached():
            if self._offline:
                raise RuntimeError("Gewichte fehlen oder sind beschaedigt: buffalo_l "
                                   "(Installation der Modelle wiederholen)")
            self._fetch()
        from ._insightface import GenderAge, Landmarks, Scrfd     # braucht cv2

        # CUDA, wenn da, sonst CPU. CoreML kommt nicht in Frage: Sitzungen fuer den
        # dynamischen Detektor damit zu bauen ist verschwendet und riskant.
        cuda = "CUDAExecutionProvider" in device.onnx
        providers = ["CUDAExecutionProvider", "CPUExecutionProvider"] if cuda \
            else ["CPUExecutionProvider"]
        d = self.folder
        self.det = Scrfd(d / "det_10g.onnx", providers)
        self.lmk = Landmarks(d / "2d106det.onnx", providers)
        self.age = GenderAge(d / "genderage.onnx", providers)

    def faces_in(self, bgr: np.ndarray) -> list[dict]:
        """Erkannte Gesichter (Wert >= 0,7, Kante >= 30 px), groesstes zuerst, mit
        Landmarks und Alter."""
        out = []
        for x1, y1, x2, y2, score in self.det.detect(bgr):
            if float(score) < MIN_CONFIDENCE or min(x2 - x1, y2 - y1) < MIN_FACE_PX:
                continue
            bbox = [x1, y1, x2, y2]
            out.append({"bbox": bbox, "score": float(score),
                        "area": max(0.0, x2 - x1) * max(0.0, y2 - y1),
                        "landmarks": self.lmk.get(bgr, bbox),
                        "age": self.age.get(bgr, bbox)[1]})
        out.sort(key=lambda f: -f["area"])
        return out

    def run(self, images: list[Path]) -> list[dict | None]:
        import cv2

        out: list[dict | None] = []
        for path in images:
            rgb = np.asarray(open_rgb(path))
            bgr = np.ascontiguousarray(rgb[:, :, ::-1])
            h, w = bgr.shape[:2]
            found = self.faces_in(bgr)
            if not found:
                out.append({"faces": 0, "face_ratio": 0.0, "eyes_closed": 0,
                            "main_eyes_closed": 0, "eye_sharpness": None, "min_age": None})
                continue
            main = found[0]
            gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
            out.append({
                "faces": len(found),
                "face_ratio": min(1.0, main["area"] / float(w * h)),
                "eyes_closed": sum(1 for f in found if eyes_closed(f["landmarks"])),
                # Das groesste Gesicht entscheidet beim Portrait.
                "main_eyes_closed": int(eyes_closed(main["landmarks"])),
                "eye_sharpness": eye_sharpness(gray, main["landmarks"]),
                # Das juengste Gesicht entscheidet ueber Minderjaehrige.
                "min_age": min(f["age"] for f in found),
            })
        return out

    def unload(self) -> None:
        self.det = self.lmk = self.age = None
