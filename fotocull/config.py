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
        # Zweite Regel, nur mit Embeddings (Stufe 1b): gleiche Szene, wenn die
        # Aufnahmen unter scene_seconds auseinander liegen UND die Kosinus-
        # Aehnlichkeit min_cosine erreicht. Faengt, was pHash nicht sieht.
        "scene_seconds": 20.0,
        "min_cosine": 0.93,
        "weight_face_quality": 0.5,
        "weight_sharpness": 0.3,
        "weight_face_count": 0.2,
    },
    # Stufe 2.5 - Vorauswahl. Aus jeder Serie waehlt ein Modell die besten
    # Bilder, statt dass nur der technisch beste Repraesentant weiterkommt.
    "shortlist": {
        "backend": "auto",           # auto | api | api-batch | claude-cli
        "model": "claude-haiku-4-5-20251001",
        "cli_model": "haiku",
        "max_picks": 3,              # hoechstens so viele Bilder je Serie
        "max_candidates": 8,         # so viele gehen je Serie ans Modell
        # Ab dieser Seriengroesse lohnt der Aufruf. Kleinere Serien entscheidet
        # die Technik allein - das ist die Schraube fuer die Kosten: bei 3 faellt
        # das Gros der Zweier-Serien weg, bei 2 sieht das Modell alles.
        "min_group": 2,
        "preview_px": 600,           # kleiner als beim Bewerten: es geht um den Vergleich
        "workers": 3,
    },
    "score": {
        "backend": "auto",           # auto | api-batch | api | claude-cli | fastvlm
        "model": "claude-haiku-4-5-20251001",
        "preview_px": 800,
        # fastvlm: Ordner unter ~/Library/Caches/fotocull/models, Pfad, oder
        # eine Kennung auf Hugging Face.
        "local_model": "FastVLM-7B-4bit",
        "local_max_tokens": 140,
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
        # Anteil einer Rolle am Bestand, halbiert: so viel ihres Materials
        # kommt garantiert durch. Damit waechst die Quote mit dem, was
        # fotografiert wurde - eine deko-lastige Phase bekommt viele Details,
        # eine karge Verortung ein oder zwei Establisher.
        "role_floor": 0.5,
        # Highlights ohne Sprachmodell (Portrait, Landschaft): Relevanz gegen
        # Vielfalt. 1,0 waeren die zehn besten, 0,0 nur das Verschiedenste.
        "mmr_lambda": 0.7,
    },
    # Stufe 1b - Messung mit lokalen Modellen (Paket-Extra `lokal`).
    "measure": {
        # "auto": mitlaufen, sobald das Extra `lokal` importierbar ist. true/false erzwingt.
        # Fehlen die Gewichte, wird der Durchgang uebersprungen - geladen wird nur
        # ausdruecklich (`fotocull models --download`), nie still mitten im Scan.
        "enabled": "auto",
        # Eingabegroesse von BiRefNet. Auf der CPU kostet 1024 px rund 15 s je Bild;
        # 512 ist der Ausweg dort. Teil der Modellkennung: eine Aenderung misst neu.
        "saliency_px": 1024,
        "passes": [],                # leer = die Durchgaenge der Arbeitsweise
        "models_dir": "",            # leer = ~/.fotocull/models
        # Bilder je Buendel. Saliency nimmt ~2,4 GB Aktivierungen je Bild.
        "batch": {"faces": 1, "face_iqa": 1, "saliency": 2, "aesthetic": 4,
                  "quality": 1, "composition": 8, "embedding": 8, "tonal": 16},
    },
    # Arbeitsweise des Shootings (Design 2026-11-28, Abschnitt 5). Pro Shooting in
    # <shoot>/fotocull.toml; die Oberflaeche fragt beim ersten Oeffnen.
    "shoot": {"genre": "hochzeit"},
    # Gewichte je Arbeitsweise. Jede Messgroesse wird vorher im Shooting auf 0..1
    # gerankt; fehlt eine, faellt ihr Gewicht weg und die uebrigen zaehlen auf 1.
    "genre": {
        "hochzeit": {
            # Stufe 4: emotion/moment/composition kommen von Claude (0..10),
            # `messung` aus den Teilgewichten darunter.
            "weights": {"emotion": 0.35, "moment": 0.25, "composition": 0.15, "messung": 0.25},
            "messung": {"aesthetic": 0.30, "eye_sharpness": 0.25, "face_iqa": 0.20,
                        "subject_sharpness": 0.15, "quality": 0.10},
        },
        "portrait": {
            "weights": {"aesthetic": 0.35, "eye_sharpness": 0.18, "face_iqa": 0.16,
                        "composition": 0.14, "quality": 0.09, "contrast": 0.04,
                        "exposure_ok": 0.04},
        },
        "landschaft": {
            "weights": {"aesthetic": 0.55, "dynamic_range": 0.14, "composition": 0.12,
                        "quality": 0.10, "subject_sharpness": 0.06, "contrast": 0.03},
        },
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


def read_table(path: Path, table: str) -> dict[str, Any]:
    """Nur das, was wirklich in *dieser* Datei steht - ohne Vererbung. Damit
    laesst sich unterscheiden, ob ein Ordner erbt oder selbst setzt."""
    if not path.is_file():
        return {}
    with path.open("rb") as fh:
        node: Any = tomllib.load(fh)
    for teil in table.split("."):        # "genre.hochzeit.weights" liegt verschachtelt
        node = node.get(teil, {}) if isinstance(node, dict) else {}
    return node if isinstance(node, dict) else {}


def _render(value: Any) -> str:
    return "true" if value is True else "false" if value is False else repr(value)


def save(path: Path, table: str, values: dict[str, Any]) -> Path:
    """Schreibt ``values`` in die Tabelle ``[table]`` der Datei ``path``.
    Ein Wert ``None`` loescht den Schluessel - der Ordner erbt ihn danach wieder.

    Zeilenweise statt Datei neu bauen: die Datei gehoert dem Nutzer, ihre
    Kommentare und alles, was fotocull nicht kennt, bleiben stehen. Danach wird
    zurueckgelesen; passt das Ergebnis nicht, kommt die alte Datei zurueck.
    """
    original = path.read_text("utf-8") if path.is_file() else None
    if original is None and all(v is None for v in values.values()):
        return path                              # nichts zu loeschen, keine Datei anlegen
    lines = original.splitlines() if original else []

    start = next((i for i, ln in enumerate(lines) if ln.strip() == f"[{table}]"), None)
    if start is None:
        lines += ([""] if lines and lines[-1].strip() else []) + [f"[{table}]"]
        start, end = len(lines) - 1, len(lines)
    else:
        end = next((i for i in range(start + 1, len(lines))
                    if lines[i].lstrip().startswith("[")), len(lines))

    offen = dict(values)
    out: list[str] = []
    last = 0
    for i, line in enumerate(lines):
        drin = start < i < end
        key = line.split("=", 1)[0].strip() if drin and "=" in line else None
        if key in offen:
            value = offen.pop(key)
            if value is None:
                continue                          # Zeile faellt weg: wieder geerbt
            line = f"{key} = {_render(value)}"
        out.append(line)
        if i == start or (drin and line.strip()):
            last = len(out) - 1
    out[last + 1:last + 1] = [f"{k} = {_render(v)}" for k, v in offen.items() if v is not None]

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out) + "\n", "utf-8")
    try:
        written = read_table(path, table)
        assert all(written.get(k) == v for k, v in values.items() if v is not None)
        assert not [k for k, v in values.items() if v is None and k in written]
    except (tomllib.TOMLDecodeError, AssertionError):
        if original is None:
            path.unlink()
        else:
            path.write_text(original, "utf-8")
        raise ValueError(f"fotocull.toml liess sich nicht schreiben: [{table}]") from None
    return path
