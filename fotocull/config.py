"""Konfiguration.

Schwellenwerte gehoeren nicht in den Code (Design, Stufe 1): Kameras, Objektive
und Lichtsituationen unterscheiden sich. Startwerte hier, ueberschreibbar in
``~/.config/fotocull/fotocull.toml`` und pro Shooting in ``<shoot>/fotocull.toml``.
"""

from __future__ import annotations

import copy
import json
import os
import tomllib
from pathlib import Path
from typing import Any

DEFAULTS: dict[str, Any] = {
    "index": {
        "threads": 8,
        "skip_folder_prefixes": ["Neuer Ordner"],
        "phaseless_folders": ["99 Import"],
        # Lange Kante der Arbeitsbilder (siehe index.py): jedes Modell und die
        # Oberflaeche sehen genau dieses Bild, nie das Raw.
        "preview_px": 1536,
    },
    # Adobe DNG Converter: aus jedem Raw ein verkleinertes DNG-Sidecar (Temp-Datei im
    # Cache, siehe dng.py); sein von Adobe gerechneter Preview ist das Arbeitsbild.
    "dng": {
        "converter": "",             # leer = der uebliche Ort (macOS, Windows)
        "side_px": 1600,             # lange Kante des DNG; kleiner ist schneller
        "batch": 20,                 # Raws je Aufruf (der Start kostet einmal je Aufruf)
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
    # Stufe 2.5 - Vorauswahl nach Facets Burst-Regel, ohne Modell.
    "shortlist": {
        "max_picks": 3,              # hoechstens so viele Bilder je Serie ...
        # ... aber nur, solange sie sich unterscheiden: ab dieser Kosinus-Aehnlichkeit
        # zu einem schon gewaehlten Bild reicht eines von beiden.
        "distinct_cosine": 0.97,
    },
    # Motiv unscharf (Fokus daneben): das Gesicht sitzt scharf im Umfeld, das Motiv nicht. Gerechnet
    # in wertung.apply_focus, nur fuer Arbeitsweisen mit Menschen (Hochzeit, Portrait); die Landschaft
    # verlaesst sich auf die Ampel der Technik. Verglichen wird mit dem *Shooting*, nicht mit einer
    # festen Zahl: die Laplacian-Varianz haengt an ISO, Aufloesung und Objektiv, ihr Verhaeltnis zum
    # Median der Bilder mit Wert kaum. Kalibriert in der Spezifikation (Abschnitt "Motiv unscharf").
    "focus": {
        "enabled": True,
        "min_images": 10,            # so viele Bilder mit Wert braucht der Vergleich; darunter kein Urteil
        "min_face_ratio": 0.002,     # Flaeche des groessten Gesichts am Bild, darunter kein Urteil
        "subject_below": 0.15,       # Schaerfe im Motiv unter diesem Anteil des Shooting-Medians: unscharf
        "eye_below": 0.05,           # oder die Augen unter diesem Anteil (greift, wenn die Maske ins Umfeld faellt)
    },
    # Stufe 3 - Zero-Shot ueber die Vektoren (zeroshot.py).
    "zeroshot": {
        "tag_threshold": 0.0003,     # Sigmoid-Wahrscheinlichkeit, ab der ein Tag gilt; SigLIP-2-Wahrscheinlichkeiten sind winzig (siehe Spezifikation, Abschnitt Abstimmung)
        "child_threshold": 0.0002,   # Zweifel neigt zu 'Kind': bewusst niedrig, Rueckruf vor Genauigkeit
        "min_age": 18,               # ein Gesicht darunter setzt minors
        "role_margin": 1.0,          # Abstand der Logits von 'weit' und 'Detail' fuer die Rolle
        "bracket_cosine": 0.90,      # dasselbe Motiv, fuer die Rolle 'Klammer'
        "bracket_min": 3,
    },
    # Stufe 4 - Auswahl. Highlights der Hochzeit: Szenen, Quote je Phase, MMR.
    "select": {
        "candidates": 150,           # so viele Bilder nach Wertung kommen in die Wahl
        "weight_emotion": 0.40,
        "weight_moment": 0.30,
        "weight_composition": 0.20,
        "weight_technical": 0.10,
        # Anteil einer Rolle am Bestand, halbiert: so viel ihres Materials
        # kommt garantiert durch. Damit waechst die Quote mit dem, was
        # fotografiert wurde - eine deko-lastige Phase bekommt viele Details,
        # eine karge Verortung ein oder zwei Establisher.
        "role_floor": 0.5,
        # Highlights ohne Sprachmodell: Relevanz gegen Vielfalt. 1,0 waeren die
        # zehn besten, 0,0 nur das Verschiedenste.
        "mmr_lambda": 0.7,
    },
    # Szenen nach Facet: eine Luecke ueber gap_minutes (bei adaptive: das
    # adaptive_k-fache des Medians der Abstaende) beginnt eine neue Szene.
    "scenes": {"gap_minutes": 20.0, "adaptive": True, "adaptive_k": 6.0,
               "max_scene_size": 60},
    # Stufe 1b - Messung mit lokalen Modellen (Paket-Extra `lokal`).
    "measure": {
        # "auto": mitlaufen, sobald das Extra `lokal` importierbar ist. true/false erzwingt.
        # Fehlen die Gewichte, wird der Durchgang uebersprungen - geladen wird nur
        # ausdruecklich (`fotocull models --download`), nie still mitten im Scan.
        "enabled": "auto",
        # Eingabegroesse von BiRefNet. Auf der CPU kostet 1024 px rund 15 s je Bild;
        # 512 ist der Ausweg dort. Teil der Modellkennung: eine Aenderung misst neu.
        "saliency_px": 1024,
        # Optionaler Durchgang vlm_tags (Qwen3.5-2B): Tags, Rolle und Minderjaehrige aus dem
        # Bild. Aus, bis er installiert wird; dann ersetzt er Tags und Rolle des Zero-Shot.
        "vlm_tags": False,
        "passes": [],                # leer = die Durchgaenge der Arbeitsweise
        "models_dir": "",            # leer = ~/.fotocull/models
        # Bilder je Buendel. Saliency nimmt ~2,4 GB Aktivierungen je Bild.
        "batch": {"faces": 1, "face_iqa": 1, "saliency": 2, "aesthetic": 4,
                  "quality": 1, "composition": 8, "embedding": 8, "tonal": 16, "vlm_tags": 1},
    },
    # Arbeitsweise des Shootings (Design 2026-11-28, Abschnitt 5). Pro Shooting in
    # <shoot>/fotocull.toml; die Oberflaeche fragt beim ersten Oeffnen.
    "shoot": {"genre": "hochzeit"},
    # Gewichte je Arbeitsweise. Jede Messgroesse wird vorher im Shooting auf 0..1
    # gerankt; fehlt eine, faellt ihr Gewicht weg und die uebrigen zaehlen auf 1.
    "genre": {
        "hochzeit": {
            # Stufe 4: emotion/moment/composition kommen aus dem Zero-Shot (0..10),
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


# Schluessel aus der Zeit, als Claude bewertete (und FastVLM). Aeltere fotocull.toml
# kennen sie noch; sie werden beim Laden ignoriert, nicht als Fehler gemeldet.
LEGACY: dict[str, set[str] | None] = {
    "score": None,                                 # die ganze Tabelle
    "shortlist": {"backend", "model", "cli_model", "preview_px", "min_group", "workers",
                  "max_candidates"},
    "select": {"backend", "model", "cli_model", "with_images"},
}


def _prune(cfg: dict) -> dict:
    for table, keys in LEGACY.items():
        if table in cfg and table not in DEFAULTS:
            del cfg[table]
        elif keys and isinstance(cfg.get(table), dict):
            for key in keys - set(DEFAULTS.get(table, {})):
                cfg[table].pop(key, None)
    return cfg


def load(shoot: Path | None = None) -> dict[str, Any]:
    """Standardwerte, darueber die Nutzerdatei, darueber die des Shootings."""
    cfg = copy.deepcopy(DEFAULTS)
    for path in (USER_CONFIG, (shoot / "fotocull.toml") if shoot else None):
        if path and path.is_file():
            with path.open("rb") as fh:
                cfg = _merge(cfg, tomllib.load(fh))
    return _prune(cfg)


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
    """Ein TOML-Wert. Strings als einfache Strings mit Escapes: ``repr`` lieferte ``'C:\\\\Programme'``
    (ein woertlicher String, in dem die doppelten Backslashes doppelt bleiben) und zerstoerte jeden
    Windows-Pfad beim Zurueckschreiben."""
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_render(v) for v in value) + "]"
    return repr(value)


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
