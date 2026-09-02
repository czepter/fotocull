from pathlib import Path

from fotocull import config, index, raw
from conftest import build_arw, build_cr2, build_cr3, build_dng, make_jpeg


def test_preview_groesse_stimmt_mit_dem_jpeg_marker(tmp_path: Path):
    """Design, Abschnitt 12: gefundene Preview-Groesse muss mit dem SOF-Marker
    uebereinstimmen. Faellt der Parser auf den kleinen Thumbnail herein, schlaegt
    genau das fehl."""
    preview = make_jpeg(1616, 1080, seed=3)
    path = build_arw(tmp_path / "a.ARW", preview)

    info = raw.read(path)
    assert info.preview is not None
    assert index._jpeg_size(info.preview) == (1616, 1080)
    assert len(info.preview) == len(preview)


def test_exif_und_seriennummer(tmp_path: Path):
    path = build_arw(tmp_path / "b.ARW", make_jpeg(800, 533),
                     captured="2026:07:12 18:03:44", serial="04918822")
    info = raw.read(path)
    assert info.captured_at == "2026-07-12T18:03:44"
    assert info.camera_serial == "04918822"


def test_kaputte_datei_wirft_sauber(tmp_path: Path):
    (tmp_path / "c.ARW").write_bytes(b"das ist kein TIFF")
    try:
        raw.read(tmp_path / "c.ARW")
    except raw.NotARawError:
        return
    raise AssertionError("haette NotARawError werfen muessen")


def test_serial_aus_dateiname():
    assert raw.serial_from_filename("ILCE-7M4_06644679_DSC04079.ARW") == "06644679"
    assert raw.serial_from_filename("DSC04079.ARW") is None


def test_orientation_aus_ifd0(tmp_path: Path):
    """Der eingebettete Preview hat kein EXIF. Ohne diese Zahl liegen
    Hochformate in der Oberflaeche quer."""
    hoch = build_arw(tmp_path / "hoch.ARW", make_jpeg(800, 533), orientation=6)
    quer = build_arw(tmp_path / "quer.ARW", make_jpeg(800, 533))
    assert raw.read(hoch).orientation == 6
    assert raw.read(quer).orientation == 1


def test_cr2_nimmt_den_preview_und_nicht_die_sensordaten(tmp_path: Path):
    """In einer CR2 stehen Preview und Sensordaten unter denselben Tags. Die
    Sensordaten sind groesser; nur die Photometric-Sperre haelt sie draussen."""
    preview = make_jpeg(1616, 1080, seed=5)
    info = raw.read(build_cr2(tmp_path / "IMG_0042.CR2", preview))
    assert info.preview == preview
    assert index._jpeg_size(info.preview) == (1616, 1080)
    assert info.captured_at == "2026-07-12T14:22:07"
    assert info.camera_serial == "042021000123"
    assert info.model == "Canon EOS 5D Mark IV"


def test_dng_findet_den_preview_im_subifd(tmp_path: Path):
    preview = make_jpeg(1024, 683, seed=6)
    info = raw.read(build_dng(tmp_path / "a.DNG", preview, orientation=8))
    assert info.preview == preview
    assert info.orientation == 8
    assert info.camera_serial == "A72K01234"


def test_cr3_liest_prvw_und_die_cmt_boxen(tmp_path: Path):
    """CR3 ist kein TIFF. Der Preview steht hinter mdat, die EXIF-Felder in
    zwei eigenen TIFF-Bloecken."""
    preview = make_jpeg(1620, 1080, seed=7)
    info = raw.read(build_cr3(tmp_path / "IMG_0100.CR3", preview,
                              captured="2026:07:12 18:03:44", orientation=6))
    assert info.preview == preview
    assert info.captured_at == "2026-07-12T18:03:44"
    assert info.camera_serial == "042021000123"
    assert info.model == "Canon EOS R5"
    assert info.orientation == 6


def test_cr3_ohne_prvw_faellt_auf_den_thumbnail_zurueck(tmp_path: Path):
    pfad = build_cr3(tmp_path / "b.CR3", make_jpeg(1620, 1080, seed=7))
    daten = pfad.read_bytes()
    pfad.write_bytes(daten.replace(b"PRVW", b"XXXX"))
    info = raw.read(pfad)
    assert info.preview is not None
    assert index._jpeg_size(info.preview) == (160, 120)


def test_index_findet_alle_vier_endungen(tmp_path: Path):
    shoot = tmp_path / "shoot"
    shoot.mkdir()
    build_arw(shoot / "a.ARW", make_jpeg(320, 213))
    build_cr2(shoot / "b.cr2", make_jpeg(320, 213))
    build_cr3(shoot / "c.CR3", make_jpeg(320, 213))
    build_dng(shoot / "d.dng", make_jpeg(320, 213))
    (shoot / "e.jpg").write_bytes(make_jpeg(320, 213))
    namen = [p.name for p in index.find_raws(shoot, config.DEFAULTS)]
    assert namen == ["a.ARW", "b.cr2", "c.CR3", "d.dng"]
