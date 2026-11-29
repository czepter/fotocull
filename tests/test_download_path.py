"""Herunterladen ist ausdruecklich (fetch), Laden ist lokal; der Waechter ist gezaehlt und
unter einem Schloss; Downloader ausserhalb von transformers werden gesperrt."""

from __future__ import annotations

import os
import threading
import time

import pytest

from fotocull import config, measure
from fotocull.measure import base, bench, composition, device, faces
from fotocull.measure.base import Pass


def uncached(name="aesthetic"):
    class Fake(Pass):
        calls: list = []
        has = False

        def cached(self):
            return type(self).has

        def fetch(self, dev):
            type(self).calls.append("fetch")
            type(self).has = True

        def load(self, dev):
            type(self).calls.append("load")

        def run(self, images):
            return [{"aesthetic": 5.0} for _ in images]

    Fake.name, Fake.columns, Fake.model_id = name, ("aesthetic",), "fake"
    Fake.calls, Fake.has = [], False
    return Fake


def _cfg(shoot, **kw):
    cfg = config.load(shoot)
    cfg["measure"].update(enabled=True, passes=["aesthetic"])
    cfg["technical"]["faces"] = False
    cfg.update(kw)
    return cfg


def test_download_holt_fehlende_gewichte_vor_dem_laden(previews):
    shoot, con, ids = previews
    Fake = uncached()
    n, notes = measure.run(shoot, con, _cfg(shoot), registry={"aesthetic": Fake},
                           device=device.Device(), allow_download=True)
    assert n == 4 and Fake.calls[:2] == ["fetch", "load"], Fake.calls


def test_ohne_download_oder_offline_wird_uebersprungen(previews):
    shoot, con, ids = previews
    Fake = uncached()
    n, notes = measure.run(shoot, con, _cfg(shoot), registry={"aesthetic": Fake},
                           device=device.Device(), allow_download=False)
    assert n == 0 and Fake.calls == [] and any("Gewichte fehlen" in x for x in notes)
    n, notes = measure.run(shoot, con, _cfg(shoot, offline=True), registry={"aesthetic": Fake},
                           device=device.Device(), allow_download=True)
    assert n == 0 and Fake.calls == [] and any("Gewichte fehlen" in x for x in notes)


def test_bench_download_holt_die_gewichte(previews):
    shoot, con, ids = previews
    Fake = uncached()
    out = bench.run(shoot, con, _cfg(shoot), n=2, names=["aesthetic"],
                    registry={"aesthetic": Fake}, device=device.Device(), allow_download=True)
    assert Fake.calls[:2] == ["fetch", "load"] and "ms_per_image" in out["passes"][0]
    Fake2 = uncached()
    out = bench.run(shoot, con, _cfg(shoot), n=2, names=["aesthetic"],
                    registry={"aesthetic": Fake2}, device=device.Device(), allow_download=False)
    assert Fake2.calls == [] and "Gewichte fehlen" in out["passes"][0]["note"]


# ------------------------------------------------------------------ Waechter

def test_verschachtelte_waechter_in_beliebiger_reihenfolge_stellen_das_urspruengliche_her(monkeypatch):
    import contextlib
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    with contextlib.ExitStack() as outer:
        g1, g2 = base.offline_guard(True), base.offline_guard(True)
        g1.__enter__(); g2.__enter__()
        assert os.environ["HF_HUB_OFFLINE"] == "1" and base.offline_active()
        g1.__exit__(None, None, None)                     # der erste zuerst, nicht umgekehrt
        assert os.environ["HF_HUB_OFFLINE"] == "1" and base.offline_active()
        g2.__exit__(None, None, None)
    assert os.environ["HF_HUB_OFFLINE"] == "0" and "TRANSFORMERS_OFFLINE" not in os.environ
    assert not base.offline_active()


