"""The PixelMatrix fixture uses the negotiated core:3 superset."""
import copy
import json

from pisa_conformance.paths import CATALOG_V2, CATALOG_V3, FIXTURES
from pisa_conformance.validate import CORE_2, CORE_3, server_frame_errors, surface_catalog


def test_pixel_matrix_catalog_is_a_superset_of_core_2():
    v2 = json.loads(CATALOG_V2.read_text())
    v3 = json.loads(CATALOG_V3.read_text())
    assert v3["$id"] == v3["catalogId"] == CORE_3
    assert v3["components"] == v2["components"] | {"PixelMatrix": v3["components"]["PixelMatrix"]}


def test_pixel_matrix_fixture_validates_only_in_core_3():
    frame = json.loads((FIXTURES / "events" / "pixel_matrix.json").read_text())
    assert surface_catalog(frame["event"]["content"]) == CORE_3
    assert server_frame_errors(frame) == []
    old = copy.deepcopy(frame)
    old["event"]["content"]["a2ui_operations"][0]["createSurface"]["catalogId"] = CORE_2
    assert server_frame_errors(old)
