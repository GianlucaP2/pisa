"""The graph's catalog: node and edge types, event kinds and matters as data, checked on load, frozen, in the
digest; and every refusal a file path, a TOML path and a code."""

import shutil
from pathlib import Path

import pytest

from pisa.catalog import BUILTIN_ROOT, CatalogError, load
from pisa.catalog.acts import CLOSING_ACTS

CATALOG = load()
G = CATALOG.graph


@pytest.fixture
def root(tmp_path: Path) -> Path:
    out = tmp_path / "c"
    shutil.copytree(BUILTIN_ROOT, out, ignore=shutil.ignore_patterns("*.py", "__pycache__"))
    return out


def edit(root: Path, rel: str, old: str, new: str) -> None:
    path = root / rel
    text = path.read_text(encoding="utf-8")
    assert old in text, (rel, old)
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def refused(root: Path) -> set[tuple[str, str, str]]:
    with pytest.raises(CatalogError) as err:
        load([root])
    return {(p.file, p.path, p.code) for p in err.value.problems}


def test_the_builtin_graph_catalog() -> None:
    assert set(G.matters) == {"purchase", "sale", "refund", "appointment", "matter"}
    assert set(G.entity_types) == {
        "org", "person", "product", "thing", "place", "order", "parcel", "booking", "document", "account"
    }  # fmt: skip
    assert len(G.edges) == 12 and G.edges["part_of"].acts and not G.edges["related_to"].acts
    assert G.node_class("event.shipped") == "event" and G.node_class("matter.sale") == "matter"
    assert G.node_type("event.nothing") is None and G.node_type("event.*") is None
    assert G.facets_of("order") == {"order_number": "key", "amount": "attribute"}
    assert G.facets_of("event.order_placed")["order_number"] == "key" and G.facets_of("matter.purchase") == {}
    assert G.matter_of("matter.sale") is G.matters["sale"]
    assert G.matters["sale"].role_types("item") == ("thing", "product")
    assert [m for m, d in G.matters.items() if d.matter.fallback] == ["matter"]
    assert len(G.matters["matter"].rules) == 11


def test_single_valued_facets_are_data() -> None:
    """The contradiction detector's slots: a key that names a thing or an attribute that describes it, as the
    type lists them; an event's are the names every entity type declaring them lists; a matter has none."""
    g = CATALOG.graph
    assert g.single_of("product") == {"gtin", "colour", "material"}
    assert g.single_of("order") == {"order_number", "amount"}
    assert g.single_of("person") == frozenset()  # several addresses and numbers are no contradiction
    assert "when" not in g.single_of("booking")  # a booking's time may move
    assert {"amount", "colour", "tracking_number"} <= g.single_of("event.order_placed")
    assert not {"email", "name", "when"} & g.single_of("event.order_placed")
    assert g.single_of("matter.purchase") == frozenset()
    assert g.single_of("nope") == frozenset()
    for name, decl in g.nodes.items():
        assert all(decl.facets[f] in ("key", "attribute") for f in decl.single), name


def test_every_rule_and_expectation_names_a_declared_event() -> None:
    for m in G.matters.values():
        for rule in m.rules:
            assert rule.event in G.events
            if rule.to in m.state.terminal:
                assert G.events[rule.event].act in CLOSING_ACTS
        for exp in m.expect:
            assert set(exp.event.split("|")) <= set(G.events)


def test_the_old_kinds_carry_over_word_for_word() -> None:
    for pb in CATALOG.playbooks.values():
        for name, kind in pb.kinds.items():
            new = G.events[name]
            assert (new.act, new.author, new.guideline) == (kind.act, kind.author, kind.guideline)
            assert [(e.lang, e.text, e.not_) for e in new.examples] == [
                (e.lang, e.text, e.not_) for e in kind.examples
            ]


