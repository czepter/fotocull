"""Geladen wird nur lokal: Netz gibt es allein im ausdruecklichen Herunterladen (``fetch``)."""

from __future__ import annotations

import os
import sys
import types

import pytest

from fotocull import measure
from fotocull.measure import base, embedding
from fotocull.measure.base import Pass


class Spy(Pass):
    name = "spy"
    seen: list = []

    def load(self, device):
        with base.offline_guard(self._offline):
            type(self).seen.append((self._offline, os.environ.get("HF_HUB_OFFLINE")))


def test_laden_ist_ohne_ausdruecklichen_download_lokal(tmp_path):
    Spy.seen = []
    p = Spy(tmp_path, {})
    p.load(None)
    p.fetch(None)
    p.load(None)
    # Laden: lokal, Variable gesetzt. Herunterladen: Netz erlaubt. Danach wieder lokal.
    assert Spy.seen == [(True, "1"), (False, os.environ.get("HF_HUB_OFFLINE")), (True, "1")]
    # --offline sperrt auch das Herunterladen.
    Spy.seen = []
    Spy(tmp_path, {"offline": True}).fetch(None)
    assert Spy.seen == [(True, "1")]


def test_jeder_durchgang_ist_standardmaessig_lokal(tmp_path):
    for cls in measure.REGISTRY.values():
        assert cls(tmp_path, {})._offline is True, cls.name


def test_torch_hub_download_ist_im_wachen_zustand_gesperrt(monkeypatch):
    hub = types.ModuleType("torch.hub")
    hub.download_url_to_file = lambda *a, **k: "netz"
    monkeypatch.setitem(sys.modules, "torch.hub", hub)
    with base.offline_guard(True):
        with pytest.raises(ConnectionError):
            hub.download_url_to_file("https://example.invalid", "x")
    assert hub.download_url_to_file() == "netz"
    with base.offline_guard(False):
        assert hub.download_url_to_file() == "netz"


def test_textvektoren_laden_nie_aus_dem_netz(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(embedding, "_encode_text", lambda texts, d, dev, offline: seen.append(offline) or None)
    monkeypatch.setattr(measure, "mode", lambda: "inprocess")
    embedding.encode_text(["a"], tmp_path, None, offline=False)
    assert seen == [True]
