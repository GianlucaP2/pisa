"""`catalog.load()`: it reads the built-in catalog, it refuses everything that is wrong with a catalog, and
it says every problem it found by file, path and code, never by the text of a file."""

import re
import shutil
from pathlib import Path

import pytest

from pisa.catalog import BUILTIN_ROOT, CatalogError, load
from pisa.catalog.acts import ACTS, LABELS
from pisa.catalog.models import ToolDecl
from tests import playbooks_v016 as pb  # the v0.1.6 tables, frozen: what the catalog must equal
from tests.catalog_world import edit as edit_file
from tests.catalog_world import make, write

MIGRATION = Path(__file__).parent.parent / "pisa" / "db" / "migrations" / "0028_life_graph_foundation.sql"


@pytest.fixture
def world(tmp_path: Path) -> Path:
    return make(tmp_path)


def codes(root: Path | list[Path], **kw: object) -> set[tuple[str, str]]:
    """The (file, code) pairs `load` refuses with, or an empty set when it loads."""
    try:
        load(root if isinstance(root, list) else [root], **kw)  # type: ignore[arg-type]
    except CatalogError as err:
        return {(p.file, p.code) for p in err.problems}
    return set()


# -- what loads --------------------------------------------------------------------------------------------


def test_the_builtin_catalog_loads() -> None:
    cat = load()
    # the five of v0.1.6, with the generic one under its new name
    assert set(cat.playbooks) == {"matter" if n == "conversation_request" else n for n in pb.PLAYBOOKS}
    assert cat.fallback == "matter"
    assert set(cat.vocabulary.acts) == set(LABELS) and set(ACTS) <= set(LABELS)
    assert len(ACTS) == 9 and set(LABELS) - set(ACTS) == {"instruction"}
    assert list(cat.tiers.lanes) == ["act", "show", "forse", "hold"]
    assert cat.tiers.lanes["forse"].actions == ("yes", "no", "not_now", "never_from_sender")


def test_the_base_vocabulary_equals_the_code_and_the_dropped_sql_lists() -> None:
    cat = load()
    added = {
        "owner_request",
        "promise_to_owner",
        "offer_to_owner",
        "owner_offer",
        "done_for_owner",
        "declined",
    }
    assert set(cat.kinds) == set(pb.EVENT_KINDS) | added and len(cat.kinds) == 17 + 6
    assert set(cat.action_kinds) | {"none"} == set(pb.NEXT_ACTIONS)
    assert {k for k, v in cat.action_kinds.items() if v.placeable} == set(pb.ACTION_KINDS)
    assert {k: v.rank for k, v in cat.action_kinds.items() if k in ("do", "reply", "decide", "check")} == {
        "do": 0,
        "reply": 1,
        "decide": 2,
        "check": 3,
    }
    for kind, decl in cat.kinds.items():
        if kind not in added:
            assert pb.mail_category([kind]) == decl.category, kind
    sql = MIGRATION.read_text()
    key = re.search(r"key_kind\s+text[^;]*?CHECK \(key_kind IN \(([^)]*)\)", sql)
    entity = re.search(r"CREATE TABLE entity \(.*?CHECK \(kind IN \(([^)]*)\)", sql, re.S)
    org = re.search(r"CREATE TABLE orgs \(.*?CHECK \(kind IN \(([^)]*)\)", sql, re.S)
    assert entity and org
    assert cat.entity_kinds == set(re.findall(r"'(\w+)'", entity.group(1)))
    assert cat.org_kinds == set(re.findall(r"'(\w+)'", org.group(1)))
    assert key and set(cat.key_kinds) == set(re.findall(r"'(\w+)'", key.group(1)))


def test_a_valid_catalog_loads_and_its_views_are_merged(world: Path) -> None:
    cat = load([world])
    assert set(cat.playbooks) == {"sale", "matter"} and cat.fallback == "matter"
    assert set(cat.sources) == {"notes"}
    assert set(cat.skills) == {"tidy-notes"}  # the draft is simply not loaded
    assert cat.skills["tidy-notes"].references == {"more.md": "A longer note."}
    assert cat.kinds["owner_request"].act == "request" and cat.kinds["shipped"].category == "delivery"
    assert cat.playbooks["sale"].support["delivered"] == {"delivered"}