@pytest.mark.parametrize(
    ("rel", "old", "new", "where"),
    [
        (
            "matters/purchase/matter.toml",
            'event = "shipped", from',
            'event = "sent", from',
            ("rules.1.event", "undeclared_event"),
        ),
        (
            "matters/purchase/matter.toml",
            'event = "shipped", by',
            'event = "sent", by',
            ("expect.0.event", "undeclared_event"),
        ),
        (
            "matters/purchase/matter.toml",
            'item = "product"',
            'item = "lamp"',
            ("roles.item", "unknown_node_type"),
        ),
        (
            "matters/purchase/matter.toml",
            '"seller.name"]',
            '"seller.colour"]',
            ("expect.0.cues", "undeclared_facet"),
        ),
        (
            "matters/purchase/matter.toml",
            '"seller.name"]',
            '"buyer.name"]',
            ("expect.0.cues", "undeclared_role"),
        ),
        (
            "matters/purchase/matter.toml",
            '"place:home"',
            '"room:home"',
            ("expect.1.cues", "unknown_node_type"),
        ),
        ("matters/purchase/matter.toml", 'by = "seller"', 'by = "buyer"', ("expect.0.by", "undeclared_role")),
        (
            "matters/purchase/matter.toml",
            '"api.courier"]',
            '"api.fax"]',
            ("expect.0.senses", "unknown_sense"),
        ),
        (
            "matters/purchase/matter.toml",
            'window = "P1D/P5D"',
            'window = "soon"',
            ("expect.0.window", "bad_window"),
        ),
        (
            "matters/purchase/matter.toml",
            'binds = ["parcel", "carrier"]',
            'binds = ["courier"]',
            ("rules.1.binds", "undeclared_role"),
        ),
        (
            "matters/purchase/matter.toml",
            'shipped = "carrier"',
            'shipped = "courier"',
            ("state.waiting.shipped", "undeclared_role"),
        ),
        (
            "matters/purchase/matter.toml",
            'node = "matter.purchase"',
            'node = "matter.buy"',
            ("matter.node", "node_not_matter_kind"),
        ),
        (
            "matters/purchase/matter.toml",
            'kind = "purchase"',
            'kind = "buy"',
            ("matter.kind", "name_not_folder"),
        ),
        (
            "matters/purchase/matter.toml",
            'stakes = "money"',
            'stakes = "money", colour = 1',
            ("matter.colour", "unknown_key"),
        ),
        (
            "matters/refund/matter.toml",
            'follows = ["purchase", "sale"]',
            'follows = ["lease"]',
            ("matter.follows", "undeclared_matter"),
        ),
        (
            "matters/sale/matter.toml",
            "reopens = true",
            "reopens = false",
            ("rules.6", "leaves_terminal_without_reopens"),
        ),
        (
            "matters/purchase/matter.toml",
            'event = "cancelled"',
            'event = "owner_promise"',
            ("rules.3.event", "closing_by_act_that_cannot_close"),
        ),
        (  # W7-1: a passive event moves nothing, so no rule names it
            "matters/purchase/matter.toml",
            'event = "cancelled"',
            'event = "request_to_owner"',
            ("passive.2", "passive_event_has_a_rule"),
        ),
        (
            "matters/sale/matter.toml",
            'passive = ["user_reports_sale"',
            'passive = ["no_such_kind", "user_reports_sale"',
            ("passive.0", "undeclared_event"),
        ),
        (
            "matters/purchase/matter.toml",
            'event = "shipped", from = ["@new", "ordered"], to = "shipped"',
            'event = "shipped", from = ["shipped"], to = "shipped"',
            ("state.all.shipped", "state_unreachable"),
        ),
        (
            "matters/sale/matter.toml",
            'stakes = "money"',
            'stakes = "money", fallback = true',
            ("matter.fallback", "need_exactly_one_fallback"),
        ),
        ("types/edges.toml", 'to = ["place"]', 'to = ["room"]', ("located_at.to", "unknown_node_type")),
        (
            "types/edges.toml",
            'role        = { from = ["matter"]',
            'role        = { from = ["event"]',
            ("role.label", "role_needs_a_matter"),
        ),
        (
            "types/nodes.toml",
            'class = "matter" }',
            'class = "entity" }',
            ("matter.*", "template_class_differs"),
        ),
        (
            "types/nodes.toml",
            'tracking_number = "key"',
            'tracking_number = "key", name = "attribute"',
            ("parcel.facets.name", "facet_strength_differs"),
        ),
        (
            "types/nodes.toml",
            'single = ["iban"]',
            'single = ["iban", "colour"]',
            ("account.single.colour", "undeclared_facet"),
        ),
        (
            "types/nodes.toml",
            'single = ["vat_id"]',
            'single = ["name"]',
            ("org.single.name", "single_needs_key_or_attribute"),
        ),
        (
            "types/nodes.toml",
            'org      = { class = "entity"',
            'org      = { class = "event"',
            ("org", "only_entities_are_named_types"),
        ),
        ("types/events/shipped.toml", 'act = "report_done"', 'act = "ship"', ("act", "bad_value")),
        (
            "types/events/shipped.toml",
            "guideline = ",
            'colour = "red"\nguideline = ',
            ("colour", "unknown_key"),
        ),
    ],
)
def test_a_broken_graph_catalog_is_refused_with_its_path_and_code(
    root: Path, rel: str, old: str, new: str, where: tuple[str, str]
) -> None:
    edit(root, rel, old, new)
    problems = refused(root)
    assert (rel, *where) in problems, problems


