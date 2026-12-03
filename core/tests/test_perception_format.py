"""The observation format: the schema, canonical JSON, the ids, `validate` and the validator command.

Each rule of `validate` has one mutation of a worked example that gives exactly its code at its pointer."""

import copy
import hashlib
import json
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any, get_args

import pytest
from jsonschema import Draft202012Validator

from pisa.catalog import BUILTIN_ROOT, Catalog, CatalogError, load
from pisa.catalog.models import AccountClass, Channel
from pisa.perception import schema_check
from pisa.perception.observation import (
    Problem,
    canonical,
    channel_class,
    observation_id,
    part_digest,
    schema,
    segment_id,
    validate,
)
from pisa.perception.validate import main
from tests.perception_examples import EXAMPLES, FRAGS, RFC6901, digest, frag, fresh, seal

GOLDEN_IDS = {
    "a_order_mail": "sha256:f30e427c67697c62662f36bcf4a0650054a2c827e0f618e38d56d2ee94cd6e65",
    "b_chat_turn": "sha256:8cbf8fe3ec356bbbca9d5ae249a9d453ffcbeceea5a65a9a431243977c6f050c",
    "c_calendar_event": "sha256:e8f7bd618651ae0269979add5b26f54022f29aaf90c92e6c8c20abf0e94b11fd",
    "c_calendar_update": "sha256:4ac6248384878df7d33c28069f922cfe8961fa900a78a31099d85f88f45fcb64",
    "d_photo_glance": "sha256:f8d820e69249f59c64e38fa20981ef002ec6f8d0d7e5d89b5c14c657841331d7",
    "e_voice_note": "sha256:126ea31755f4f2ea8160c88d1bd50cd58c4f56e19a3e1eba10246400d52b5050",
    "f_invoice_mail": "sha256:c13c2ea1db15f1dbb1199e3ea3de9e02fa0cc696bf134920f75c8374c3193bba",
    "g_courier_status": "sha256:b35c828bea67d79105967af2204d98dfcf1648aa1e6d98396028798566571649",
}


@pytest.fixture(scope="module")
def catalog() -> Catalog:
    return load()


def codes(obs: dict[str, Any], catalog: Catalog) -> list[tuple[str, str]]:
    return [(p.code, p.pointer) for p in validate(obs, catalog)]


# -- the schema --------------------------------------------------------------------------------------------


def test_the_packaged_schema_is_a_valid_2020_12_schema() -> None:
    Draft202012Validator.check_schema(schema())
    assert schema()["$id"] == "urn:pisa:schema:observation:1"
    assert schema()["$schema"] == "https://json-schema.org/draft/2020-12/schema"


def test_the_schema_is_the_spec_s_schema() -> None:
    """Spot checks of what the format rests on: the enums and the filter rule."""
    s = schema()
    defs = s["$defs"]
    assert s["properties"]["data"]["properties"]["privacy"]["properties"]["cloud"]["enum"] == [
        "never",
        "consent",
        "codes_only",
        "allowed",
    ]
    assert defs["part"]["properties"]["fidelity"]["enum"] == ["source", "rendition", "decoded", "reading"]
    assert defs["segment"]["properties"]["origin"]["enum"][:2] == ["new", "quoted"]
    assert (
        s["properties"]["data"]["allOf"][0]["if"]["properties"]["sense"]["pattern"] == "^(photo|video|audio)"
    )


# -- canonical JSON and ids --------------------------------------------------------------------------------


def test_canonical_json_is_rfc_8785_for_its_number_cases() -> None:
    # The sample of RFC 8785 section 3.2.2, and its published canonical form.
    sample = json.loads(
        r'{"numbers": [333333333.33333329, 1E30, 4.50, 2e-3, 0.000000000000000000000000001],'
        r' "string": "\u20ac$\u000F\u000aA\u0027\u0042\u0022\u005c\\\"\/",'
        r' "literals": [null, true, false]}'
    )
    assert canonical(sample) == (
        '{"literals":[null,true,false],"numbers":[333333333.3333333,1e+30,4.5,0.002,1e-27],'
        r'"string":"€$\u000f\nA' + "'" + r'B\"\\\\\"/"}'
    )
    edge = [100.0, 1e21, 1e-7, 0.000001, 123456789012345680000.0, -0.0, 5e-324, 1.7976931348623157e308, -1.5]
    assert (
        canonical(edge)
        == "[100,1e+21,1e-7,0.000001,123456789012345680000,0,5e-324,1.7976931348623157e+308,-1.5]"
    )
    assert canonical({"b": [1, {"y": 1, "x": 2}], "a": ""}) == '{"a":"","b":[1,{"x":2,"y":1}]}'


