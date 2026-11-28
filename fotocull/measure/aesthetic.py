"""Aesthetik: TOPIQ-IAA ueber pyiqa, AVA-Skala 1..10."""

from ._pyiqa import PyIQAPass


class Aesthetic(PyIQAPass):
    name = "aesthetic"
    licence = "nur nicht-kommerziell (TOPIQ-Gewichte)"
    source = "pyiqa topiq_iaa (CFANet mit Swin-Backbone, auf AVA trainiert)"
    size = "rund 870 MB"
    size_mb = 870
    pyiqa_id = "topiq_iaa"
    weight_files = (("torch/pyiqa", "cfanet_iaa_ava*.pth"),
                   ("torch/checkpoints", "swin_base_patch4_window12_384*.pth"))
    column = "aesthetic"
    low, high = 1.0, 10.0
    batchable = True
    batch = 4
