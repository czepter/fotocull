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


def test_regler_werden_begrenzt_und_gecastet(monkeypatch, tmp_path):
    """Die UI schickt Strings und Tippfehler; 600 s wuerfen sonst das ganze
    Shooting in einen Cluster."""
    from fastapi import HTTPException

    from fotocull import config, server

    monkeypatch.setattr(config, "USER_CONFIG", tmp_path / "global.toml")
    shoot = tmp_path / "shoot"
    shoot.mkdir()
    offen = server.state.open(shoot)
    server.apply_cluster_params(offen, {"max_seconds": "1.5", "max_hamming": 99})
    assert offen.cfg["cluster"] == {**load()["cluster"],
                                    "max_seconds": 1.5, "max_hamming": 32}

    server.apply_cluster_params(offen, {})               # nichts gesetzt: bleibt
    assert offen.cfg["cluster"]["max_seconds"] == 1.5

    try:
        server.apply_cluster_params(None, {"max_hamming": "acht"})
    except HTTPException as exc:
        assert exc.status_code == 400
    else:
        raise AssertionError("keine HTTPException")


def test_regler_landen_global_und_der_ordner_erbt(monkeypatch, tmp_path):
    from fotocull import config, server

    global_toml, shoot = tmp_path / "global.toml", tmp_path / "shoot"
    shoot.mkdir()
    monkeypatch.setattr(config, "USER_CONFIG", global_toml)
    offen = server.state.open(shoot)

    server.apply_cluster_params(offen, {"max_seconds": 1.5, "max_hamming": 6})
    assert config.read_table(global_toml, "cluster") == {"max_seconds": 1.5,
                                                         "max_hamming": 6}
    assert not (shoot / "fotocull.toml").exists()        # erbt, keine Ausnahme

    assert config.load(shoot)["cluster"]["max_seconds"] == 1.5


def test_ordner_setzt_selbst_und_kehrt_zur_vererbung_zurueck(monkeypatch, tmp_path):
    """Der Rueckweg ist der heikle: bleibt die oertliche Zeile stehen, verdeckt
    sie jede spaetere globale Aenderung."""
    from fotocull import config, server

    global_toml, shoot = tmp_path / "global.toml", tmp_path / "shoot"
    shoot.mkdir()
    (shoot / "fotocull.toml").write_text("# Sportshooting\n[index]\nthreads = 4\n", "utf-8")
    monkeypatch.setattr(config, "USER_CONFIG", global_toml)
    offen = server.state.open(shoot)

    server.apply_cluster_params(offen, {"max_seconds": 0.5, "max_hamming": 4, "scope": "shoot"})
    assert config.read_table(shoot / "fotocull.toml", "cluster")["max_seconds"] == 0.5
    assert config.read_table(global_toml, "cluster") == {}

    server.apply_cluster_params(offen, {"max_seconds": 2.0, "max_hamming": 9})
    assert config.read_table(shoot / "fotocull.toml", "cluster") == {}
    assert config.read_table(global_toml, "cluster")["max_seconds"] == 2.0
    cfg = config.load(shoot)
    assert cfg["cluster"]["max_seconds"] == 2.0         # global schlaegt durch
    assert cfg["index"]["threads"] == 4                 # Fremdes bleibt stehen
    assert "# Sportshooting" in (shoot / "fotocull.toml").read_text("utf-8")


def test_toml_bearbeitung_laesst_kommentare_und_fremde_tabellen_stehen(tmp_path):
    from fotocull import config

    toml = tmp_path / "fotocull.toml"
    toml.write_text("# von Hand gepflegt\n[cluster]\nmax_seconds = 3.0   # Serienbild\n\n"
                    "[select]\ncandidates = 200\n", "utf-8")

    config.save(toml, "cluster", {"max_seconds": 1.5, "max_hamming": 6})
    assert config.read_table(toml, "cluster") == {"max_seconds": 1.5, "max_hamming": 6}
    assert config.read_table(toml, "select") == {"candidates": 200}
    assert "# von Hand gepflegt" in toml.read_text("utf-8")

    config.save(toml, "cluster", {"max_seconds": None, "max_hamming": None})
    assert config.read_table(toml, "cluster") == {}
    assert config.read_table(toml, "select") == {"candidates": 200}


def test_loeschen_legt_keine_datei_an(tmp_path):
    from fotocull import config

    config.save(tmp_path / "fotocull.toml", "cluster", {"max_hamming": None})
    assert not (tmp_path / "fotocull.toml").exists()