def test_canonical_json_sorts_keys_by_utf16_code_unit() -> None:
    # U+1F600 is the surrogate pair D83D DE00, which sorts before U+FF5E; by code point it would sort after.
    tilde, grin = chr(0xFF5E), chr(0x1F600)
    assert canonical({tilde: 1, grin: 2}) == f'{{"{grin}":2,"{tilde}":1}}'


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 2**53, "\ud800", {1: 2}, b"x"])
def test_canonical_json_refuses_what_it_does_not_cover(bad: object) -> None:
    with pytest.raises(ValueError):
        canonical(bad)


def test_part_digest_has_three_forms() -> None:
    blob = {"id": "p1", "blob": {"mediaType": "image/png", "digest": digest("x"), "size": 1}}
    assert part_digest(blob) == digest("x")
    text = part_digest({"text": "café\nx"})
    assert text == part_digest({"text": "café\r\nx"}) == part_digest({"text": "café\rx"})
    assert text == "sha256:" + hashlib.sha256("caf\u00e9\nx".encode()).hexdigest()
    assert part_digest({"json": {"b": 1, "a": 2}}) == part_digest({"json": {"a": 2, "b": 1}})
    assert part_digest({"json": {"a": 1}}) != part_digest({"json": {"a": 2}})


@pytest.mark.parametrize("name", sorted(EXAMPLES))
def test_the_fixture_ids_are_golden(name: str) -> None:
    obs = fresh(name)
    assert obs["id"] == GOLDEN_IDS[name]
    data = obs["data"]
    assert obs["id"] == observation_id(
        obs["source"], obs["subject"], data["ref"]["revision"], data["parts"], data["channel"]
    )


def test_the_id_depends_on_source_subject_revision_parts_and_channel_only() -> None:
    obs = fresh("b_chat_turn")
    data = obs["data"]
    parts = data["parts"]
    base = observation_id(obs["source"], obs["subject"], "", parts, "chat")
    assert base == obs["id"]
    assert observation_id("pisa:chat/app-2", obs["subject"], "", parts, "chat") != base
    assert observation_id(obs["source"], "turn-0008", "", parts, "chat") != base
    assert observation_id(obs["source"], obs["subject"], "1", parts, "chat") != base
    assert observation_id(obs["source"], obs["subject"], "", [], "chat") != base
    # one mail through two channels is two observations: the channel is in the id
    assert observation_id(obs["source"], obs["subject"], "", parts, "api") != base
    other = copy.deepcopy(parts)
    other[0]["lang"] = "it"  # not content: not in the id
    assert observation_id(obs["source"], obs["subject"], "", other, "chat") == base
    obs["data"]["account_class"] = "work"  # the class is not hashed
    assert observation_id(obs["source"], obs["subject"], "", parts, "chat") == base


def test_the_calendar_update_points_at_the_first_observation() -> None:
    assert fresh("c_calendar_update")["data"]["ref"]["supersedes"] == fresh("c_calendar_event")["id"]


def test_segment_ids_are_golden_and_follow_the_selector() -> None:
    obs = fresh("a_order_mail")
    s3, s4 = (s["selector"] for s in obs["data"]["segments"][2:])
    assert (
        segment_id(obs["id"], "p2", s3) == "0767bb6226579238939c9656e7c5a96e42302b5ce6644f041d6df179f6c67cfd"
    )
    assert (
        segment_id(obs["id"], "p2", s4) == "7d1832d5ba0bc515cb31ce6d0469dab25e02087be7043185415fef133e945bc7"
    )
    assert segment_id(obs["id"], "p2", s3) == segment_id(obs["id"], "p2", json.loads(json.dumps(s3)))
    assert segment_id(obs["id"], "p1", s3) != segment_id(obs["id"], "p2", s3)
    assert re.fullmatch(r"[0-9a-f]{64}", segment_id(obs["id"], "p2", s4))


