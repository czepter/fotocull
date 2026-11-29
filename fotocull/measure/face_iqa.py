"""Gesichtsqualitaet: TOPIQ-NR-Face ueber pyiqa."""

from ._pyiqa import PyIQAPass
from .base import hf_cached


class FaceIQA(PyIQAPass):
    name = "face_iqa"
    licence = "nur nicht-kommerziell (TOPIQ-Gewichte)"
    source = "pyiqa topiq_nr-face (ResNet50, mit Gesichtsdetektor von facexlib)"
    size = "rund 200 MB"
    size_mb = 300
    pyiqa_id = "topiq_nr-face"
    weight_files = (("torch/pyiqa", "topiq_nr_cgfiqa*.pth"), ("torch/pyiqa", "detection_Resnet50_Final.pth"),
                   ("torch/pyiqa", "parsing_parsenet.pth"))
    column = "face_iqa"
    low, high = 0.0, 1.0
    batchable = False        # pyiqa prueft Stapelgroesse 1
    batch = 1

    def cached(self) -> bool:
        # Das Netz haengt an einem timm-ResNet50, das pyiqa beim ersten Lauf von
        # Hugging Face nachlaedt - ohne es faellt der Durchgang offline aus.
        return super().cached() and hf_cached(
            self.models_dir, "timm/resnet50.a1_in1k", ("*.safetensors",))