def test_a_second_root_adds_packages_and_the_singletons_stay_in_one(world: Path, tmp_path_factory) -> None:  # type: ignore[no-untyped-def]
    extra = tmp_path_factory.mktemp("extra")
    write(
        extra,
        "sources/other/source.toml",
        (world / "sources/notes/source.toml").read_text().replace("notes", "other"),
    )
    write(extra, "sources/other/adapter.py", (world / "sources/notes/adapter.py").read_text())
    assert set(load([world, extra]).sources) == {"notes", "other"}
    shutil.copy(world / "tiers.toml", extra / "tiers.toml")
    assert ("@2/tiers.toml", "duplicate_file") in codes([world, extra])


def test_declared_tools_are_checked_against_the_skills(world: Path) -> None:
    have = [ToolDecl(name="read_notes", effect="read"), ToolDecl(name="add_note", effect="own_write")]
    assert load([world], tools=have).tools.keys() == {"read_notes", "add_note"}
    assert ("skills/tidy-notes/SKILL.md", "undeclared_tool") in codes([world], tools=have[:1])
    assert ("tools", "duplicate_name") in codes([world], tools=[have[0], have[0]])


# -- pass 1: shape -----------------------------------------------------------------------------------------

SHAPE = [
    ("playbooks/sale.toml", 'stakes = "money"', 'stakes = "money"\nluck = 1', "unknown_key"),
    ("playbooks/sale.toml", 'identity = "key"', 'identity = "word"', "bad_value"),
    ("playbooks/sale.toml", 'act = "report_done"', 'act = "celebrate"', "bad_value"),
    ("playbooks/sale.toml", 'name = "sale"', 'name = "Sale"', "bad_name"),
    ("playbooks/sale.toml", 'name = "sale"\n', "", "missing"),
    ("playbooks/sale.toml", 'guideline = "The user sells something."', 'guideline = "  "', "empty_guideline"),
    ("playbooks/sale.toml", "schema = 1", "schema = 2", "bad_value"),
    ("playbooks/sale.toml", 'refers_to = "optional"', 'refers_to = "maybe"', "bad_value"),
    ("playbooks/sale.toml", "after_days = 2", 'after_days = "2"', "bad_type"),
    ("playbooks/sale.toml", 'kind = "time"', 'kind = "vibes"', "bad_value"),
    ("playbooks/sale.toml", 'source = "asked"', 'source = "guess"', "bad_value"),
    ("playbooks/sale.toml", 'to = "sold"', 'to = "sold"\nguard = "when_words_say"', "bad_value"),
    ("playbooks/sale.toml", "[expect]\nshipped = 3\n", "[expect]\nshipped = 3\nshipped = 4\n", "toml_syntax"),
    ("playbooks/matter.toml", 'lang = "it"', 'lang = "de"', "example_lang_held_out"),
    ("playbooks/matter.toml", 'lang = "it"', 'lang = "en"', "examples_need_languages"),
    ("sources/notes/source.toml", "text_days = 14", "text_days = 31", "out_of_range"),
    ("sources/notes/source.toml", 'trust = "owner"', 'trust = "friend"', "bad_value"),
    ("sources/notes/source.toml", 'authors = ["owner", "unknown"]', "authors = []", "out_of_range"),
    ("sources/notes/source.toml", 'cursor = "token"', 'cursor = "token"\nspeed = 2', "unknown_key"),
    ("skills/tidy-notes/SKILL.md", "name: tidy-notes", "name: Tidy_Notes", "bad_name"),
    ("skills/tidy-notes/SKILL.md", "metadata:", "triggers: a|b\nmetadata:", "unknown_key"),
    ("skills/tidy-notes/SKILL.md", "metadata:", "allowed-tools: Bash\nmetadata:", "unknown_key"),
    ("skills/tidy-notes/SKILL.md", "  pisa.status: reviewed\n", "", "missing"),
    ("skills/tidy-notes/SKILL.md", "  pisa.status: reviewed\n", "  pisa.status: maybe\n", "bad_value"),
    ("skills/tidy-notes/SKILL.md", "  pisa.title:", "  pisa.pin: noon\n  pisa.title:", "bad_value"),
    ("skills/tidy-notes/SKILL.md", "  pisa.title:", '  pisa.sparkle: "yes"\n  pisa.title:', "unknown_key"),
    (
        "skills/tidy-notes/SKILL.md",
        "name: tidy-notes\n",
        "name: tidy-notes\nname: tidy-notes\n",
        "yaml_syntax",
    ),
    ("skills/tidy-notes/SKILL.md", "---\nname", "name", "no_front_matter"),
    ("skills/tidy-notes/SKILL.md", "Keep the list short.\n", "", "empty_body"),
    ("tiers.toml", "rank = 3", 'rank = "3"', "bad_type"),
    ("tiers.toml", 'surface = "none"', 'surface = "wall"', "bad_value"),
    (
        "tiers.toml",
        'grade = "soft"\nconfidence = "low"',
        'grade = "squishy"\nconfidence = "low"',
        "bad_value",
    ),
    ("tiers.toml", 'reason = "sender_muted"', 'reason = "sender_muted"\nmood = "grim"', "unknown_key"),
    (
        "vocabulary.toml",
        "wait    = { placeable = false }",
        "wait    = {}",
        "need_exactly_one_unplaceable_action_kind",
    ),
    ("vocabulary.toml", 'other       = { entity = "other" }', 'other = { entity = "Other" }', "bad_name"),
]