# -- the worked examples -----------------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(EXAMPLES))
def test_every_worked_example_validates_clean(name: str, catalog: Catalog) -> None:
    obs = fresh(name)
    assert validate(obs, catalog) == []
    assert not schema_check.check(schema(), obs)
    assert Draft202012Validator(schema()).is_valid(obs)


def test_until_may_shorten_a_class_and_a_boundless_class_takes_any_date(catalog: Catalog) -> None:
    obs = fresh("a_order_mail")
    obs["data"]["retention"]["until"] = "2026-11-20T00:00:00Z"
    assert validate(seal(obs), catalog) == []
    obs = fresh("c_calendar_event")
    obs["data"]["retention"]["until"] = "2031-01-01T00:00:00Z"
    assert validate(seal(obs), catalog) == []


# -- one mutation per rule ---------------------------------------------------------------------------------


def _set(path: str, value: Any) -> Callable[[dict[str, Any]], None]:
    def go(obs: dict[str, Any]) -> None:
        node: Any = obs
        *head, last = path.split("/")
        for token in head:
            node = node[int(token)] if isinstance(node, list) else node[token]
        if isinstance(node, list):
            node[int(last)] = value
        else:
            node[last] = value

    return go


def _drop(path: str) -> Callable[[dict[str, Any]], None]:
    def go(obs: dict[str, Any]) -> None:
        node: Any = obs
        *head, last = path.split("/")
        for token in head:
            node = node[int(token)] if isinstance(node, list) else node[token]
        del node[last]

    return go


def _seg(i: int, **change: Any) -> Callable[[dict[str, Any]], None]:
    def go(obs: dict[str, Any]) -> None:
        obs["data"]["segments"][i].update(change)

    return go


def _selector(i: int, selector: Any) -> Callable[[dict[str, Any]], None]:
    return _seg(i, selector=selector)


def _alt(i: int, j: int, **change: Any) -> Callable[[dict[str, Any]], None]:
    def go(obs: dict[str, Any]) -> None:
        obs["data"]["segments"][i]["selector"][j].update(change)

    return go


def _tp(start: int, end: int) -> dict[str, Any]:
    return {"type": "TextPositionSelector", "start": start, "end": end}


def _id_of_part(obs: dict[str, Any]) -> None:
    obs["data"]["parts"].append(copy.deepcopy(obs["data"]["parts"][0]))


