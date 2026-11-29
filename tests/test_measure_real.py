"""Rauchtest gegen die echten Modelle. Nur mit FOTOCULL_REAL_MODELS=1 und dem
Extra `lokal`; laedt beim ersten Lauf mehrere GB nach ``FOTOCULL_MODELS_DIR``
(sonst ~/.fotocull/models, hier in tmp umgelenkt - dann jedes Mal neu)."""

import os
from pathlib import Path

import pytest

from fotocull import config, measure

pytestmark = pytest.mark.skipif(os.environ.get("FOTOCULL_REAL_MODELS") != "1",
                                reason="FOTOCULL_REAL_MODELS=1 setzen")

# Messgroesse -> (Untergrenze, Obergrenze) laut Tabelle in Abschnitt 4
RANGES = {
    "faces": (0, 50), "face_ratio": (0, 1), "eyes_closed": (0, 50), "main_eyes_closed": (0, 1),
    "min_age": (0, 120),
    "score": (0, 1),
    "face_iqa": (0, 1), "subject_ratio": (0, 1), "aesthetic": (1, 10),
    "quality": (1, 5), "composition": (1, 5), "dynamic_range": (0, 1), "contrast": (0, 1),
}


def test_zwei_bilder_durch_jeden_durchgang(previews):
    shoot, con, ids = previews
    cfg = config.load(shoot)
    # Nur zwei Bilder: die Fixture legt vier an.
    con.execute("DELETE FROM image WHERE id IN (?, ?)", ids[2:])
    con.commit()
    cfg["measure"]["passes"] = list(measure.REGISTRY)
    cfg["measure"]["batch"]["saliency"] = 1

    gemessen, notes = measure.run(shoot, con, cfg, allow_download=True)

    ausgefallen = [n for n in notes if "übersprungen" in n]
    assert not ausgefallen, ausgefallen            # alle Pakete und Gewichte da
    rows = measure.measures(con)
    assert len(rows) == 2
    for row in rows.values():
        assert set(row["passes"]) == set(measure.REGISTRY)
        for col, (lo, hi) in RANGES.items():
            if row[col] is not None:
                assert lo <= row[col] <= hi, (col, row[col])
        # Ein Bild ohne Gesicht ist trotzdem gemessen.
        assert row["faces"] is not None
    ids_, matrix = measure.embeddings(con)
    assert matrix.shape == (2, 1152)
    text = measure.embedding.encode_text(["ein Gesicht", "eine Landschaft"])
    assert text.shape == (2, 1152)
    assert abs(float((text ** 2).sum(axis=1)[0]) - 1.0) < 1e-3
    measure.embedding.release()


# Ein echtes Foto mit Gesicht und seine Fassung mit unscharfem Motiv bei scharfem Umfeld:
# ``FOTOCULL_FOCUS_SAMPLE`` zeigt auf das Foto (ein JPEG, Gesicht mindestens 6 % der langen
# Kante). Ohne bleibt der Test uebersprungen, ein Foto gehoert nicht ins Repository.
@pytest.mark.skipif(not os.environ.get("FOTOCULL_FOCUS_SAMPLE"),
                    reason="FOTOCULL_FOCUS_SAMPLE=<Foto mit Gesicht> setzen")
def test_motiv_unscharf_echtes_foto_und_unscharfe_fassung(tmp_path):
    import cv2
    import numpy as np
    from PIL import Image

    from fotocull import wertung
    from fotocull.measure import device
    from fotocull.measure.faces import Faces
    from fotocull.measure.saliency import Saliency
    from fotocull.measure.weights import models_dir

    src = Path(os.environ["FOTOCULL_FOCUS_SAMPLE"])
    rgb = np.asarray(Image.open(src).convert("RGB"))
    h, w = rgb.shape[:2]
    dev = device.pick()
    faces, sal = Faces(models_dir()), Saliency(models_dir(), {"saliency_px": 1024})
    faces.load(dev)
    sal.load(dev)
    found = faces.faces_in(np.ascontiguousarray(rgb[:, :, ::-1]))
    assert found and (found[0]["bbox"][2] - found[0]["bbox"][0]) / max(w, h) >= 0.06, "Foto ohne grosses Gesicht"

    # Kopf und Rumpf aller Gesichter unscharf (Sigma 2 bei 1600 px), der Rest bleibt scharf, Kante weich.
    box = np.zeros((h, w), np.float32)
    for f in found:
        x1, y1, x2, y2 = f["bbox"]
        box[max(0, int(y1 - .8 * (y2 - y1))):int(y2 + 4.5 * (y2 - y1)),
            max(0, int(x1 - 1.2 * (x2 - x1))):int(x2 + 1.2 * (x2 - x1))] = 1.0
    m = np.clip(cv2.GaussianBlur(box, (0, 0), 8), 0, 1)[..., None]
    sigma = 2 * max(w, h) / 1600
    blurred = np.clip(m * cv2.GaussianBlur(rgb.astype(np.float32), (0, 0), sigma)
                      + (1 - m) * rgb, 0, 255).astype(np.uint8)
    pfade = []
    for name, arr in (("scharf", rgb), ("daneben", blurred)):
        p = tmp_path / f"{name}.png"
        Image.fromarray(arr).save(p)
        pfade.append(p)

    f0, f1 = (faces.run([p])[0] for p in pfade)
    s0, s1 = (sal.run([p])[0] for p in pfade)
    # Die Rohwerte brechen ein; das Urteil kommt erst im Vergleich mit dem Shooting.
    assert f1["eye_sharpness"] < 0.2 * f0["eye_sharpness"]
    assert s1["subject_sharpness"] < 0.3 * s0["subject_sharpness"]
    cfg = config.load()
    for row, erwartet in (({**f0, **s0}, 0), ({**f1, **s1}, 1)):
        _sig, urteil = wertung.focus_miss_of(row, s0["subject_sharpness"], f0["eye_sharpness"], cfg)
        assert urteil == erwartet, (row, erwartet)
