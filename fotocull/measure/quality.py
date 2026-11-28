"""Technische Qualitaet: LIQE ueber pyiqa."""

from ._pyiqa import PyIQAPass


class Quality(PyIQAPass):
    name = "quality"
    licence = "nur nicht-kommerziell (LIQE-Gewichte)"
    source = "pyiqa liqe (CLIP-basiert)"
    size = "rund 700 MB"
    pyiqa_id = "liqe"
    weight_glob = "liqe_koniq.pt"
    column = "quality"
    low, high = 1.0, 5.0
    batchable = False        # gibt je Bild eine Verteilung aus, Facet haelt es seriell
    batch = 1