@pytest.mark.parametrize(("rel", "old", "new", "code"), SHAPE)
def test_shape_errors_fail_closed(world: Path, rel: str, old: str, new: str, code: str) -> None:
    edit_file(world, rel, old, new)
    found = codes(world)
    assert (rel, code) in found, found


def test_a_broken_toml_file_and_a_missing_singleton(world: Path) -> None:
    write(world, "playbooks/broken.toml", "name = [")
    (world / "tiers.toml").unlink()
    assert {("playbooks/broken.toml", "toml_syntax"), ("tiers.toml", "missing_file")} <= codes(world)


def test_the_kernel_words_need_an_english_file_with_the_card(world: Path) -> None:
    path = world / "locales" / "en.toml"
    text = path.read_text(encoding="utf-8")
    path.write_text(text.split("[card]")[0], encoding="utf-8")
    assert ("locales/en.toml", "missing_card") in codes(world)
    path.unlink()
    assert ("locales/en.toml", "missing_file") in codes(world)
    (world / "locales" / "it.toml").unlink()
    assert ("locales/it.toml", "missing_file") in codes(world)


def test_a_locale_file_is_named_for_its_locale(world: Path) -> None:
    write(world, "locales/notes.toml", (world / "locales" / "en.toml").read_text(encoding="utf-8"))
    assert ("locales/notes.toml", "unexpected_entry") in codes(world)


def test_a_file_is_named_like_its_package(world: Path) -> None:
    shutil.move(world / "playbooks/sale.toml", world / "playbooks/other.toml")
    shutil.move(world / "skills/tidy-notes", world / "skills/other-name")
    shutil.move(world / "sources/notes", world / "sources/other")
    found = codes(world)
    assert {
        ("playbooks/other.toml", "name_not_file"),
        ("skills/other-name/SKILL.md", "name_not_folder"),
        ("sources/other/source.toml", "name_not_folder"),
    } <= found


