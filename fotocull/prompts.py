"""Die Texte des Zero-Shot (Stufe 3). Englisch, weil SigLIP 2 damit am besten rechnet;
Aenderungen am Wortlaut aendern den Hash des Satzes und damit das Modell der Bewertung
(``siglip2-zeroshot@<Hash>``), der Cache der Textvektoren legt sich neu an.

Die Muster folgen Facet (``models/tagger.py``, ``models/moment_classifier.py``): je
Label mehrere Beschreibungen, eingesetzt in ``a photo of {desc}``, je Label der beste
Treffer (max-Pooling).
"""

from __future__ import annotations

import hashlib
import json

TEMPLATE = "a photo of {desc}"

TAGS = [
    "kiss", "tears", "laughter", "hug", "dance", "ring", "cake", "speech",
    "group", "portrait", "couple", "detail", "venue", "guest", "child",
    "candid", "posed",
]

# Emotion: Kontrast aus Gefuehl gegen Neutral. Je mehr ein Bild nach den ersten
# aussieht und je weniger nach den zweiten, desto hoeher.
EMOTION_POS = [
    "a person laughing out loud", "a bride crying tears of joy", "a tender embrace",
    "people hugging with joy", "a joyful, emotional wedding moment",
    "a person smiling warmly with happiness",
]
EMOTION_NEG = [
    "a person with a neutral expression", "a photo with no people in it",
    "an empty room", "a close-up of an object",
]

# Moment: erzaehlbare Hochzeitsszenen gegen gestellt oder ruhig.
MOMENT_POS = [
    "a wedding couple kissing", "an exchange of wedding rings", "the first dance of a married couple",
    "cutting the wedding cake", "a person giving a speech", "guests toasting with glasses",
    "the bride throwing the bouquet", "the bride walking down the aisle", "a hug between family members",
]
MOMENT_NEG = [
    "a posed portrait looking at the camera", "a still life of objects", "an empty venue",
    "a static group photo with everybody looking at the camera",
]

# Rolle (siehe zeroshot.role_of): weit gegen nah.
ROLE_WIDE = [
    "a wide establishing shot of a venue", "the exterior of a building", "a landscape view of the location",
    "a wide view of a room with tables and decoration", "a wide shot of a church or a hall full of people",
]
ROLE_DETAIL = [
    "a close-up detail of wedding rings", "a close-up of shoes", "a close-up of flowers",
    "a close-up of table decoration", "a close-up of an object on a table", "a detail of a dress",
    "a close-up of a wedding cake", "a bouquet of flowers", "a single object photographed up close",
]

# Tags: je Tag Beschreibungen; die Schwelle steht in config (zeroshot.tag_threshold),
# einzelne Tags liegen darueber, wo sie sonst zu oft anschlagen.
TAG_VOCAB = {
    "kiss": ["a couple kissing", "a bride and groom kissing"],
    "tears": ["a person crying", "tears of emotion on a face"],
    "laughter": ["people laughing", "a person laughing out loud"],
    "hug": ["people hugging each other"],
    "dance": ["people dancing", "a couple dancing"],
    "ring": ["wedding rings", "putting a ring on a finger", "a close-up of wedding rings on a hand"],
    "cake": ["a wedding cake", "cutting a cake"],
    "speech": ["a person giving a speech with a microphone"],
    "group": ["a large group of people posing together", "a group photo of wedding guests", "a family photo with many people", "a group of people standing together"],
    "portrait": ["a portrait of a person", "a close-up face portrait", "a bride posing alone", "a portrait of a woman in a wedding dress"],
    "couple": ["a bride and groom together", "a couple in wedding clothes"],
    "detail": ["a close-up detail of an object", "wedding decoration details"],
    "venue": ["a wedding venue", "a church interior", "a decorated banquet hall"],
    "guest": ["wedding guests sitting and watching", "guests at a wedding"],
    "child": ["a child", "a small child at a wedding", "kids playing"],
    "candid": ["a candid unposed moment", "people unaware of the camera", "a spontaneous documentary photo of a wedding"],
    "posed": ["a posed photo looking at the camera", "people posing for a photo"],
}
TAG_THRESHOLD: dict[str, float] = {"candid": 0.002, "group": 0.0001, "portrait": 0.0001, "detail": 0.0001}

# Kinder: zweites Signal, wenn kein Gesicht Alter liefert (das Kind schaut weg).
CHILD = ["a child", "a small child or toddler", "a teenager", "children playing", "a flower girl"]
NOT_CHILD = ["a photo with adults only", "a photo with no people"]


def labelled(texts_by_label: dict[str, list[str]]) -> tuple[list[str], list[str]]:
    """Alle Prompts in einer Liste (``a photo of ...`` eingesetzt) und die Zuordnung
    Prompt -> Label."""
    texts, labels = [], []
    for label, descs in texts_by_label.items():
        for d in descs:
            texts.append(TEMPLATE.format(desc=d))
            labels.append(label)
    return texts, labels


def vocabulary() -> dict[str, list[str]]:
    """Alle Gruppen in einem Dict: Label -> Beschreibungen. Die Schluessel tragen die
    Gruppe als Vorsilbe (``emotion+``), damit eine Gruppe ohne Namenskonflikt
    ausgelesen werden kann."""
    v = {"emotion+": EMOTION_POS, "emotion-": EMOTION_NEG, "moment+": MOMENT_POS,
         "moment-": MOMENT_NEG, "role:wide": ROLE_WIDE, "role:detail": ROLE_DETAIL,
         "child+": CHILD, "child-": NOT_CHILD}
    v.update({f"tag:{t}": d for t, d in TAG_VOCAB.items()})
    return v


def prompt_hash() -> str:
    """Kurzer Hash des ganzen Satzes (Texte und Vorlage)."""
    blob = json.dumps({"t": TEMPLATE, "v": vocabulary()}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]