# (name, example, mutation, expected [(code, pointer)], reseal)
MUTATIONS: list[tuple[str, str, Callable[[dict[str, Any]], None], list[tuple[str, str]], bool]] = [
    # the JSON Schema
    ("schema_required", "b_chat_turn", _drop("data/adapter"), [("schema_required", "/data/adapter")], True),
    (
        "schema_required_channel",
        "b_chat_turn",
        _drop("data/channel"),
        [("schema_required", "/data/channel")],
        True,
    ),
    (
        "schema_required_account_class",
        "b_chat_turn",
        _drop("data/account_class"),
        [("schema_required", "/data/account_class")],
        True,
    ),
    (
        "channel_outside_the_enum",
        "b_chat_turn",
        _set("data/channel", "gmail_imap"),
        [("schema_enum", "/data/channel")],
        True,
    ),
    (
        "account_class_outside_the_enum",
        "b_chat_turn",
        _set("data/account_class", "shared"),
        [("schema_enum", "/data/account_class")],
        True,
    ),
    (
        "channel_the_sense_does_not_list",
        "b_chat_turn",
        _set("data/channel", "imap_owned"),
        [("channel_not_allowed", "/data/channel")],
        True,
    ),
    (
        "mail_channel_on_a_calendar",
        "c_calendar_event",
        _set("data/channel", "takeout_import"),
        [("channel_not_allowed", "/data/channel")],
        True,
    ),
    (
        "work_is_disabled",
        "a_order_mail",
        _set("data/account_class", "work"),
        [("account_class_disabled", "/data/account_class")],
        True,
    ),
    (
        "a_channel_changed_without_a_new_id",
        "a_order_mail",
        _set("data/channel", "imap_owned"),
        [("id_mismatch", "/id")],
        False,
    ),
    ("schema_additional", "b_chat_turn", _set("colour", "red"), [("schema_additional", "")], True),
    (
        "schema_enum",
        "b_chat_turn",
        _set("data/actor/role", "robot"),
        [("schema_enum", "/data/actor/role")],
        True,
    ),
    ("schema_const", "b_chat_turn", _set("specversion", "2.0"), [("schema_const", "/specversion")], True),
    ("schema_pattern", "b_chat_turn", _set("type", "obs.chat"), [("schema_pattern", "/type")], True),
    (
        "schema_type",
        "b_chat_turn",
        _set("data/parts/0/text", 7),
        [("schema_type", "/data/parts/0/text")],
        True,
    ),
    ("schema_format", "b_chat_turn", _set("time", "yesterday"), [("schema_format", "/time")], True),
    (
        "schema_minimum",
        "d_photo_glance",
        _set("data/privacy/filter/regions", -1),
        [("schema_minimum", "/data/privacy/filter/regions")],
        True,
    ),
    ("schema_min_items", "b_chat_turn", _set("data/parts", []), [("schema_min_items", "/data/parts")], True),
    (
        "schema_max_items",
        "e_voice_note",
        _set("data/descriptions/0/align/0", [0, 1, 2, 3, 4]),
        [("schema_max_items", "/data/descriptions/0/align/0")],
        True,
    ),
    (
        "schema_one_of",
        "b_chat_turn",
        _set("data/parts/0/json", {}),
        [("schema_one_of", "/data/parts/0")],
        True,
    ),
    (
        "photo_without_filter",
        "d_photo_glance",
        _drop("data/privacy/filter"),
        [("schema_required", "/data/privacy/filter")],
        True,
    ),
    (
        "photo_people_none_possible",
        "d_photo_glance",
        _set("data/privacy/people", "none_possible"),
        [("schema_enum", "/data/privacy/people")],
        True,
    ),
    # the format rules
    (
        "time_mismatch",
        "b_chat_turn",
        _set("time", "2026-11-13T07:02:12Z"),
        [("time_mismatch", "/time")],
        True,
    ),
    (
        "adapter_ingested",
        "b_chat_turn",
        _set("data/times/ingested", "2026-11-13T07:02:13Z"),
        [("adapter_ingested", "/data/times/ingested")],
        True,
    ),
    (
        "adapter_trust_level",
        "b_chat_turn",
        _set("data/trust/level", "owner_proven"),
        [("adapter_trust_level", "/data/trust/level")],
        True,
    ),
    (
        "duplicate_part_id",
        "a_order_mail",
        lambda o: o["data"]["parts"].append(copy.deepcopy(o["data"]["parts"][0])),
        [("duplicate_id", "/data/parts/2/id")],
        True,
    ),
    (
        "duplicate_segment_id",
        "a_order_mail",
        _seg(1, id="s1"),
        [("duplicate_id", "/data/segments/1/id")],
        True,
    ),
    (
        "duplicate_description_id",
        "d_photo_glance",
        lambda o: o["data"]["descriptions"][1].update(id="d1"),
        [("duplicate_id", "/data/descriptions/1/id")],
        True,
    ),
    (
        "unresolved_segment_part",
        "a_order_mail",
        _seg(0, part="p9"),
        [("unresolved_ref", "/data/segments/0/part")],
        True,
    ),
    (
        "unresolved_description_segment",
        "d_photo_glance",
        lambda o: o["data"]["descriptions"][0].update(segment="s9"),
        [("unresolved_ref", "/data/descriptions/0/segment")],
        True,
    ),
    (
        "unresolved_derived_from",
        "f_invoice_mail",
        _set("data/parts/3/derived_from", "p9"),
        [("unresolved_ref", "/data/parts/3/derived_from")],
        True,
    ),
    (
        "unresolved_parent",
        "f_invoice_mail",
        _set("data/parts/2/parent", "p9"),
        [("unresolved_ref", "/data/parts/2/parent")],
        True,
    ),
    (
        "text_not_normalised",
        "b_chat_turn",
        lambda o: o["data"]["parts"][0].update(text=o["data"]["parts"][0]["text"] + "\r\n"),
        [("text_not_normalised", "/data/parts/0/text")],
        True,
    ),
    (
        "selector_end_past_text",
        "b_chat_turn",
        _selector(0, _tp(0, 82)),
        [("selector_range", "/data/segments/0/selector")],
        True,
    ),
    (
        "selector_start_after_end",
        "b_chat_turn",
        _selector(0, _tp(5, 4)),
        [("selector_range", "/data/segments/0/selector")],
        True,
    ),
    (
        "selector_range_in_alternative",
        "a_order_mail",
        _alt(2, 0, start=0, end=9999),
        [("selector_range", "/data/segments/2/selector/0")],
        True,
    ),
    (
        "quote_differs_from_span",
        "a_order_mail",
        _alt(2, 1, exact="Your order LO-48214 is confirmed: Arco desk lamp, brass, €89.00."),
        [("selector_quote_mismatch", "/data/segments/2/selector/1")],
        True,
    ),
    (
        "quote_prefix_differs",
        "a_order_mail",
        _alt(2, 1, prefix="Hello "),
        [("selector_quote_mismatch", "/data/segments/2/selector/1")],
        True,
    ),
    (
        "quote_alone_not_in_text",
        "b_chat_turn",
        _selector(0, {"type": "TextQuoteSelector", "exact": "a green chair"}),
        [("selector_quote_mismatch", "/data/segments/0/selector")],
        True,
    ),
    (
        "text_selector_on_a_blob",
        "d_photo_glance",
        _selector(0, _tp(0, 1)),
        [("selector_part_kind", "/data/segments/0/selector")],
        True,
    ),
    (
        "pointer_on_a_text_part",
        "b_chat_turn",
        _selector(0, frag(RFC6901, "/title")),
        [("selector_part_kind", "/data/segments/0/selector")],
        True,
    ),
    (
        "media_fragment_on_a_record",
        "g_courier_status",
        _selector(0, frag(FRAGS, "t=0,1")),
        [("selector_part_kind", "/data/segments/0/selector")],
        True,
    ),
    (
        "byte_range_past_blob",
        "d_photo_glance",
        _selector(0, {"type": "DataPositionSelector", "start": 0, "end": 412067}),
        [("selector_range", "/data/segments/0/selector")],
        True,
    ),
    (
        "t_backwards",
        "e_voice_note",
        _selector(0, frag(FRAGS, "t=5.8,0.2")),
        [("selector_fragment", "/data/segments/0/selector")],
        True,
    ),
    (
        "xywh_zero_width",
        "d_photo_glance",
        _selector(1, frag(FRAGS, "xywh=pixel:1,2,0,4")),
        [("selector_fragment", "/data/segments/1/selector")],
        True,
    ),
    (
        "xywh_percent_beyond_100",
        "d_photo_glance",
        _selector(0, frag(FRAGS, "xywh=percent:50,0,60,100")),
        [("selector_fragment", "/data/segments/0/selector")],
        True,
    ),
    (
        "xywh_fractional_pixels",
        "d_photo_glance",
        _selector(1, frag(FRAGS, "xywh=pixel:1.5,2,3,4")),
        [("selector_fragment", "/data/segments/1/selector")],
        True,
    ),
    (
        "page_zero",
        "f_invoice_mail",
        _selector(5, frag("http://tools.ietf.org/rfc/rfc3778", "page=0")),
        [("selector_fragment", "/data/segments/5/selector")],
        True,
    ),
    (
        "pointer_does_not_resolve",
        "c_calendar_event",
        _selector(0, frag(RFC6901, "/nothing/here")),
        [("selector_fragment", "/data/segments/0/selector")],
        True,
    ),
    (
        "pointer_badly_escaped",
        "c_calendar_event",
        _selector(0, frag(RFC6901, "/a~2b")),
        [("selector_fragment", "/data/segments/0/selector")],
        True,
    ),
    (
        "refined_fragment_is_checked",
        "d_photo_glance",
        _selector(1, {**frag(FRAGS, "xywh=pixel:1,2,3,4"), "refinedBy": frag(FRAGS, "xywh=pixel:1,2,0,0")}),
        [("selector_fragment", "/data/segments/1/selector/refinedBy")],
        True,
    ),
    (
        "sense_unknown",
        "b_chat_turn",
        lambda o: o["data"].update(sense="fax"),
        [("sense_unknown", "/data/sense")],
        True,
    ),
    (
        "type_names_another_sense",
        "b_chat_turn",
        _set("type", "pisa.obs.mail.turn"),
        [("type_mismatch", "/type")],
        True,
    ),
    (
        "record_unknown",
        "b_chat_turn",
        _set("type", "pisa.obs.chat.message"),
        [("record_unknown", "/type")],
        True,
    ),
    (
        "record_with_a_dot",
        "b_chat_turn",
        _set("type", "pisa.obs.chat.turn.x"),
        [("record_unknown", "/type")],
        True,
    ),
    (
        "retention_class_unknown",
        "b_chat_turn",
        _set("data/retention/class", "forever"),
        [("retention_class_unknown", "/data/retention/class")],
        True,
    ),
    (
        "retention_class_graph_only",
        "b_chat_turn",
        _set("data/retention/class", "owner_confirmed"),
        [("retention_class_unknown", "/data/retention/class")],
        True,
    ),
    (
        "until_lengthens",
        "a_order_mail",
        _set("data/retention/until", "2026-12-12T08:14:10Z"),
        [("retention_until_lengthens", "/data/retention/until")],
        True,
    ),
    (
        "until_lengthens_media",
        "d_photo_glance",
        _set("data/retention/until", "2026-12-17T17:40:13+00:00"),
        [("retention_until_lengthens", "/data/retention/until")],
        True,
    ),
    (
        "cloud_above_calendar_ceiling",
        "c_calendar_event",
        _set("data/privacy/cloud", "allowed"),
        [("cloud_above_ceiling", "/data/privacy/cloud")],
        True,
    ),
    (
        "cloud_above_photo_ceiling",
        "d_photo_glance",
        _set("data/privacy/cloud", "consent"),
        [("cloud_above_ceiling", "/data/privacy/cloud")],
        True,
    ),
    (
        "json_part_not_canonical",
        "c_calendar_event",
        _set("data/parts/0/json/sequence", 2**60),
        [("part_not_canonical", "/data/parts")],
        True,
    ),
    ("id_mismatch", "b_chat_turn", _set("id", "sha256:" + "a" * 64), [("id_mismatch", "/id")], False),
    (
        "content_changed_without_a_new_id",
        "a_order_mail",
        _set("data/parts/0/text", "Re: Pickup point? Order LO-48214 confirmed"),
        [("id_mismatch", "/id")],
        False,
    ),
]


