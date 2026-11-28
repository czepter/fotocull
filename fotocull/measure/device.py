"""Rechenwerk waehlen. Lauft ohne torch und ohne onnxruntime durch.

Nach dem Vorbild von Facets ``utils/device.py`` (MIT, Copyright (c) 2026 Nicolas
Coevoet), stark gekuerzt: Facets Pruefung auf CUDA-Architekturen, Treiber und
Compiler braucht fotocull nicht.

torch: ``mps`` > ``cuda`` > ``cpu``. ONNX Runtime (nur die Gesichter): CUDA > CPU;
auf dem Mac also CPU.
``FOTOCULL_DEVICE=cpu`` erzwingt die CPU (auch ``mps`` und ``cuda``), damit sich
Rechenwerke gegeneinander messen lassen.
"""

from __future__ import annotations

import gc
import importlib.util
import os
from dataclasses import dataclass, field

# Ein MPS-Operator ohne Metal-Kern faellt damit auf die CPU zurueck, statt den
# Durchgang abzubrechen. Muss gesetzt sein, bevor torch MPS anfasst.
os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")

ENV = "FOTOCULL_DEVICE"
VALID = ("auto", "cpu", "cuda", "mps")
# Ohne CoreML: InsightFace nutzt es nicht (siehe faces.py), und die Durchgaenge
# auf torch laufen auf MPS, nicht ueber ONNX.
ONNX_ORDER = ("CUDAExecutionProvider", "CPUExecutionProvider")


@dataclass(frozen=True)
class Device:
    torch: str = "cpu"
    onnx: tuple[str, ...] = ("CPUExecutionProvider",)
    note: str = ""
    # float16 nur, wo ein Durchgang es ausdruecklich vertraegt (Abschnitt 4).
    half_ok: bool = field(default=False)

    @property
    def name(self) -> str:
        return (f"torch {self.torch}, Gesichter (onnx) "
                f"{self.onnx[0].replace('ExecutionProvider', '')}")


def _has(module: str) -> bool:
    return importlib.util.find_spec(module) is not None


def pick() -> Device:
    """Das beste Rechenwerk, das auf diesem Rechner wirklich da ist."""
    wanted = os.environ.get(ENV, "auto").strip().lower() or "auto"
    if wanted not in VALID:
        raise ValueError(f"{ENV}={wanted!r}: erlaubt sind {', '.join(VALID)}")

    torch_dev, note = "cpu", ""
    if wanted != "cpu" and _has("torch"):
        import torch

        mps = getattr(getattr(torch, "backends", None), "mps", None)
        has_mps = bool(mps and mps.is_available())
        has_cuda = bool(torch.cuda.is_available())
        if wanted == "auto":
            torch_dev = "mps" if has_mps else "cuda" if has_cuda else "cpu"
        elif (wanted == "mps" and has_mps) or (wanted == "cuda" and has_cuda):
            torch_dev = wanted
        else:
            raise RuntimeError(f"{ENV}={wanted}: dieses Rechenwerk ist hier nicht verfuegbar")
    elif wanted != "cpu":
        note = "torch fehlt"

    onnx = ("CPUExecutionProvider",)
    if wanted != "cpu" and _has("onnxruntime"):
        import onnxruntime

        have = set(onnxruntime.get_available_providers())
        onnx = tuple(p for p in ONNX_ORDER if p in have) or onnx
    return Device(torch=torch_dev, onnx=onnx, note=note,
                  half_ok=torch_dev in ("cuda", "mps"))


def clear_cache(device: Device | str) -> None:
    """Speicher zurueckgeben, nachdem ein Modell entladen wurde. Ohne ``del`` und
    ``gc`` des Aufrufers bewirkt ``empty_cache`` nichts - der Durchgang loest
    seine Verweise zuerst."""
    gc.collect()
    name = device if isinstance(device, str) else device.torch
    if not _has("torch"):
        return
    import torch

    if name == "cuda" and torch.cuda.is_available():
        torch.cuda.empty_cache()
    elif name == "mps" and getattr(torch, "mps", None) is not None:
        torch.mps.empty_cache()


def is_oom(exc: BaseException) -> bool:
    """CUDA und MPS melden Speichermangel als RuntimeError mit diesem Text."""
    return isinstance(exc, MemoryError) or "out of memory" in str(exc).lower()
