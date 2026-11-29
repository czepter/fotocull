"""Bildaufbau: SAMP-Net auf einer U2-Net-P-Saliency.

Die Netze stehen in ``_sampnet.py`` (aus Facet, MIT). Gewichte kommen aus
Facets Release ``model-weights-v1``. Die Lizenz der SAMP-Net-Gewichte ist
unklar (CADB-Datensatz, kein Lizenztext in der Veroeffentlichung); sie gelten
deshalb als nur fuer den eigenen Gebrauch. ``samp_net.pth`` hat bei Facet eine
feste Pruefsumme. ``u2netp.pth`` hatte dort keine; die hier eingetragene wurde
beim ersten Abruf aus demselben Release gebildet und haelt es ab da fest.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from . import weights
from .base import Pass, open_rgb
from .device import Device, clear_cache

BASE = "https://github.com/ncoevoet/facet/releases/download/model-weights-v1"
FILES = {
    "samp_net.pth": (f"{BASE}/samp_net.pth",
                     "d3d02f36967734fd6f0d2770380a04b777b5cd800a9ba68d4ccc9656f6fef603"),
    "u2netp.pth": (f"{BASE}/u2netp.pth",
                   "e7567cde013fb64813973ce6e1ecc25a80c05c3ca7adbc5a54f3c3d90991b854"),
}


class Composition(Pass):
    name = "composition"
    licence = "unklar (SAMP-Net/CADB), nur fuer den eigenen Gebrauch"
    model_id = "samp-net@224"
    source = "Facet-Release model-weights-v1 (samp_net.pth, u2netp.pth)"
    size = "rund 190 MB"
    size_mb = 190
    columns = ("composition",)
    packages = (("torch", "torch"), ("torchvision", "torchvision"))
    batch = 8

    def __init__(self, models_dir: Path | None = None, options: dict | None = None):
        super().__init__(models_dir, options)
        self.net = None
        self.saliency = None
        self.device: Device | None = None

    def _file(self, name: str) -> Path:
        return self.models_dir / "samp" / name

    def cached(self) -> bool:
        return all(self._file(n).is_file() for n in FILES)

    def _ensure(self, name: str) -> Path:
        path = self._file(name)
        url, sha = FILES[name]
        ok = path.is_file() and weights.sha256_of(path) == sha
        if ok:
            return path
        if self._offline:
            # Geladen wird nur lokal; heruntergeladen nur beim Installieren (fetch).
            raise RuntimeError(f"Gewichte fehlen oder sind beschaedigt: {name} "
                               "(Installation der Modelle wiederholen)")
        path.unlink(missing_ok=True)             # beschaedigt: neu holen, nie laden
        weights.download(url, path, sha)
        return path

    def load(self, device: Device) -> None:
        import torch

        from ._sampnet import SAMPNet, U2NETP

        self.device = device
        net_path, sal_path = self._ensure("samp_net.pth"), self._ensure("u2netp.pth")
        # weights_only: eine Gewichtsdatei darf kein Code sein.
        sal = U2NETP(3, 1)
        sal.load_state_dict(torch.load(sal_path, map_location="cpu", weights_only=True))
        net = SAMPNet(num_patterns=8, num_attributes=6, num_scores=5)
        ckpt = torch.load(net_path, map_location="cpu", weights_only=True)
        state = ckpt.get("model_state_dict") or ckpt.get("state_dict") or ckpt
        # Facet laedt mit strict=False; fehlende Schluessel waeren Zufallsgewichte
        # und damit still sinnlose Zahlen. Hier ein harter Fehler.
        missing, _unexpected = net.load_state_dict(state, strict=False)
        if missing:
            raise RuntimeError(f"SAMP-Net: {len(missing)} Gewichte fehlen im Checkpoint")
        self.saliency = sal.to(device.torch).eval()
        self.net = net.to(device.torch).eval()

    def run(self, images: list[Path]) -> list[dict | None]:
        import torch
        import torch.nn.functional as F
        from torchvision import transforms as T

        prep = T.Compose([T.Resize((224, 224)), T.ToTensor(),
                          T.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225])])
        x = torch.stack([prep(open_rgb(p)) for p in images]).to(self.device.torch)
        with torch.no_grad():
            sal = self.saliency(x)[0]
            _pattern, _attr, dist = self.net(x, sal)
        # Erwartungswert der fuenf Notenstufen, roh 1..5 (Spec: "SAMP-Net, roh").
        probs = dist.float().cpu().numpy()
        scores = probs @ np.arange(1, 6, dtype=np.float32)
        return [{"composition": float(np.clip(s, 1.0, 5.0))} for s in scores]

    def unload(self) -> None:
        self.net = self.saliency = None
        if self.device is not None:
            clear_cache(self.device)