@pytest.mark.parametrize(
    ("name", "example", "mutate", "expected", "reseal"), MUTATIONS, ids=[m[0] for m in MUTATIONS]
)
def test_one_mutation_gives_exactly_its_code(
    name: str,
    example: str,
    mutate: Callable[[dict[str, Any]], None],
    expected: list[tuple[str, str]],
    reseal: bool,
    catalog: Catalog,
) -> None:
    obs = fresh(example)
    mutate(obs)
    if reseal:
        try:
            seal(obs)
        except (KeyError, TypeError, ValueError, AttributeError):
            pass  # a part the id cannot be computed from: the schema or `part_not_canonical` says so
    assert sorted(codes(obs, catalog)) == sorted(expected)


def test_the_checker_agrees_with_the_reference_library_on_every_mutation() -> None:
    reference = Draft202012Validator(schema())
    skip = {
        "schema_format",
        "json_part_not_canonical",
    }  # formats are not asserted by the reference by default
    for name, example, mutate, _, _ in MUTATIONS:
        if name in skip:
            continue
        obs = fresh(example)
        mutate(obs)
        assert reference.is_valid(obs) == (not schema_check.check(schema(), obs)), name


def test_a_problem_never_carries_text_from_the_observation(catalog: Catalog) -> None:
    obs = fresh("b_chat_turn")
    obs["SECRET-KEY-NAME"] = "SECRET-VALUE"
    obs["data"]["actor"]["SECRET-NESTED"] = 1
    obs["data"]["parts"][0]["lang"] = 5
    problems = validate(obs, catalog)
    assert problems
    assert "SECRET" not in " ".join(str(p) for p in problems)


