from pathlib import Path

from fotocull import arw, index
from conftest import build_arw, make_jpeg


def test_preview_groesse_stimmt_mit_dem_jpeg_marker(tmp_path: Path):
    """Design, Abschnitt 12: gefundene Preview-Groesse muss mit dem SOF-Marker
    uebereinstimmen. Faellt der Parser auf den kleinen Thumbnail herein, schlaegt
    genau das fehl."""
    preview = make_jpeg(1616, 1080, seed=3)
    path = build_arw(tmp_path / "a.ARW", preview)

    info = arw.read(path)
    assert info.preview is not None
    assert index._jpeg_size(info.preview) == (1616, 1080)
    assert len(info.preview) == len(preview)


def test_exif_und_seriennummer(tmp_path: Path):
    path = build_arw(tmp_path / "b.ARW", make_jpeg(800, 533),
                     captured="2026:07:12 18:03:44", serial="04918822")
    info = arw.read(path)
    assert info.captured_at == "2026-07-12T18:03:44"
    assert info.camera_serial == "04918822"


def test_kaputte_datei_wirft_sauber(tmp_path: Path):
    (tmp_path / "c.ARW").write_bytes(b"das ist kein TIFF")
    try:
        arw.read(tmp_path / "c.ARW")
    except arw.NotARawError:
        return
    raise AssertionError("haette NotARawError werfen muessen")


def test_serial_aus_dateiname():
    assert arw.serial_from_filename("ILCE-7M4_06644679_DSC04079.ARW") == "06644679"
    assert arw.serial_from_filename("DSC04079.ARW") is None


def test_orientation_aus_ifd0(tmp_path: Path):
    """Der eingebettete Preview hat kein EXIF. Ohne diese Zahl liegen
    Hochformate in der Oberflaeche quer."""
    hoch = build_arw(tmp_path / "hoch.ARW", make_jpeg(800, 533), orientation=6)
    quer = build_arw(tmp_path / "quer.ARW", make_jpeg(800, 533))
    assert arw.read(hoch).orientation == 6
    assert arw.read(quer).orientation == 1