def test_a_skill_with_scripts_or_strays_is_refused(world: Path) -> None:
    write(world, "skills/tidy-notes/scripts/run.py", "print()")
    write(world, "skills/tidy-notes/notes.txt", "x")
    write(world, "skills/tidy-notes/references/a.txt", "x")
    found = codes(world)
    assert {
        ("skills/tidy-notes/scripts", "skill_scripts_refused"),
        ("skills/tidy-notes/notes.txt", "unexpected_entry"),
        ("skills/tidy-notes/references/a.txt", "unexpected_entry"),
    } <= found


def test_the_adapter_must_follow_the_protocol_and_is_never_imported(world: Path) -> None:
    write(
        world,
        "sources/notes/adapter.py",
        "raise SystemExit('imported')\nclass NotesSource:\n    def changes(self): ...\n",
    )
    assert ("sources/notes/source.toml", "adapter_breaks_protocol") in codes(world)
    (world / "sources/notes/adapter.py").unlink()
    assert ("sources/notes/source.toml", "adapter_not_found") in codes(world)


def test_two_packages_of_one_name_are_refused_across_roots(world: Path, tmp_path_factory) -> None:  # type: ignore[no-untyped-def]
    extra = tmp_path_factory.mktemp("extra")
    write(extra, "playbooks/sale.toml", (world / "playbooks/sale.toml").read_text())
    assert ("@2/playbooks/sale.toml", "duplicate_name") in codes([world, extra])


# -- pass 2: references: a name the catalog does not hold is refused, never guessed -------------------------

REFERENCES = [
    (
        "playbooks/sale.toml",
        'event = "shipped"\nfrom = ["sold"]',
        'event = "teleported"\nfrom = ["sold"]',
        "undeclared_kind",
    ),
    (
        "playbooks/sale.toml",
        'event = "order_placed"\ndebtor',
        'event = "invented_start"\ndebtor',
        "undeclared_kind",
    ),
    ("playbooks/sale.toml", 'to = "shipped"', 'to = "lost"', "undeclared_state"),
    (
        "playbooks/sale.toml",
        'from = ["sold", "shipped"]\nto = "delivered"',
        'from = ["sold", "lost"]\nto = "delivered"',
        "undeclared_state",
    ),
    ("playbooks/sale.toml", 'delivered = "done"', 'lost = "done"', "undeclared_state"),
    # a state of another playbook (the sale's) is no state of the matter: rule, placement and terminal map
    ("playbooks/matter.toml", 'to = "requested"', 'to = "shipped"', "undeclared_state"),
    (
        "playbooks/matter.toml",
        'from = ["requested", "promised"]',
        'from = ["sold", "promised"]',
        "undeclared_state",
    ),
    (
        "playbooks/matter.toml",
        'state = "requested"\nkey = "reply"',
        'state = "sold"\nkey = "reply"',
        "undeclared_state",
    ),
    ("playbooks/matter.toml", 'dropped = "cancelled"', 'cancelled = "cancelled"', "undeclared_state"),
    ("playbooks/sale.toml", 'entity_kind = "order"', 'entity_kind = "permit"', "undeclared_entity_kind"),
    ("playbooks/sale.toml", 'ship = { kind = "do"', 'ship = { kind = "dance"', "undeclared_action_kind"),
    ("playbooks/sale.toml", 'key = "ship"', 'key = "mail_it"', "undeclared_action"),
    ("playbooks/sale.toml", 'source = "asked"', 'source = "asked"\nwhen = "flag:paid"', "undeclared_flag"),
    ("playbooks/sale.toml", 'shipped = "courier"', 'shipped = "driver"', "undeclared_role"),
    ("playbooks/sale.toml", "shipped = 3", "limbo = 3", "undeclared_state"),
    ("playbooks/sale.toml", 'unless_task = "watch"', 'unless_task = "nap"', "undeclared_action"),
    ("playbooks/sale.toml", 'sold = "sold", ', "", "missing_label"),
    ("playbooks/sale.toml", 'roles = { courier = "the courier" }', "roles = {}", "missing_label"),
    ("playbooks/sale.toml", "[labels.en.actions.ship]", "[labels.en.actions.walk]", "undeclared_action"),
    (
        "playbooks/sale.toml",
        'refers_to = "optional"',
        'refers_to = "required"',
        "start_kind_must_be_optional",
    ),
    (
        "playbooks/sale.toml",
        'refers_to = "required"\ncategory = "delivery"',
        'refers_to = "optional"\ncategory = "delivery"',
        "non_start_kind_must_be_required",
    ),
    (
        "playbooks/sale.toml",
        'act = "refuse_or_cancel"\nauthor = "any"',
        'act = "request"\nauthor = "any"',
        "kind_differs_from_vocabulary",
    ),
    (
        "playbooks/sale.toml",
        '[kinds.shipped]\nact = "report_done"\nauthor = "any"\nrefers_to = "required"\ncategory = "delivery"',
        '[kinds.shipped]\nact = "report_done"\nauthor = "any"\nrefers_to = "required"\ncategory = "info"',
        "kind_differs_from_vocabulary",
    ),
    ("sources/notes/source.toml", 'kind = "shipped"', 'kind = "sunk"', "undeclared_kind"),
    (
        "sources/notes/source.toml",
        'kind = "shipped"',
        'kind = "shipped"\nplaybook = "ghost"',
        "undeclared_playbook",
    ),
    (
        "sources/notes/source.toml",
        'kind = "shipped"',
        'kind = "shipped"\nplaybook = "matter"',
        "undeclared_kind",
    ),
    (
        "tiers.toml",
        'lane = "hold"\nreason = "sender_muted"',
        'lane = "limbo"\nreason = "sender_muted"',
        "undeclared_lane",
    ),
]