def test_a_sense_that_demands_a_filter_in_the_catalog_is_checked(tmp_path: Path) -> None:
    root = tmp_path / "catalog"
    shutil.copytree(BUILTIN_ROOT, root, ignore=shutil.ignore_patterns("__pycache__"))
    path = root / "senses" / "chat.toml"
    path.write_text(
        path.read_text().replace(
            'cloud = "allowed", people = "owner_only" }',
            'cloud = "never", people = "owner_only", filter = "required" }',
        )
    )
    custom = load([root])
    obs = fresh("b_chat_turn")
    obs["data"]["privacy"]["cloud"] = "never"
    assert [(p.code, p.pointer) for p in validate(obs, custom)] == [("filter_required", "/data/privacy")]
    obs["data"]["privacy"]["filter"] = {"name": "edge.people_mask", "version": "2", "result": "clean"}
    assert validate(seal(obs), custom) == []


def _catalog_copy(tmp_path: Path) -> Path:
    root = tmp_path / "catalog"
    shutil.copytree(BUILTIN_ROOT, root, ignore=shutil.ignore_patterns("__pycache__"))
    return root


def test_the_schema_enums_are_the_catalog_s(catalog: Catalog) -> None:
    props = schema()["properties"]["data"]["properties"]
    assert tuple(props["channel"]["enum"]) == get_args(Channel)
    assert tuple(props["account_class"]["enum"]) == get_args(AccountClass)
    assert {c for s in catalog.senses.values() for c in s.source.channels} <= set(get_args(Channel))