def test_download_wartet_auf_aktive_waechter_und_umgekehrt():
    log = []
    g = base.offline_guard(True)
    g.__enter__()

    def lade():
        with base.network_window():
            log.append("fenster")

    t = threading.Thread(target=lade)
    t.start()
    time.sleep(0.3)
    assert log == [], "das Netzfenster geht erst auf, wenn kein Waechter mehr aktiv ist"
    g.__exit__(None, None, None)
    t.join(5)
    assert log == ["fenster"]
    with base.network_window():
        done = []
        def waechter():
            with base.offline_guard(True):
                done.append(1)

        t2 = threading.Thread(target=waechter)
        t2.start()
        time.sleep(0.3)
        assert done == [], "ein Waechter wartet, solange heruntergeladen wird"
    t2.join(5)
    assert done == [1]
    assert not base.offline_active()


def test_downloader_sind_waehrend_der_sperre_gesperrt_und_danach_normal(tmp_path):
    calls = []
    gate = base._gate_hub(lambda *a, **k: calls.append(a) or "ok")
    assert gate(1) == "ok"
    with base.offline_guard(True):
        with pytest.raises(ConnectionError):
            gate(2)
    assert gate(3) == "ok" and calls == [(1,), (3,)]
    assert base._gate_hub(gate) is gate                    # nicht doppelt verpackt


def test_clip_download_nimmt_vorhandene_passende_datei_sonst_sperre(tmp_path):
    import hashlib
    data = b"clip-gewichte"
    sha = hashlib.sha256(data).hexdigest()
    url = f"https://example.invalid/models/{sha}/ViT-B-32.pt"
    gate = base._gate_clip(lambda url, root: "netz")
    with base.offline_guard(True):
        with pytest.raises(ConnectionError):
            gate(url, str(tmp_path))
        (tmp_path / "ViT-B-32.pt").write_bytes(data)
        assert gate(url, str(tmp_path)) == str(tmp_path / "ViT-B-32.pt")
        (tmp_path / "ViT-B-32.pt").write_bytes(b"kaputt")
        with pytest.raises(ConnectionError):
            gate(url, str(tmp_path))
    assert gate(url, str(tmp_path)) == "netz"


def test_hubs_von_torch_werden_beim_ersten_waechter_eingebaut():
    torch = pytest.importorskip("torch")
    import torch.hub
    with base.offline_guard(True):
        with pytest.raises(ConnectionError):
            torch.hub.download_url_to_file("https://example.invalid/x", "/nonexistent/x")


# ------------------------------------------- eigene Downloads nur beim Installieren

def test_composition_und_gesichter_laden_offline_nichts_nach(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(composition.weights, "download", lambda *a, **k: called.append(a))
    c = composition.Composition(tmp_path, {})
    with pytest.raises(RuntimeError, match="fehlen oder sind beschaedigt"):
        c._ensure("samp_net.pth")
    f = faces.Faces(tmp_path, {})
    with pytest.raises(RuntimeError, match="fehlen oder sind beschaedigt"):
        f.load(device.Device())
    assert called == []
    # Im Netzfenster von fetch ist das Herunterladen erlaubt.
    c._net = True
    c._ensure("samp_net.pth")
    assert len(called) == 1


def test_hf_cache_folgt_dem_gewichteordner_auch_wenn_huggingface_schon_importiert_war(tmp_path, monkeypatch):
    import sys
    import types
    fake = types.SimpleNamespace(HF_HOME="/alt", HF_HUB_CACHE="/alt/hub", HUGGINGFACE_HUB_CACHE="/alt/hub",
                                 HF_ASSETS_CACHE="/alt/assets", HF_HUB_OFFLINE=False)
    monkeypatch.setitem(sys.modules, "huggingface_hub.constants", fake)
    monkeypatch.setenv("HF_HOME", str(tmp_path / "huggingface"))
    base.set_torch_dirs(tmp_path)
    assert fake.HF_HUB_CACHE == str(tmp_path / "huggingface" / "hub") == fake.HUGGINGFACE_HUB_CACHE