@pytest.mark.parametrize(("rel", "old", "new", "code"), REFERENCES)
def test_unknown_names_are_refused(world: Path, rel: str, old: str, new: str, code: str) -> None:
    edit_file(world, rel, old, new)
    found = codes(world)
    assert (rel, code) in found, found


def test_the_catalog_must_declare_an_acts_label_set_and_an_english_label(world: Path) -> None:
    text = (world / "vocabulary.toml").read_text()
    (world / "vocabulary.toml").write_text(text.replace("acts.question", "acts.query"))
    assert ("vocabulary.toml", "acts_not_the_closed_set") in codes(world)
    (world / "vocabulary.toml").write_text(text)
    sale = (world / "playbooks/sale.toml").read_text()
    (world / "playbooks/sale.toml").write_text(sale.replace("labels.en", "labels.fr"))
    assert ("playbooks/sale.toml", "missing_en_labels") in codes(world)


def test_a_state_with_no_rule_into_it_is_refused(world: Path) -> None:
    edit_file(world, "playbooks/sale.toml", '"cancelled"]\n[terminal]', '"cancelled", "stuck"]\n[terminal]')
    edit_file(
        world,
        "playbooks/sale.toml",
        'cancelled = "cancelled" }',
        'cancelled = "cancelled", stuck = "stuck" }',
    )
    assert {c for _, c in codes(world)} == {"state_without_rule_into_it", "state_unreachable"}


def test_two_playbooks_may_start_on_one_kind_only_for_different_debtors(world: Path) -> None:
    sale = (world / "playbooks/sale.toml").read_text()
    write(world, "playbooks/sale2.toml", sale.replace('name = "sale"', 'name = "sale2"'))
    assert ("playbooks/sale2.toml", "start_not_a_partition") in codes(world)
    write(
        world,
        "playbooks/sale2.toml",
        sale.replace('name = "sale"', 'name = "sale2"').replace('debtor = "owner"', 'debtor = "not_owner"'),
    )
    assert not codes(world)


def test_a_key_kind_must_name_a_declared_entity_kind(world: Path) -> None:
    edit_file(
        world, "playbooks/sale.toml", "[terminal]", '[key_kinds]\nvisa = { entity = "permit" }\n[terminal]'
    )
    assert ("vocabulary.toml", "undeclared_entity_kind") in codes(world)
    edit_file(world, "playbooks/sale.toml", "[key_kinds]\n", "[entity_kinds]\npermit = {}\n[key_kinds]\n")
    assert load([world]).key_kinds["visa"].entity == "permit"