def test_a_stray_file_and_a_missing_template(root: Path) -> None:
    (root / "types" / "events" / "notes.txt").write_text("x")
    (root / "matters" / "loose.toml").write_text("x")
    problems = {(f, c) for f, _, c in refused(root)}
    assert {
        ("types/events/notes.txt", "unexpected_entry"),
        ("matters/loose.toml", "unexpected_entry"),
    } <= problems
    (root / "types" / "events" / "notes.txt").unlink()
    (root / "matters" / "loose.toml").unlink()
    edit(root, "types/nodes.toml", '"event.*"', '"event.x"')
    assert ("types/nodes.toml", "event.*", "missing_template") in refused(root)


def test_a_second_root_adds_a_matter_and_an_event_kind(root: Path, tmp_path: Path) -> None:
    extra = tmp_path / "extra"
    (extra / "types" / "events").mkdir(parents=True)
    (extra / "matters" / "bill").mkdir(parents=True)
    (extra / "types" / "events" / "bill_issued.toml").write_text(
        'act = "request"\nauthor = "counterpart"\nguideline = "A bill to pay arrived."\n'
    )
    (extra / "matters" / "bill" / "matter.toml").write_text(
        'matter = { kind = "bill", node = "matter.bill", identity = "key", stakes = "money" }\n'
        'state = { all = ["due", "paid"], terminal = { paid = "done" } }\n'
        'roles = { issuer = "org", invoice = "document" }\n'
        'rules = [ { event = "bill_issued", from = ["@new"], to = "due" },\n'
        '          { event = "paid", from = ["due"], to = "paid" } ]\n'
    )
    cat = load([root, extra])
    assert "bill" in cat.graph.matters and cat.graph.node_class("event.bill_issued") == "event"
    assert cat.digest.matters != load([root]).digest.matters
    shutil.copy(
        extra / "types" / "events" / "bill_issued.toml", root / "types" / "events" / "bill_issued.toml"
    )
    assert ("@2/types/events/bill_issued.toml", "name", "duplicate_name") in refused_roots([root, extra])


def refused_roots(roots: list[Path]) -> set[tuple[str, str, str]]:
    with pytest.raises(CatalogError) as err:
        load(roots)
    return {(p.file, p.path, p.code) for p in err.value.problems}


def test_the_digest_covers_the_graph_and_ignores_set_order(root: Path) -> None:
    same = load([root])
    assert same.digest.types == CATALOG.digest.types and same.digest.matters == CATALOG.digest.matters
    edit(
        root, "types/edges.toml", 'to = ["product", "thing", "parcel"]', 'to = ["parcel", "thing", "product"]'
    )
    assert load([root]).digest.catalog == CATALOG.digest.catalog
    edit(root, "matters/purchase/matter.toml", 'on_miss = "ask", after_no', 'on_miss = "remind", after_no')
    moved = load([root]).digest
    assert moved.matters != CATALOG.digest.matters and moved.catalog != CATALOG.digest.catalog


def test_a_catalog_with_no_graph_types_loads_with_none(tmp_path: Path) -> None:
    root = tmp_path / "c"
    shutil.copytree(
        BUILTIN_ROOT, root, ignore=shutil.ignore_patterns("*.py", "__pycache__", "types", "matters")
    )
    cat = load([root])
    assert not cat.graph.nodes and not cat.graph.matters and not cat.graph.events
