"""Filter 'bewertet' und 'nicht gewaehlt' der Bilderliste: API und MCP-Werkzeug."""
from __future__ import annotations

import json

from test_genres import add_image, con, client  # noqa: F401  (Hilfen und Fixtures)
from test_mcpserver import Pipe


def _seed(con):
    """Sechs Bilder: 1 und 2 bewertet (1 Highlight, 2 ohne Entscheidung), 3 bewertet
    und aussortiert, 4 Vollauswahl ohne Bewertung, 5 und 6 ganz ohne Zeilen."""
    for i in range(1, 7):
        add_image(con, i, sec=i)
    for i in (1, 2, 3):
        con.execute("INSERT INTO score (image_id, emotion, moment, composition) VALUES (?, 5, 5, 5)", (i,))
    for i, tier in ((1, "highlight"), (3, "out"), (4, "full")):
        con.execute("INSERT INTO decision (image_id, tier, source) VALUES (?, ?, 'auto')", (i, tier))
    con.commit()


def _ids(client, **params):
    return sorted(r["id"] for r in client.get("/api/images", params=params).json())


def test_api_scored_liefert_genau_die_bilder_mit_bewertung(client, con):
    _seed(con)
    assert _ids(client, scored="true") == [1, 2, 3]
    assert _ids(client, scored="false") == [4, 5, 6]
    assert _ids(client) == [1, 2, 3, 4, 5, 6]


def test_api_tier_none_ist_nicht_gewaehlt_und_passt_zur_legende(client, con):
    _seed(con)
    assert _ids(client, tier="none") == [2, 3, 5, 6]
    # 'bewertet, nicht gewaehlt': bewertet minus Highlight minus Vollauswahl.
    assert _ids(client, tier="none", scored="true") == [2, 3]
    assert _ids(client, tier="highlight", scored="true") == [1]
    assert _ids(client, tier="out") == [3]


def test_mcp_list_images_kennt_scored_und_tier_none(client, con, shoot):
    _seed(con)
    schema = {t["name"]: t for t in Pipe().send("tools/list")[0]["result"]["tools"]}["list_images"]
    props = schema["inputSchema"]["properties"]
    assert props["scored"]["type"] == "boolean" and "none" in props["tier"]["enum"]

    def total(**args):
        reply, = Pipe().send("tools/call", {"name": "list_images",
                                            "arguments": {"shoot": str(shoot), **args}})
        assert not reply["result"]["isError"], reply
        out = json.loads(reply["result"]["content"][0]["text"])
        return out["total"], sorted(i["id"] for i in out["images"])

    assert total(scored=True) == (3, [1, 2, 3])
    assert total(scored=False) == (3, [4, 5, 6])
    assert total(scored=True, tier="none") == (2, [2, 3])