def test_a_playbook_may_add_a_kind_of_thing_but_not_change_a_declared_one(world: Path) -> None:
    edit_file(
        world,
        "playbooks/sale.toml",
        "[terminal]",
        "[org_kinds]\nbroker = {}\n[action_kinds]\nprepare = { rank = 4 }\n[terminal]",
    )
    assert ("playbooks/sale.toml", "declared_twice_differently") in codes(world)


# -- pass 3: the engine's invariants -------------------------------------------------------------------------

INVARIANTS = [
    # a state nothing leads into, and one that nothing reaches
    (
        "playbooks/sale.toml",
        'from = ["sold"]\nto = "shipped"',
        'from = ["shipped"]\nto = "shipped"',
        "state_unreachable",
    ),
    # a rule that leaves a terminal state must reopen
    (
        "playbooks/sale.toml",
        'from = ["sold"]\nto = "shipped"',
        'from = ["sold", "cancelled"]\nto = "shipped"',
        "leaves_terminal_without_reopens",
    ),
    # only an act that can close may enter a terminal state
    (
        "playbooks/matter.toml",
        'event = "acknowledged"\nfrom = ["answered", "awaiting"]\nto = "resolved"',
        'event = "owner_offer"\nfrom = ["answered", "awaiting"]\nto = "resolved"',
        "closing_by_act_that_cannot_close",
    ),
    # equal names, equal meaning
    # the generic playbook
    ("playbooks/matter.toml", "fallback = true", "fallback = false", "need_exactly_one_fallback"),
    (
        "playbooks/sale.toml",
        'stakes = "money"',
        'stakes = "money"\nfallback = true',
        "need_exactly_one_fallback",
    ),
    # tiers
    ("tiers.toml", "rank = 3", "rank = 4", "lane_ranks_not_distinct"),
    (
        "tiers.toml",
        '[[rows]]\nlane = "act"\nreason = "default"',
        '[[rows]]\nconfidence = "high"\nlane = "act"\nreason = "default"',
        "no_default_row",
    ),
    (
        "tiers.toml",
        '[[rows]]\nsender_rule = "muted"\nlane = "hold"',
        '[[rows]]\nsender_rule = "muted"\nclose = true\nlane = "hold"',
        "unknown_key",
    ),
]


@pytest.mark.parametrize(("rel", "old", "new", "code"), INVARIANTS)
def test_engine_invariants_fail_closed(world: Path, rel: str, old: str, new: str, code: str) -> None:
    edit_file(world, rel, old, new)
    found = {c for _, c in codes(world)}
    assert code in found, found


def test_equal_names_must_have_equal_meaning(world: Path) -> None:
    edit_file(
        world,
        "playbooks/matter.toml",
        'kinds.owner_request]\nact = "request"\nauthor = "owner"',
        'kinds.owner_request]\nact = "request"\nauthor = "owner"',
    )
    edit_file(
        world, "playbooks/sale.toml", "[actions]\n", '[actions]\nreply = { kind = "check", task = true }\n'
    )
    edit_file(
        world,
        "playbooks/sale.toml",
        "[labels.en.actions.ship]",
        '[labels.en.actions.reply]\ntitle = "x"\nnext = "x"\ntodo = "x"\n[labels.en.actions.ship]',
    )
    assert ("playbooks/sale.toml", "equal_names_differ") in codes(world)


def test_the_generic_playbook_must_cover_every_commitment_act(world: Path) -> None:
    edit_file(
        world,
        "playbooks/matter.toml",
        '[kinds.owner_offer]\nact = "offer"',
        '[kinds.owner_offer]\nact = "inform"',
    )
    assert ("playbooks/matter.toml", "fallback_does_not_cover_act") in codes(world)