def test_work_is_off_in_every_catalog_sense_and_on_only_where_a_sense_lists_it(
    tmp_path: Path, catalog: Catalog
) -> None:
    assert all(s.source.account_classes == ("personal",) for s in catalog.senses.values())
    root = _catalog_copy(tmp_path)
    path = root / "senses" / "chat.toml"
    path.write_text(
        path.read_text().replace(
            'channels = ["chat"]', 'channels = ["chat"], account_classes = ["personal", "work"]'
        )
    )
    obs = fresh("b_chat_turn")
    obs["data"]["account_class"] = "work"
    assert codes(seal(obs), catalog) == [("account_class_disabled", "/data/account_class")]
    assert validate(obs, load([root])) == []


def test_a_channel_gives_a_sense_another_retention_class_by_the_catalog(
    tmp_path: Path, catalog: Catalog
) -> None:
    root = _catalog_copy(tmp_path)
    path = root / "retention.toml"
    path.write_text(path.read_text() + '\n[channels.chat.classes]\nchat = "audio_short"\n')
    custom = load([root])
    obs = fresh("b_chat_turn")  # class owner_statement, the sense's own
    assert codes(obs, catalog) == []
    assert codes(obs, custom) == [("retention_class_channel", "/data/retention/class")]
    obs["data"]["retention"]["class"] = "audio_short"
    assert validate(seal(obs), custom) == []
    assert channel_class(custom, "chat", "chat") == "audio_short"
    assert (
        channel_class(custom, "mail", "imap_owned") is None and channel_class(catalog, "chat", "chat") is None
    )


