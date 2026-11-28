"""Rauchtest gegen die echten Modelle. Nur mit FOTOCULL_REAL_MODELS=1 und dem
Extra `lokal`; laedt beim ersten Lauf mehrere GB nach ``FOTOCULL_MODELS_DIR``
(sonst ~/.fotocull/models, hier in tmp umgelenkt - dann jedes Mal neu)."""

import os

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
