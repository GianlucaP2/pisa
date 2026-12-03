"""The GlyphMatrix fixture uses the negotiated core:4 superset."""
import copy
import json

from pisa_conformance.paths import CATALOG_V2, CATALOG_V4, FIXTURES
from pisa_conformance.validate import CORE_2, CORE_4, server_frame_errors, surface_catalog


def test_glyph_matrix_catalog_is_a_superset_of_core_2():
    v2 = json.loads(CATALOG_V2.read_text())
    v3 = json.loads(CATALOG_V4.read_text())
    assert v3["$id"] == v3["catalogId"] == CORE_4
    assert v3["components"] == v2["components"] | {"GlyphMatrix": v3["components"]["GlyphMatrix"]}


def test_glyph_matrix_fixture_validates_only_in_core_3():
    frame = json.loads((FIXTURES / "events" / "glyph_matrix.json").read_text())
    assert surface_catalog(frame["event"]["content"]) == CORE_4
    assert server_frame_errors(frame) == []
    old = copy.deepcopy(frame)
    old["event"]["content"]["a2ui_operations"][0]["createSurface"]["catalogId"] = CORE_2
    assert server_frame_errors(old)
