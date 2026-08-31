from fotocull.export import merge_xmp, sidecar_path
from pathlib import Path

BESTEHEND = """<?xpacket begin="" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description rdf:about="" xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/"
 xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:xmp="http://ns.adobe.com/xap/1.0/"
 crs:Exposure2012="+0.75" crs:Temperature="5200" xmp:Rating="1">
<dc:subject><rdf:Bag><rdf:li>kunde</rdf:li></rdf:Bag></dc:subject>
</rdf:Description></rdf:RDF></x:xmpmeta>
<?xpacket end="w"?>"""


def test_bestehende_sidecar_behaelt_entwicklungseinstellungen():
    """Der einzige wirklich teure Fehler dieses Werkzeugs (Design, Abschnitt 6)."""
    out = merge_xmp(BESTEHEND, "highlight", ["ring", "tears"])
    assert 'crs:Exposure2012="+0.75"' in out
    assert 'crs:Temperature="5200"' in out
    assert ">kunde<" in out


def test_rating_und_label_werden_gesetzt_und_ersetzt():
    out = merge_xmp(BESTEHEND, "highlight", [])
    assert 'Rating="5"' in out and 'Rating="1"' not in out
    assert 'Label="Red"' in out
    assert ">fotocull:highlight<" in out

    out_full = merge_xmp(None, "full", ["group"])
    assert 'Rating="3"' in out_full and 'Label="Yellow"' in out_full
    assert ">fotocull:full<" in out_full and ">group<" in out_full


def test_sidecar_heisst_wie_die_raw_ohne_endung():
    assert sidecar_path(Path("/x/ILCE-7M4_06644679_DSC04079.ARW")).name \
        == "ILCE-7M4_06644679_DSC04079.xmp"


MEHRTEILIG = """<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description rdf:about="" xmlns:crs="http://ns.adobe.com/camera-raw-settings/1.0/" crs:Exposure2012="+0.75"/>
<rdf:Description rdf:about="" xmlns:xmp="http://ns.adobe.com/xap/1.0/" xmp:Rating="1" xmp:Label="Blue"/>
<rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:subject><rdf:Bag><rdf:li>kunde</rdf:li></rdf:Bag></dc:subject></rdf:Description>
</rdf:RDF></x:xmpmeta>"""


def test_mehrere_description_bloecke_werden_zusammengefuehrt():
    """Lightroom verteilt die Felder auf mehrere Bloecke - der alte Wert darf
    nicht im zweiten stehen bleiben, sonst hat die Datei zwei Ratings."""
    out = merge_xmp(MEHRTEILIG, "highlight", ["ring"])
    assert out.count("Rating=") == 1 and 'Rating="5"' in out
    assert out.count("Label=") == 1 and 'Label="Red"' in out
    assert out.count("subject") == 2  # ein Bag, oeffnend und schliessend
    assert ">kunde<" in out and ">ring<" in out
    assert 'crs:Exposure2012="+0.75"' in out
