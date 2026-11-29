"""SCRFD-Detektor, 106-Punkte-Landmarks und Alter/Geschlecht aus buffalo_l, ohne das
Paket ``insightface``.

Das Paket hat kein Rad fuer macOS arm64 und braucht einen Compiler; fotocull braucht
von buffalo_l nur drei ONNX-Dateien (``det_10g``, ``2d106det``, ``genderage``) und
rechnet sie selbst mit onnxruntime. Die Dekodierung der SCRFD-Anker, die
Non-Maximum-Suppression und die Vorverarbeitung (affiner Ausschnitt) sind aus
``insightface/model_zoo`` (``scrfd.py``, ``landmark.py``, ``attribute.py``) und
``insightface/utils/face_align.py`` uebernommen.

InsightFace, MIT-Lizenz fuer den Code, Copyright (c) Jia Guo und Beteiligte
(https://github.com/deepinsight/insightface). Die Gewichte dagegen sind nur
nicht-kommerziell nutzbar (siehe THIRD_PARTY.md).
"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

def _session(path: Path, providers: list[str]):
    import onnxruntime

    opts = onnxruntime.SessionOptions()
    opts.log_severity_level = 3
    return onnxruntime.InferenceSession(str(path), sess_options=opts, providers=providers)


# Beide Netze tragen Subtraktion und Multiplikation schon im Graphen (mxnet-Modelle):
# InsightFace erkennt das an den ersten Knoten und normiert dann mit 0 und 1. Die Werte
# sind fuer diese zwei Dateien gemessen (insightface.model_zoo: input_mean 0,0, input_std
# 1,0) und hier fest eingetragen, damit fotocull das Paket `onnx` nicht braucht.
MEAN, STD = 0.0, 1.0


def _crop(img: np.ndarray, bbox, size: int) -> tuple[np.ndarray, np.ndarray]:
    """Das Gesicht in ein ``size``-Quadrat: Faktor ``size / (1,5 * groessere Kante)``,
    Mitte der Box in die Mitte des Ausschnitts (``face_align.transform`` ohne Drehung)."""
    w, h = bbox[2] - bbox[0], bbox[3] - bbox[1]
    cx, cy = (bbox[2] + bbox[0]) / 2, (bbox[3] + bbox[1]) / 2
    scale = size / (max(w, h) * 1.5)
    m = np.array([[scale, 0, size / 2 - cx * scale], [0, scale, size / 2 - cy * scale]],
                 dtype=np.float64)
    return cv2.warpAffine(img, m, (size, size), borderValue=0.0), m


class Scrfd:
    """Gesichtsdetektor ``det_10g`` (SCRFD)."""

    nms_thresh = 0.4
    det_thresh = 0.5

    def __init__(self, path: Path, providers: list[str]):
        self.session = _session(path, providers)
        inp = self.session.get_inputs()[0]
        self.input_name = inp.name
        self.output_names = [o.name for o in self.session.get_outputs()]
        n = len(self.output_names)
        self.batched = n >= 10
        self.use_kps = n in (9, 15)
        if n in (6, 9):
            self.fmc, self.strides, self.anchors = 3, [8, 16, 32], 2
        elif n in (10, 15):
            self.fmc, self.strides, self.anchors = 5, [8, 16, 32, 64, 128], 1
        else:
            raise RuntimeError(f"det_10g: unerwartete Zahl von Ausgaengen ({n})")
        self._centers: dict = {}

    def _forward(self, img: np.ndarray, thresh: float):
        blob = cv2.dnn.blobFromImage(img, 1.0 / 128, (img.shape[1], img.shape[0]),
                                     (127.5, 127.5, 127.5), swapRB=True)
        outs = self.session.run(self.output_names, {self.input_name: blob})
        scores_l, boxes_l = [], []
        for idx, stride in enumerate(self.strides):
            if self.batched:
                scores, preds = outs[idx][0], outs[idx + self.fmc][0] * stride
            else:
                scores, preds = outs[idx], outs[idx + self.fmc] * stride
            h, w = blob.shape[2] // stride, blob.shape[3] // stride
            key = (h, w, stride)
            if key in self._centers:
                centers = self._centers[key]
            else:
                centers = np.stack(np.mgrid[:h, :w][::-1], axis=-1).astype(np.float32)
                centers = (centers * stride).reshape((-1, 2))
                if self.anchors > 1:
                    centers = np.stack([centers] * self.anchors, axis=1).reshape((-1, 2))
                self._centers[key] = centers
            pos = np.where(scores >= thresh)[0]
            # Abstaende zur Mitte jedes Ankers in eine Box (x1, y1, x2, y2)
            boxes = np.stack([centers[:, 0] - preds[:, 0], centers[:, 1] - preds[:, 1],
                              centers[:, 0] + preds[:, 2], centers[:, 1] + preds[:, 3]], axis=-1)
            scores_l.append(scores[pos])
            boxes_l.append(boxes[pos])
        return scores_l, boxes_l

    def _nms(self, dets: np.ndarray) -> list[int]:
        x1, y1, x2, y2, scores = (dets[:, i] for i in range(5))
        areas = (x2 - x1 + 1) * (y2 - y1 + 1)
        order = scores.argsort()[::-1]
        keep = []
        while order.size > 0:
            i = order[0]
            keep.append(i)
            xx1 = np.maximum(x1[i], x1[order[1:]])
            yy1 = np.maximum(y1[i], y1[order[1:]])
            xx2 = np.minimum(x2[i], x2[order[1:]])
            yy2 = np.minimum(y2[i], y2[order[1:]])
            inter = np.maximum(0.0, xx2 - xx1 + 1) * np.maximum(0.0, yy2 - yy1 + 1)
            ovr = inter / (areas[i] + areas[order[1:]] - inter)
            order = order[np.where(ovr <= self.nms_thresh)[0] + 1]
        return keep

    def detect(self, img: np.ndarray, size: tuple[int, int] = (640, 640)) -> np.ndarray:
        """Gesichter als (n, 5): x1, y1, x2, y2, Wert; groesstes Seitenverhaeltnis
        erhaltend in ein ``size``-Bild gelegt, wie InsightFace es tut."""
        im_ratio = img.shape[0] / img.shape[1]
        if im_ratio > size[1] / size[0]:
            nh = size[1]
            nw = int(nh / im_ratio)
        else:
            nw = size[0]
            nh = int(nw * im_ratio)
        scale = nh / img.shape[0]
        canvas = np.zeros((size[1], size[0], 3), dtype=np.uint8)
        canvas[:nh, :nw] = cv2.resize(img, (nw, nh))
        scores_l, boxes_l = self._forward(canvas, self.det_thresh)
        scores = np.vstack(scores_l)
        if not scores.size:
            return np.zeros((0, 5), dtype=np.float32)
        order = scores.ravel().argsort()[::-1]
        boxes = np.vstack(boxes_l) / scale
        pre = np.hstack((boxes, scores)).astype(np.float32, copy=False)[order, :]
        return pre[self._nms(pre), :]


class Landmarks:
    """``2d106det``: 106 Punkte je Gesicht."""

    def __init__(self, path: Path, providers: list[str]):
        self.session = _session(path, providers)
        inp = self.session.get_inputs()[0]
        self.input_name = inp.name
        self.size = int(inp.shape[2])
        self.mean, self.std = MEAN, STD
        self.output_names = [o.name for o in self.session.get_outputs()]
        self.n = self.session.get_outputs()[0].shape[1] // 2

    def get(self, img: np.ndarray, bbox) -> np.ndarray:
        aimg, m = _crop(img, bbox, self.size)
        blob = cv2.dnn.blobFromImage(aimg, 1.0 / self.std, (self.size, self.size),
                                     (self.mean,) * 3, swapRB=True)
        pred = self.session.run(self.output_names, {self.input_name: blob})[0][0]
        pred = pred.reshape((-1, 2))
        if self.n < pred.shape[0]:
            pred = pred[-self.n:, :]
        pred = (pred + 1) * (self.size // 2)
        inv = cv2.invertAffineTransform(m)
        return (pred @ inv[:, :2].T + inv[:, 2]).astype(np.float32)


class GenderAge:
    """``genderage``: Geschlecht und Alter (ganze Jahre)."""

    def __init__(self, path: Path, providers: list[str]):
        self.session = _session(path, providers)
        inp = self.session.get_inputs()[0]
        self.input_name = inp.name
        self.size = int(inp.shape[2])
        self.mean, self.std = MEAN, STD
        self.output_names = [o.name for o in self.session.get_outputs()]

    def get(self, img: np.ndarray, bbox) -> tuple[int, int]:
        aimg, _m = _crop(img, bbox, self.size)
        blob = cv2.dnn.blobFromImage(aimg, 1.0 / self.std, (self.size, self.size),
                                     (self.mean,) * 3, swapRB=True)
        pred = self.session.run(self.output_names, {self.input_name: blob})[0][0]
        return int(np.argmax(pred[:2])), int(np.round(pred[2] * 100))