def test_a_lane_file_needs_a_lane_for_the_fixed_rows(world: Path) -> None:
    text = (world / "tiers.toml").read_text()
    # only replaying lanes, or no lane that is both quiet and off the card
    only_act = text.split("# show:")[0] + '[[rows]]\nlane = "act"\nreason = "default"\n'
    (world / "tiers.toml").write_text(only_act)
    assert {c for _, c in codes(world)} >= {"no_lane_for_fixed_rows_f1_f2_f5", "no_lane_for_fixed_row_f3"}
    shutil.copy(BUILTIN_ROOT / "tiers.toml", world / "tiers.toml")
    edit_file(world, "tiers.toml", 'surface = "apart"', 'surface = "storyline"')
    edit_file(world, "tiers.toml", 'surface = "none"', 'surface = "storyline"')
    assert "no_lane_for_fixed_row_f3" in {c for _, c in codes(world)}


def test_a_row_that_forces_a_fixed_row_cannot_name_a_lane_that_breaks_it(world: Path) -> None:
    edit_file(
        world,
        "tiers.toml",
        '[[rows]]\nsender_rule = "muted"',
        '[[rows]]\nasserted = false\nlane = "act"\nreason = "lifted"\n[[rows]]\nsender_rule = "muted"',
    )
    found = codes(world)
    assert ("tiers.toml", "row_breaks_fixed_row") in found
    # a row that does not pin the fixed row's condition is fine: the ceiling clamps it at run time
    edit_file(world, "tiers.toml", "asserted = false\nlane", "lane")
    assert not codes(world)


# -- the rules of the whole ----------------------------------------------------------------------------------


def test_every_problem_is_reported_once_with_file_path_and_code(world: Path) -> None:
    edit_file(world, "playbooks/sale.toml", 'identity = "key"', 'identity = "word"')
    edit_file(world, "sources/notes/source.toml", "text_days = 14", "text_days = 99")
    edit_file(world, "tiers.toml", 'surface = "none"', 'surface = "wall"')
    with pytest.raises(CatalogError) as err:
        load([world])
    assert {(p.file, p.path, p.code) for p in err.value.problems} == {
        ("playbooks/sale.toml", "identity", "bad_value"),
        ("sources/notes/source.toml", "text_days", "out_of_range"),
        ("tiers.toml", "lanes.hold.surface", "bad_value"),
    }


def test_a_later_pass_does_not_run_on_a_file_that_did_not_parse(world: Path) -> None:
    edit_file(world, "playbooks/sale.toml", 'identity = "key"', 'identity = "word"')
    edit_file(world, "playbooks/matter.toml", 'to = "requested"', 'to = "nowhere"')
    assert {c for _, c in codes(world)} == {"bad_value"}  # the reference error waits for the shape error


def test_the_error_never_carries_the_text_of_a_file(world: Path) -> None:
    marker = "zebra-quartz-7731"
    edit_file(world, "playbooks/sale.toml", 'identity = "key"', f'identity = "{marker}"')
    edit_file(world, "playbooks/sale.toml", 'stakes = "money"', f'stakes = "money"\nluck = "{marker}"')
    edit_file(world, "skills/tidy-notes/SKILL.md", "description: Use", f"description: {marker * 100}. Use")
    edit_file(world, "sources/notes/source.toml", 'erase = "notes"', f'erase = "{marker.upper()}"')
    with pytest.raises(CatalogError) as err:
        load([world])
    shown = str(err.value) + repr(err.value.problems)
    assert marker not in shown and marker.upper() not in shown
    assert str(world) not in shown  # paths are relative to their root


def test_a_catalog_with_no_playbooks_has_no_fallback_to_require(tmp_path: Path) -> None:
    # the rule "exactly one fallback" applies once there is a playbook to apply it to
    for name in ("vocabulary.toml", "tiers.toml", "retention.toml"):
        shutil.copy(BUILTIN_ROOT / name, tmp_path / name)
    shutil.copytree(BUILTIN_ROOT / "locales", tmp_path / "locales")
    cat = load([tmp_path])
    assert cat.fallback is None and not cat.playbooks
