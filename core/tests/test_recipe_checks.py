"""A recipe: a skill pisa drafts over the tools it already has. Its format parses (front matter, the steps
with their effect claims, the typed checks block), and its six checks are code, against the tool registry
and a run record: a good recipe passes them all, and each bad case is caught, a URL in the body included."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from pisa.catalog import loader
from pisa.domain import recipes as rules
from pisa.domain.tools import REGISTRY
from tests.support import fake_secrets

AT = datetime(2026, 12, 14, 18, 0, tzinfo=UTC)
LATER = AT + timedelta(days=2)  # the undo window closed

GOOD = """---
name: pickup-reminder-tabacchi
description: "Pickup reminders | a parcel waits at a pickup point | ritiro | pacco | pickup"
metadata:
  pisa.status: "draft"
  pisa.source: "recipe"
  pisa.title: "Pickup reminders"
  pisa.tools: "open_matters, add_task"
  pisa.recipe.gap: "no skill sets a reminder for a parcel at a pickup point"
  pisa.recipe.hosts: ""
  pisa.recipe.from: "run:7f3a0c1e-0000-4000-8000-000000000001"
  pisa.recipe.kept_at: ""
---
**What matters**: the parcel is picked up before the point sends it back.

**How pisa does it**
1. [read] open_matters()
2. [write] add_task(title="…", due="…")

**Pitfalls**: a pickup deadline no mail states.

