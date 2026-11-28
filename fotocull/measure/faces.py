"""Gesichter, geschlossene Augen, Augenschaerfe: InsightFace buffalo_l.

Landmarks, Augen-Seitenverhaeltnis (EAR) und Augen-ROI sind aus Facets
``analyzers/face.py`` uebernommen (MIT, Copyright (c) 2026 Nicolas Coevoet,
https://github.com/ncoevoet/facet). Weggelassen: Embeddings fuer Personen
(Design 2026-08-30, Nicht-Ziele), Thumbnails, Blendshapes, Laecheln.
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
    model_id = "insightface-buffalo_l-2"      # -2: main_eyes_closed kam dazu
    source = "InsightFace buffalo_l (Detektor + 106 Landmarks), läuft auf CPU (CUDA wo da)"
    size = "rund 280 MB"
    size_mb = 280
    columns = ("faces", "face_ratio", "eyes_closed", "main_eyes_closed", "eye_sharpness")
    packages = (("insightface", "insightface"), ("onnxruntime", "onnxruntime"),
                ("cv2", "opencv-python-headless"))
    batch = 1                        # InsightFace nimmt ein Bild je Aufruf

    def __init__(self, models_dir: Path | None = None, options: dict | None = None):
        super().__init__(models_dir, options)
        self.app = None

    @property
    def root(self) -> Path:
        return self.models_dir / "insightface"

    def cached(self) -> bool:
        folder = self.root / "models" / "buffalo_l"
        return all((folder / f).is_file() for f in ("det_10g.onnx", "2d106det.onnx"))

    def load(self, device: Device) -> None:
        from insightface.app import FaceAnalysis

        self.root.mkdir(parents=True, exist_ok=True)
        # Wie Facet: CUDA, wenn da, sonst CPU. CoreML kommt nicht in Frage -
        # InsightFace zwingt seine Sitzungen mit ctx_id=-1 ohnehin auf die CPU,
        # und CoreML-Sitzungen fuer den dynamischen Detektor zu bauen ist
        # verschwendet und riskant. Auf dem Mac laufen die Gesichter also auf der
        # CPU; das ist schnell genug (siehe `fotocull bench`).
        cuda = "CUDAExecutionProvider" in device.onnx
        providers = ["CUDAExecutionProvider", "CPUExecutionProvider"] if cuda \
            else ["CPUExecutionProvider"]
        # Nur Detektor und Landmarks: fotocull erkennt keine Personen, und die
        # uebrigen Modelle von buffalo_l kosten Zeit und Speicher.
        self.app = FaceAnalysis(name="buffalo_l", root=str(self.root),
                                allowed_modules=["detection", "landmark_2d_106"],
                                providers=providers)
        self.app.prepare(ctx_id=0 if cuda else -1, det_size=(640, 640))

    def run(self, images: list[Path]) -> list[dict | None]:
        import cv2

        out: list[dict | None] = []
        for path in images:
            rgb = np.asarray(open_rgb(path))
            bgr = np.ascontiguousarray(rgb[:, :, ::-1])
            h, w = bgr.shape[:2]
            found = []
            for face in self.app.get(bgr):
                x1, y1, x2, y2 = face.bbox.astype(int)
                if float(face.det_score) < MIN_CONFIDENCE or min(x2 - x1, y2 - y1) < MIN_FACE_PX:
                    continue
                found.append((max(0, x2 - x1) * max(0, y2 - y1), face))
            if not found:
                out.append({"faces": 0, "face_ratio": 0.0, "eyes_closed": 0,
                            "main_eyes_closed": 0, "eye_sharpness": None})
                continue
            found.sort(key=lambda t: -t[0])
            main = found[0][1]
            lm = getattr(main, "landmark_2d_106", None)
            gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
            out.append({
                "faces": len(found),
                "face_ratio": min(1.0, found[0][0] / float(w * h)),
                "eyes_closed": sum(
                    1 for _a, f in found
                    if getattr(f, "landmark_2d_106", None) is not None
                    and eyes_closed(f.landmark_2d_106)),
                # Das groesste Gesicht entscheidet beim Portrait; ohne Landmarks
                # gilt es als offen, nicht als zu.
                "main_eyes_closed": int(lm is not None and eyes_closed(lm)),
                "eye_sharpness": eye_sharpness(gray, lm) if lm is not None else None,
            })
        return out

    def unload(self) -> None:
        self.app = None
