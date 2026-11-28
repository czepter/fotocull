"""Optionaler Durchgang: Tags, Rolle und Minderjaehrige aus einem Sprach-Bild-Modell.

Qwen3.5-2B ueber transformers, nach dem Muster von Facets ``models/vlm_tagger.py`` (MIT,
Copyright (c) 2026 Nicolas Coevoet, https://github.com/ncoevoet/facet): Chat-Vorlage mit
``enable_thinking=False`` (Qwen3.5 faengt sonst an zu grübeln, statt zu antworten), greedy
Decoding, ``max_pixels`` begrenzt die Bildtoken. Anders als bei Facet ist die Antwort auf
fotocull's Vokabular festgelegt: die 17 Tags aus ``prompts.TAGS``, eine der vier Rollen und
ein Ja/Nein fuer Minderjaehrige, als ein JSON-Objekt.

Eine schemagebundene Erzeugung (Grammatik) gibt es in transformers nicht ohne weiteres
Zubehoer. Darum wird die Antwort streng gelesen: was nicht im Vokabular steht, faellt weg,
ein Feld in falscher Form gilt als nicht beantwortet (``None``), nichts wird erraten oder per
Editierabstand zurechtgebogen. Ein unlesbares Ganzes ist ein Messwert ohne Felder: die
Zero-Shot-Werte gelten dann weiter.

Aus: ``off`` ist der Vorgabewert (``measure.vlm_tags = false``), der Durchgang gehoert nicht
zu den Durchgaengen einer Arbeitsweise und wird mit der Installation eingeschaltet.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .. import prompts, runtime
from .base import Pass, hf_cached, offline_guard, open_rgb, set_torch_dirs
from .device import Device, clear_cache

MODEL = "Qwen/Qwen3.5-2B"
# Keine 'bracket': eine Klammer ist die Regel ueber mehrere Bilder (zeroshot.brackets), nie die
# Antwort zu einem einzelnen.
ROLES = ("establisher", "anchor", "detail")
MAX_PIXELS = 512 * 28 * 28
MAX_NEW_TOKENS = 80

PROMPT = (
    "You are tagging a wedding photograph. Answer with ONE JSON object and nothing else:\n"
    '{"tags": [...], "role": "...", "minors": true|false}\n'
    "- tags: up to 3 of exactly these words: " + ", ".join(prompts.TAGS) + ".\n"
    "- role: one of establisher (wide view of a place), anchor (people or a moment), "
    "detail (close-up of an object).\n"
    "- minors: true if any child or teenager is visible, even small or from behind; "
    "when unsure, true."
)


def parse_answer(text: str) -> dict:
    """Die Antwort streng lesen. Gibt immer ein Dict mit ``vlm_tags`` (JSON-Liste oder None),
    ``vlm_role`` (str oder None) und ``vlm_minors`` (0/1 oder None) zurueck."""
    out: dict = {"vlm_tags": None, "vlm_role": None, "vlm_minors": None}
    if "</think>" in text:
        text = text.rsplit("</think>", 1)[1]
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return out
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return out
    if not isinstance(data, dict):
        return out
    tags = data.get("tags")
    if isinstance(tags, list):
        seen: list[str] = []
        for t in tags:
            t = t.strip().lower() if isinstance(t, str) else None
            if t in prompts.TAGS and t not in seen:
                seen.append(t)
        out["vlm_tags"] = json.dumps(seen[:3])
    role = data.get("role")
    if isinstance(role, str) and role.strip().lower() in ROLES:
        out["vlm_role"] = role.strip().lower()
    minors = data.get("minors")
    if isinstance(minors, bool):
        out["vlm_minors"] = int(minors)
    return out


def cpu_dtype(torch):
    """Auf der CPU bfloat16, wenn sie es rechnet (halber Speicher gegen float32), sonst
    float16, sonst float32. Gepruft wird mit einer kleinen Matrixmultiplikation."""
    for dtype in (torch.bfloat16, torch.float16):
        try:
            a = torch.ones((8, 8), dtype=dtype)
            (a @ a).float().sum().item()
            return dtype
        except Exception:                                    # noqa: BLE001
            continue
    return torch.float32


class VlmTags(Pass):
    name = "vlm_tags"
    licence = "Apache-2.0 (Qwen3.5)"
    optional = True

    source = f"Hugging Face {MODEL}"
    size = ("rund 4,6 GB Gewichte; Arbeitsspeicher rund 5 GB mit bfloat16, rund 9 GB in float32 "
            "(CPU ohne bfloat16); auf der CPU rund 18 s je Bild, auf Metal oder CUDA weniger")
    size_mb = 4600
    columns = ("vlm_tags", "vlm_role", "vlm_minors")
    packages = (("transformers", "transformers"), ("torch", "torch"),
                ("torchvision", "torchvision"), ("PIL", "pillow"))
    batch = 1

    @property
    def model_id(self) -> str:  # type: ignore[override]
        # Der Prompt ist Teil der Kennung: anderer Wortlaut, andere Antworten.
        import hashlib

        return f"qwen3.5-2b@{hashlib.sha256(PROMPT.encode()).hexdigest()[:8]}"

    @classmethod
    def unsupported(cls) -> str:
        # Qwen3_5ForConditionalGeneration gibt es erst ab transformers 5.2, und das verlangt
        # torch >= 2.6; der Intel-Mac bekommt von PyTorch nur 2.2.
        return runtime.INTEL_MAC_NOTE if runtime.intel_mac() else ""

    def __init__(self, models_dir: Path | None = None, options: dict | None = None):
        super().__init__(models_dir, options)
        self.model = None
        self.processor = None
        self.device: Device | None = None

    def cached(self) -> bool:
        return hf_cached(self.models_dir, MODEL, ("config.json", "*.safetensors"))

    def load(self, device: Device) -> None:
        set_torch_dirs(self.models_dir)
        import torch
        from transformers import AutoProcessor, Qwen3_5ForConditionalGeneration

        self.device = device
        cache = str(self.models_dir / "huggingface" / "hub")
        dtype = cpu_dtype(torch) if device.torch == "cpu" else torch.bfloat16
        with offline_guard(self._offline):
            self.model = Qwen3_5ForConditionalGeneration.from_pretrained(
                MODEL, dtype=dtype, cache_dir=cache, local_files_only=self._offline).to(device.torch).eval()
            self.processor = AutoProcessor.from_pretrained(
                MODEL, cache_dir=cache, max_pixels=MAX_PIXELS, local_files_only=self._offline)

    def _answer(self, path: Path) -> str:
        import torch

        messages = [{"role": "user", "content": [
            {"type": "image", "image": open_rgb(path)}, {"type": "text", "text": PROMPT}]}]
        inputs = self.processor.apply_chat_template(
            messages, tokenize=True, add_generation_prompt=True, return_dict=True,
            return_tensors="pt", enable_thinking=False)
        inputs.pop("token_type_ids", None)
        inputs = {k: v.to(self.model.device) if hasattr(v, "to") else v for k, v in inputs.items()}
        with torch.no_grad():
            ids = self.model.generate(**inputs, max_new_tokens=MAX_NEW_TOKENS, do_sample=False)
        return self.processor.batch_decode(ids[:, inputs["input_ids"].shape[1]:],
                                           skip_special_tokens=True)[0]

    def run(self, images: list[Path]) -> list[dict | None]:
        return [parse_answer(self._answer(p)) for p in images]

    def unload(self) -> None:
        self.model = None
        self.processor = None
        if self.device is not None:
            clear_cache(self.device)
