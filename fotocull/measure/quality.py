"""Technische Qualitaet: LIQE ueber pyiqa."""

from ._pyiqa import PyIQAPass


class Quality(PyIQAPass):
    name = "quality"
    licence = "nur nicht-kommerziell (LIQE-Gewichte)"
    source = "pyiqa liqe (CLIP-basiert)"
    size = "rund 700 MB"
    size_mb = 700
    pyiqa_id = "liqe"
    weight_files = (("torch/pyiqa", "liqe_koniq.pt"), ("torch/pyiqa", "liqe_text_feat.pt"),
                   ("torch/clip", "ViT-B-32.pt"))
    column = "quality"
    low, high = 1.0, 5.0
    batchable = False        # gibt je Bild eine Verteilung aus, Facet haelt es seriell
    batch = 1