@pytest.mark.parametrize(
    ("table", "code"),
    [
        ('[channels.chat.classes]\nfax = "audio_short"\n', "unknown_sense"),
        ('[channels.imap_owned.classes]\nchat = "audio_short"\n', "channel_not_allowed"),
        ('[channels.chat.classes]\nchat = "no_such_class"\n', "unknown_retention_class"),
        ('[channels.chat.classes]\nchat = "owner_confirmed"\n', "graph_only_retention_class"),
        ('[channels.carrier_pigeon.classes]\nchat = "audio_short"\n', "bad_value"),
    ],
)
def test_the_loader_refuses_a_channel_retention_that_names_nothing_real(
    tmp_path: Path, table: str, code: str
) -> None:
    root = _catalog_copy(tmp_path)
    path = root / "retention.toml"
    path.write_text(path.read_text() + "\n" + table)
    with pytest.raises(CatalogError) as err:
        load([root])
    assert code in {p.code for p in err.value.problems}


def test_a_sense_must_list_a_channel(tmp_path: Path) -> None:
    root = _catalog_copy(tmp_path)
    path = root / "senses" / "chat.toml"
    path.write_text(path.read_text().replace(', channels = ["chat"]', ""))
    with pytest.raises(CatalogError):
        load([root])


# -- the validator command ---------------------------------------------------------------------------------


def _write(tmp_path: Path, name: str, *observations: dict[str, Any]) -> Path:
    path = tmp_path / name
    path.write_text("\n".join(json.dumps(o) for o in observations) + "\n", encoding="utf-8")
    return path


def test_the_command_is_quiet_and_exits_0_on_whole_observations(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = _write(tmp_path, "good.jsonl", *(fresh(n) for n in sorted(EXAMPLES)))
    single = _write(tmp_path, "one.json", fresh("b_chat_turn"))
    assert main([str(good), str(single)]) == 0
    assert capsys.readouterr().out == "0 problem(s) in 9 observation(s) in 2 file(s)\n"


def test_the_command_prints_file_line_code_pointer_and_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = fresh("b_chat_turn")
    bad["data"]["privacy"]["cloud"] = "allowed"
    bad["data"]["actor"]["name"] = "PRIVATE-NAME"
    bad["data"]["actor"]["extra"] = "PRIVATE-VALUE"
    skew = fresh("a_order_mail")
    skew["time"] = "2026-11-12T08:14:10Z"
    path = tmp_path / "mix.jsonl"
    path.write_text(
        json.dumps(fresh("g_courier_status"))
        + "\n\n"
        + json.dumps(skew)
        + "\n{not json\n"
        + json.dumps(bad)
        + "\n"
    )
    assert main([str(path)]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        f"{path}:3 time_mismatch /time",
        f"{path}:4 json_syntax #",
        f"{path}:5 schema_additional /data/actor",
        "3 problem(s) in 4 observation(s) in 1 file(s)",
    ]


def test_the_command_reports_unreadable_files_repeated_keys_and_nonsense(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    twice = tmp_path / "twice.json"
    twice.write_text('{"a": 1, "a": 2}')
    nan = tmp_path / "nan.json"
    nan.write_text('{"a": NaN}')
    arr = tmp_path / "arr.json"
    arr.write_text("[1]")
    gone = tmp_path / "gone.json"
    assert main([str(twice), str(nan), str(arr), str(gone)]) == 1
    assert capsys.readouterr().out.splitlines() == [
        f"{twice}:1 json_duplicate_key #",
        f"{nan}:1 json_constant #",
        f"{arr}:1 schema_type #",
        f"{gone}:0 unreadable #",
        "4 problem(s) in 3 observation(s) in 4 file(s)",
    ]


def test_the_command_without_files_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    assert capsys.readouterr().out == ""


def test_the_module_runs_as_a_script(tmp_path: Path) -> None:
    import subprocess
    import sys

    path = _write(tmp_path, "one.json", fresh("e_voice_note"))
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-m", "pisa.perception.validate", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert (done.returncode, done.stdout) == (0, "0 problem(s) in 1 observation(s) in 1 file(s)\n")


def test_problem_prints_a_root_pointer_as_a_hash() -> None:
    assert str(Problem("json_syntax", "")) == "json_syntax #"