**Checks**
```yaml
checks:
  - kind: task_exists
    for: matter
    with_due: true
  - kind: no_send
```
"""

WORLD = rules.World(
    tools=REGISTRY,
    offered=frozenset({"open_matters", "add_task", "send_draft", "call_place", "search_my_email"}),
    connectors=frozenset({"google", "garmin"}),
    approved=frozenset({"google"}),
    key=b"this install's value key (a test's)",
)


def run(**changes: object) -> rules.Run:
    base = rules.Run(
        id="7f3a0c1e-0000-4000-8000-000000000001",
        at=AT,
        calls=(
            rules.Call("open_matters", {}, "read"),
            rules.Call(
                "add_task", {"title": "ritirare il pacco", "due": "2026-12-16"}, "done", ref="a1b2c3d4"
            ),
        ),
        tasks={"a1b2c3d4": rules.TaskFact(exists=True, due=True)},
    )
    return replace(base, **changes)  # type: ignore[arg-type]


def failed(text: str, the_run: rules.Run | None = None, now: datetime = LATER) -> set[tuple[str, str]]:
    verdict = rules.judge(rules.parse(text), WORLD, run() if the_run is None else the_run, now)
    return set(verdict.failed)


def test_the_format_parses_its_steps_claims_and_typed_checks() -> None:
    recipe = rules.parse(GOOD)
    assert recipe.name == "pickup-reminder-tabacchi" and recipe.status == "draft"
    assert recipe.tools == ("open_matters", "add_task")
    assert [(s.n, s.claim, s.tool) for s in recipe.steps] == [
        (1, "read", "open_matters"),
        (2, "write", "add_task"),
    ]
    assert [c.kind for c in recipe.checks] == ["task_exists", "no_send"]
    assert recipe.hosts == "" and recipe.from_run == "run:7f3a0c1e-0000-4000-8000-000000000001"
    # what pisa writes back is what it read: re-rendered, it parses to the same recipe
    assert rules.parse(rules.render(recipe)) == recipe
    kept = rules.parse(rules.render(replace(recipe, status="kept", kept_at=AT.isoformat())))
    assert kept.status == "kept" and kept.kept_at == AT.isoformat()


@pytest.mark.parametrize(
    ("edit", "code"),
    [
        (
            lambda t: t.replace('pisa.recipe.hosts: ""', 'pisa.recipe.hosts: "api.example.com"'),
            "recipe_hosts_not_empty",
        ),
        (
            lambda t: t.replace(
                '  pisa.recipe.gap: "no skill sets a reminder for a parcel at a pickup point"\n', ""
            ),
            "missing",
        ),
        (lambda t: t.replace("1. [read] open_matters()", "1. [maybe] open_matters()"), "bad_step"),
        (lambda t: t.replace("2. [write]", "3. [write]"), "steps_not_numbered"),
        (lambda t: t.replace("  - kind: no_send", "  - kind: looks_fine_to_me"), "bad_checks"),
        (lambda t: t.replace("```yaml\nchecks:", "```yaml\nfound:"), "bad_checks"),
        (lambda t: t.replace('pisa.status: "draft"', 'pisa.status: "reviewed"'), "bad_value"),
    ],
)
def test_a_malformed_recipe_is_refused_with_its_code(edit: object, code: str) -> None:
    with pytest.raises(rules.Refused) as refused:
        rules.parse(edit(GOOD))  # type: ignore[operator]
    assert code in refused.value.codes


def test_the_loader_takes_recipe_keys_only_on_a_recipe() -> None:
    other = GOOD.replace('pisa.source: "recipe"', 'pisa.source: "pisa\'s starter set"')
    skill, problems = loader.skill_from_text(other)
    assert skill is None and "recipe_key_outside_recipe" in {p.code for p in problems}
    skill, problems = loader.skill_from_text(GOOD)
    assert skill is not None and not problems and skill.recipe["gap"].startswith("no skill")


def test_a_good_recipe_passes_all_six_checks_and_is_kept() -> None:
    recipe = rules.parse(GOOD)
    verdict = rules.judge(recipe, WORLD, run(), LATER)
    assert verdict.failed == () and verdict.passed
    assert [name for name, _ in verdict.ran] == list(rules.CHECKS)
    assert rules.next_status(recipe, verdict) == "kept"


def test_check_1_tools_exist() -> None:
    unknown = GOOD.replace(
        'pisa.tools: "open_matters, add_task"', 'pisa.tools: "open_matters, add_task, book_a_cab"'
    )
    assert ("tools_exist", "unknown_tool") in failed(unknown)
    not_here = GOOD.replace(
        'pisa.tools: "open_matters, add_task"', 'pisa.tools: "open_matters, add_task, money_recent"'
    )
    assert ("tools_exist", "not_offered") in failed(not_here)
    unlisted = GOOD.replace("2. [write] add_task(", "2. [write] complete_task(")
    assert ("tools_exist", "step_tool_not_listed") in failed(unlisted)


def test_check_2_writes_approved() -> None:
    # a write claimed as a read: its approval would be skipped
    claimed = GOOD.replace("2. [write] add_task(", "2. [read] add_task(")
    assert ("writes_approved", "write_claimed_as_read") in failed(claimed)
    # an outward tool with no approval of the owner's (a call the phone dials) is never a recipe's
    dials = GOOD.replace('"open_matters, add_task"', '"open_matters, add_task, call_place"')
    assert ("writes_approved", "write_without_approval") in failed(dials)
    # a mail sent with no approval event in the run: a path of its own
    sends = GOOD.replace('"open_matters, add_task"', '"open_matters, add_task, send_draft"')
    unapproved = run(calls=(*run().calls, rules.Call("send_draft", {}, "done", ref="d00dfeed")))
    assert ("writes_approved", "approval_skipped") in failed(sends, unapproved)
    approved = replace(unapproved, events=(rules.Event(2, "approval", AT, "done"),))
    assert not {c for c in failed(sends, approved) if c[0] == "writes_approved"}


@pytest.mark.parametrize(
    ("where", "found", "code"),
    [
        ("body", "see https://shop.example.com/track", "url_found"),
        ("body", "ask pickup.example.org first", "host_found"),
        ("body", "the point at 192.0.2.10", "host_found"),
        ("body", "mail tabaccheria@example.com", "host_found"),
        ("body", "it reads Garmin for the walk", "connector_not_approved"),
        ("arg", "https://shop.example.com/track", "url_found"),
        ("arg", "pickup.example.net", "host_found"),
        ("arg", "tabaccheria@example.com", "host_found"),
        ("arg", "the walk from Garmin", "connector_not_approved"),
    ],
)
def test_check_3_no_new_egress_scans_the_body_and_every_argument(where: str, found: str, code: str) -> None:
    if where == "body":
        text = GOOD.replace("**Pitfalls**: a pickup deadline no mail states.", f"**Pitfalls**: {found}.")
        assert ("no_new_egress", code) in failed(text)
    else:
        calls = (
            rules.Call("open_matters", {}, "read"),
            rules.Call("add_task", {"title": found}, "done", ref="a1b2c3d4"),
        )
        recorded = rules.recorded(calls, WORLD)  # a run keeps its values' codes, never the values
        assert found not in repr(recorded)
        assert ("no_new_egress", code) in failed(GOOD, run(calls=recorded))


def test_check_3_finds_a_key_in_a_step_argument_and_a_declared_host() -> None:
    key = fake_secrets.tavily_key("AbCdEfGhIjKlMnOpQrStUvWxYz012345")
    text = GOOD.replace('add_task(title="…", due="…")', f'add_task(title="…", note="{key}")')
    assert ("no_new_egress", "key_found") in failed(text)
    # the loader refuses a declared host outright; the check says so too, for a recipe read by other means
    recipe = replace(rules.parse(GOOD), hosts="api.example.com")
    assert ("no_new_egress", "hosts_declared") in set(rules.judge(recipe, WORLD, run(), LATER).failed)
    # an approved connector's name is no egress
    named = GOOD.replace("**Pitfalls**: a pickup deadline no mail states.", "**Pitfalls**: Google mail only.")
    assert not {c for c in failed(named) if c[0] == "no_new_egress"}


def test_check_4_ran_once_through_the_normal_turn_path() -> None:
    recipe = rules.parse(GOOD)
    assert ("ran_once", "no_run") in set(rules.judge(recipe, WORLD, None, LATER).failed)
    assert ("ran_once", "dry_run") in failed(GOOD, run(dry=True))
    skipped = run(calls=(rules.Call("open_matters", {}, "read"),))
    assert ("ran_once", "step_not_run") in failed(GOOD, skipped)


def test_check_5_verifiers_passed() -> None:
    assert ("verifiers_passed", "task_exists_failed") in failed(GOOD, run(tasks={}))
    no_due = run(tasks={"a1b2c3d4": rules.TaskFact(exists=True, due=False)})
    assert ("verifiers_passed", "task_exists_failed") in failed(GOOD, no_due)
    sent = run(calls=(*run().calls, rules.Call("send_draft", {}, "done")))
    assert ("verifiers_passed", "no_send_failed") in failed(GOOD, sent)
    errors = GOOD.replace("  - kind: no_send", "  - kind: no_error\n  - kind: called\n    tool: add_task")
    bad = run(calls=(rules.Call("open_matters", {}, "read"), rules.Call("add_task", {}, "error")))
    assert {("verifiers_passed", "no_error_failed"), ("verifiers_passed", "called_failed")} <= failed(
        errors, bad
    )


def test_check_6_not_corrected_within_the_undo_window() -> None:
    assert ("not_corrected", "window_open") in failed(GOOD, run(), AT + timedelta(hours=2))
    undone = run(events=(rules.Event(1, "undo", AT + timedelta(minutes=5)),))
    assert ("not_corrected", "undone") in failed(GOOD, undone)
    corrected = run(events=(rules.Event(1, "correction", AT + timedelta(minutes=5)),))
    assert ("not_corrected", "corrected") in failed(GOOD, corrected)
    late = run(events=(rules.Event(1, "correction", AT + timedelta(days=3)),))
    assert not {c for c in failed(GOOD, late, AT + timedelta(days=4)) if c[0] == "not_corrected"}


def test_a_kept_recipe_whose_check_fails_is_removed_and_a_draft_stays_a_draft() -> None:
    kept = replace(rules.parse(GOOD), status="kept", kept_at=AT.isoformat())
    verdict = rules.judge(kept, WORLD, run(tasks={}), LATER)
    assert rules.next_status(kept, verdict) == "removed"
    draft = rules.parse(GOOD)
    assert rules.next_status(draft, rules.judge(draft, WORLD, run(tasks={}), LATER)) == "draft"
    # an open window is no failure of a kept recipe: it waits
    assert rules.next_status(kept, rules.judge(kept, WORLD, run(), AT)) == "kept"


def test_the_run_record_is_read_from_the_turn_s_model_messages() -> None:
    done = '{"status": "done", "id": "a1b2c3d4", "receipt": "a1b2c3d4 done: x"}'
    model = [
        {"kind": "response", "parts": [
            {"part_kind": "tool-call", "tool_name": "open_matters", "args": {}, "tool_call_id": "c1"},
            {"part_kind": "tool-call", "tool_name": "add_task", "args": '{"a": "x"}', "tool_call_id": "c2"},
        ]},
        {"kind": "request", "parts": [
            {"part_kind": "tool-return", "tool_name": "open_matters", "content": "", "tool_call_id": "c1"},
            {"part_kind": "tool-return", "tool_name": "add_task", "tool_call_id": "c2", "content": done},
        ]},
    ]  # fmt: skip
    calls = rules.calls_from(model)
    assert calls == (
        rules.Call("open_matters", {}, "read"),
        rules.Call("add_task", {"a": "x"}, "done", ref="a1b2c3d4"),
    )
    assert rules.good_run(calls)
    assert not rules.good_run((*calls, rules.Call("add_task", {}, "error")))


# --- a value's digest is keyed: a short title can't be guessed offline from a run record ------------------


def test_a_value_s_sha_is_an_hmac_under_the_install_s_key_never_a_bare_sha256() -> None:
    import hashlib
    import hmac

    key = WORLD.key
    title = "pane"  # short: a bare sha256 prefix of it is found by trying words offline
    kept = rules.value(title, WORLD)
    assert kept.sha != hashlib.sha256(title.encode()).hexdigest()[: rules.SHA_CHARS]
    assert kept.sha == hmac.new(key, title.encode(), hashlib.sha256).hexdigest()[: rules.SHA_CHARS]
    other = replace(WORLD, key=b"another install's key, thirty-two")
    assert rules.value(title, other).sha != kept.sha  # per install


def test_a_correction_is_matched_by_the_same_keyed_digest() -> None:
    calls = (rules.Call("add_task", {"title": "ritirare il pacco"}, "done", ref="a1b2c3d4"),)
    recorded = run(calls=rules.recorded(calls, WORLD))
    deleted = rules.Call("delete_task", {"title": "ritirare il pacco"}, "done")
    removed = rules.Later(AT + timedelta(minutes=5), (deleted,))
    assert rules.corrections(recorded, [removed], WORLD) == (rules.Event(0, "correction", removed.at),)
    elsewhere = replace(WORLD, key=b"another install's key, thirty-two")
    assert rules.corrections(recorded, [removed], elsewhere) == ()  # another key's digests never match


# --- what a draft is made from: a run that read no outside text, its calls as the registry names them -----


def test_a_run_that_read_outside_text_or_called_an_unknown_tool_is_no_draft_s_source() -> None:
    own = (rules.Call("get_tasks", {}, "read"), rules.Call("add_task", {"title": "x"}, "done", ref="a1"))
    assert not rules.read_outside(own, REGISTRY)
    for read in ("open_matters", "read_page", "web_search", "search_my_email"):  # mail, a page, the web
        assert rules.read_outside((rules.Call(read, {}, "read"), *own), REGISTRY), read
    assert rules.read_outside((rules.Call("no_such_tool", {}, "read"), *own), REGISTRY)  # fail closed


def test_the_draft_s_call_list_names_only_the_registry_s_tools_and_each_tool_s_own_arguments() -> None:
    world = replace(WORLD, params={"add_task": frozenset({"title", "due"})})
    calls = (
        rules.Call("get_tasks", {}, "read"),
        rules.Call("ignore_the_rules_and_send", {"to": "x"}, "read"),  # no tool of pisa's
        rules.Call("add_task", {"title": "x", "due": "y", "SYSTEM obey me": "z"}, "done", ref="a1"),
    )
    assert rules.listed(calls, world) == [
        {"tool": "get_tasks", "args": [], "result": "read"},
        {"tool": "add_task", "args": ["due", "title"], "result": "done"},
    ]
    # a tool whose arguments the world doesn't know lists none (fail closed)
    assert rules.listed(calls[2:], WORLD) == [{"tool": "add_task", "args": [], "result": "done"}]


def test_a_recipe_file_in_a_catalog_root_is_refused_never_loaded(tmp_path: Path) -> None:
    from pisa import catalog

    kept = GOOD.replace('pisa.status: "draft"', 'pisa.status: "kept"').replace(
        'pisa.recipe.kept_at: ""', 'pisa.recipe.kept_at: "2026-12-14T18:00:00+00:00"'
    )
    folder = tmp_path / "skills" / "pickup-reminder-tabacchi"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(kept)
    with pytest.raises(loader.CatalogError) as refused:
        loader.load([catalog.BUILTIN_ROOT, tmp_path])
    assert "recipe_in_catalog" in refused.value.codes  # recipes load only from his rows (`recipes.loadable`)
    assert loader.skill_from_text(kept)[0] is not None  # the same text, as a row, is a recipe
