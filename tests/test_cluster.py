from fotocull.cluster import group, pick_representative
from fotocull.config import load


def test_zwei_kameras_gleiche_sekunde_bleiben_getrennt():
    """Der Fehler, der bei zwei Bodies am ehesten passiert und in der Auswahl
    unsichtbar bleibt (Design, Abschnitt 12)."""
    rows = [
        {"id": 1, "captured_at": "2026-07-12T14:22:07", "phash": "ffff0000ffff0000"},
        {"id": 2, "captured_at": "2026-07-12T14:22:07", "phash": "00ff00ff00ff00ff"},
    ]
    assert sorted(map(sorted, group(rows, 3.0, 8))) == [[1], [2]]


def test_serie_derselben_kamera_wird_zusammengefasst():
    rows = [
        {"id": 1, "captured_at": "2026-07-12T14:22:07", "phash": "ffff0000ffff0000"},
        {"id": 2, "captured_at": "2026-07-12T14:22:08", "phash": "ffff0000ffff0001"},
        {"id": 3, "captured_at": "2026-07-12T14:30:00", "phash": "ffff0000ffff0000"},
    ]
    groups = sorted(map(sorted, group(rows, 3.0, 8)))
    assert [1, 2] in groups and [3] in groups


def test_repraesentant_folgt_der_gesichtsqualitaet():
    cfg = load()
    members = [
        {"id": 1, "sharpness": 900.0, "face_quality": 0.2, "face_count": 1},
        {"id": 2, "sharpness": 700.0, "face_quality": 0.9, "face_count": 2},
    ]
    assert pick_representative(members, cfg) == 2


def test_regler_werden_begrenzt_und_gecastet():
    """Die UI schickt Strings und Tippfehler; 600 s wuerfen sonst das ganze
    Shooting in einen Cluster."""
    from fastapi import HTTPException

    from fotocull import server

    server.state.cfg = load()
    server.apply_cluster_params({"max_seconds": "1.5", "max_hamming": 99})
    assert server.state.cfg["cluster"] == {**load()["cluster"],
                                           "max_seconds": 1.5, "max_hamming": 32}

    server.apply_cluster_params({})                      # nichts gesetzt: bleibt
    assert server.state.cfg["cluster"]["max_seconds"] == 1.5

    try:
        server.apply_cluster_params({"max_hamming": "acht"})
    except HTTPException as exc:
        assert exc.status_code == 400
    else:
        raise AssertionError("keine HTTPException")
