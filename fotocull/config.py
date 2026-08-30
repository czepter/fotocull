"""Konfiguration.

Schwellenwerte gehoeren nicht in den Code (Design, Stufe 1): Kameras, Objektive
und Lichtsituationen unterscheiden sich. Startwerte hier, ueberschreibbar in
``~/.config/fotocull/fotocull.toml`` und pro Shooting in ``<shoot>/fotocull.toml``.
"""

from __future__ import annotations

import copy
import os
import tomllib
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, Any] = {
    "index": {
        "threads": 8,
        "skip_folder_prefixes": ["Neuer Ordner"],
        "phaseless_folders": ["99 Import"],
    },
    "technical": {
        "sharpness_soft": 90.0,      # Laplacian-Varianz darunter: 'soft'
        "exposure_dark": 0.18,       # Median-Luminanz darunter: 'dark'
        "exposure_bright": 0.92,
        "clipping_max": 0.08,
        "face_quality_eyes": 0.35,   # bestes Gesicht darunter: 'eyes'
        "faces": True,               # Vision.framework benutzen, wenn vorhanden
    },
    "cluster": {
        "max_seconds": 3.0,
        "max_hamming": 8,
        "weight_face_quality": 0.5,
        "weight_sharpness": 0.3,
        "weight_face_count": 0.2,
    },
    "score": {
        "backend": "auto",           # auto | api-batch | api | claude-cli
        "model": "claude-haiku-4-5-20251001",
        "preview_px": 800,
        "cli_workers": 3,
        "cli_model": "haiku",
        "cli_timeout": 180,
    },
    "select": {
        "backend": "auto",
        "model": "claude-opus-4-6",
        "cli_model": "opus",
        "candidates": 150,
        "with_images": True,         # nur fuer die API-Backends
        "weight_emotion": 0.40,
        "weight_moment": 0.30,
        "weight_composition": 0.20,
        "weight_technical": 0.10,
        "phase_floor": 0.5,          # Anteil der Phase am Bestand, halbiert
    },
    "ui": {"port": 8420},
    "offline": False,
}

USER_CONFIG = Path(
    os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
) / "fotocull" / "fotocull.toml"


def _merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load(shoot: Path | None = None) -> dict[str, Any]:
    """Standardwerte, darueber die Nutzerdatei, darueber die des Shootings."""
    cfg = copy.deepcopy(DEFAULTS)
    for path in (USER_CONFIG, (shoot / "fotocull.toml") if shoot else None):
        if path and path.is_file():
            with path.open("rb") as fh:
                cfg = _merge(cfg, tomllib.load(fh))
    return cfg
