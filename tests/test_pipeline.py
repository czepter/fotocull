"""Ein Durchstich ueber alle lokalen Stufen. Bewertung wird gefaelscht -
Stufe 3 und 4 haben ihre eigenen Tests, hier geht es um das Zusammenspiel."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fotocull import cluster, config, db, export, index, select, technical


def test_scan_index_technik_serien(shoot: Path, monkeypatch, tmp_path):
    monkeypatch.setattr(db, "cache_dir", lambda s: tmp_path / "cache")
    monkeypatch.setattr(index, "cache_dir", lambda s: tmp_path / "cache")
    monkeypatch.setattr(technical, "cache_dir", lambda s: tmp_path / "cache")
    cfg = config.load(shoot)
    cfg["technical"]["faces"] = False       # Vision ist nicht ueberall da
    con = db.connect(shoot)

    total, notes = index.run(shoot, con, cfg)
    assert total == 6, "sechs ARW, der `Neuer Ordner` bleibt draussen"
    # Ohne Adobe DNG Converter (hier nie da) sagt der Index es einmal, laeuft aber weiter.
    assert [n.reason[:34] for n in notes] == ["Adobe DNG Converter nicht gefunden"]

    rows = {r["filename"]: dict(r) for r in con.execute("SELECT * FROM image")}
    assert len(rows) == 6
    assert rows["ILCE-7M4_06644679_DSC04070.ARW"]["phase"] == "01 Trauung"
    assert rows["ILCE-7M4_06644679_DSC04070.ARW"]["captured_at"] == "2026-07-12T14:22:07"
    assert rows["ILCE-7M3_04918822_DSC02311.ARW"]["camera_serial"] == "04918822"
    # Das Arbeitsbild hat die lange Kante preview_px (1536), das Seitenverhaeltnis bleibt.
    assert all(r["width"] == 1536 and abs(r["height"] - 1026) <= 1 for r in rows.values())
    assert all(r["preview_source"] == "embedded" and r["orientation"] == 1 for r in rows.values())

    measured, tnotes = technical.run(shoot, con, cfg)
    assert measured == 6 and tnotes == []
    assert con.execute("SELECT COUNT(*) FROM technical WHERE phash IS NOT NULL").fetchone()[0] == 6

    images, groups = cluster.run(con, cfg)
    assert images == 6
    # Die drei gleichen Bilder derselben Kamera sind eine Serie, der zweite Body nicht.
    sizes = sorted(r[0] for r in con.execute(
        "SELECT COUNT(*) FROM cluster_member GROUP BY cluster_id"))
    assert sizes == [1, 1, 1, 3], sizes

    # Zweiter Lauf kostet nichts: idempotent.
    assert index.run(shoot, con, cfg)[0] == 0
    con.close()


def test_auswahl_und_export_schreiben_nur_was_sie_sollen(shoot: Path, monkeypatch, tmp_path):
    monkeypatch.setattr(db, "cache_dir", lambda s: tmp_path / "cache")
    monkeypatch.setattr(index, "cache_dir", lambda s: tmp_path / "cache")
    monkeypatch.setattr(technical, "cache_dir", lambda s: tmp_path / "cache")
    cfg = config.load(shoot)
    cfg["technical"]["faces"] = False
    con = db.connect(shoot)
    index.run(shoot, con, cfg)
    technical.run(shoot, con, cfg)
    cluster.run(con, cfg)

    # Bewertung faelschen, damit Stufe 4 ohne Netz laeuft.
    for n, row in enumerate(con.execute("SELECT representative FROM cluster")):
        con.execute(
            """INSERT INTO score (image_id, model, emotion, moment, composition, tags, scored_at)
               VALUES (?, 'test', ?, ?, ?, ?, '2026-08-30')""",
            (row[0], 9 - n, 8 - n, 7, json.dumps(["ring"])))
    con.commit()

    result = select.run(shoot, con, cfg, highlights=0, full=2)
    assert result["full"] == 2
    tiers = dict(con.execute("SELECT tier, COUNT(*) FROM decision GROUP BY tier").fetchall())
    assert tiers.get("full") == 2
    assert tiers.get("out", 0) >= 1

    # Bestehende Sidecar mit Entwicklungseinstellungen: darf nicht verloren gehen.
    chosen = con.execute(
        """SELECT i.rel_path FROM decision d JOIN image i ON i.id = d.image_id
           WHERE d.tier = 'full' LIMIT 1""").fetchone()[0]
    sidecar = export.sidecar_path(shoot / chosen)
    sidecar.write_text(
        '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
        '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
        '<rdf:Description rdf:about="" xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/"'
        ' crs:Exposure2012="+1.25"/></rdf:RDF></x:xmpmeta>', encoding="utf-8")

    probe = export.run(shoot, con, dry_run=True)
    assert len(probe.written) == 1 and len(probe.merged) == 1 and probe.skipped == []
    assert not export.sidecar_path(shoot / con.execute(
        """SELECT i.rel_path FROM decision d JOIN image i ON i.id=d.image_id
           WHERE d.tier='out' LIMIT 1""").fetchone()[0]).exists()

    echt = export.run(shoot, con, dry_run=False)
    assert len(echt.written) == 1 and len(echt.merged) == 1
    assert 'crs:Exposure2012="+1.25"' in sidecar.read_text("utf-8")
    assert 'Rating="3"' in sidecar.read_text("utf-8")

    # Fuer `out` wird bewusst nichts geschrieben.
    geschrieben = sorted(p.name for p in shoot.rglob("*.xmp"))
    assert len(geschrieben) == 2, geschrieben
    con.close()


def test_menschliche_entscheidung_ueberlebt_einen_zweiten_lauf(shoot: Path, monkeypatch, tmp_path):
    monkeypatch.setattr(db, "cache_dir", lambda s: tmp_path / "cache")
    monkeypatch.setattr(index, "cache_dir", lambda s: tmp_path / "cache")
    monkeypatch.setattr(technical, "cache_dir", lambda s: tmp_path / "cache")
    cfg = config.load(shoot)
    cfg["technical"]["faces"] = False
    con = db.connect(shoot)
    index.run(shoot, con, cfg)
    technical.run(shoot, con, cfg)
    cluster.run(con, cfg)
    reps = [r[0] for r in con.execute("SELECT representative FROM cluster ORDER BY representative")]
    for n, image_id in enumerate(reps):
        con.execute(
            """INSERT INTO score (image_id, model, emotion, moment, composition, tags, scored_at)
               VALUES (?, 'test', ?, 5, 5, '[]', '2026-08-30')""", (image_id, 9 - n))

    # Der Mensch wirft das bestbewertete Bild raus.
    con.execute(
        """INSERT INTO decision (image_id, tier, source, decided_at)
           VALUES (?, 'out', 'human', '2026-08-30')""", (reps[0],))
    con.commit()

    select.run(shoot, con, cfg, highlights=0, full=3)
    row = con.execute("SELECT tier, source FROM decision WHERE image_id = ?", (reps[0],)).fetchone()
    assert (row["tier"], row["source"]) == ("out", "human"), \
        "Wer 200 Bilder durchgeklickt hat, verliert das nicht durch einen erneuten Lauf"
    con.close()
