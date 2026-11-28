"""Gesichtsqualitaet: TOPIQ-NR-Face ueber pyiqa."""

from ._pyiqa import PyIQAPass


class FaceIQA(PyIQAPass):
    name = "face_iqa"
    licence = "nur nicht-kommerziell (TOPIQ-Gewichte)"
    source = "pyiqa topiq_nr-face (ResNet50, mit Gesichtsdetektor von facexlib)"
    size = "rund 200 MB"
    pyiqa_id = "topiq_nr-face"
    weight_files = (("torch/pyiqa", "topiq_nr_cgfiqa*.pth"), ("torch/pyiqa", "detection_Resnet50_Final.pth"),
                   ("torch/pyiqa", "parsing_parsenet.pth"))
    column = "face_iqa"
    low, high = 0.0, 1.0
    batchable = False        # pyiqa prueft Stapelgroesse 1
    batch = 1
