"""The re-triage you can check and apply: `--dry-run` from what is stored (no model call, nothing written),
`--apply` through `accept_proposal` (one transaction per task, idempotent), the tasks the user already decided
on skipped, the app's routes for a proposal, and the docs line. Synthetic mail only."""

import uuid
from datetime import timedelta
from pathlib import Path

from pisa.cli import _print_retriage, main
from pisa.services.intake import RetriageReport
from tests.conftest import pair_v2_key
from tests.mail_world import NOW, EventsModel, add_mail, google_account, rows, run_intake
from tests.test_storylines import CANCEL_EVENT, CANCELLED, CANCELLED_TEXT, MARKET, SOLD, SOLD_EVENT, SOLD_TEXT

SINCE = NOW - timedelta(days=1)
SHOES = "Spedire le scarpe"
NEWS = "Leggere le novita"


def _world(db) -> EventsModel:  # type: ignore[no-untyped-def]
    """What the old intake left: two open email tasks, a sale that was then cancelled and a newsletter."""
    google_account(db)
    add_mail(db, "m1", sender=MARKET, subject=SOLD, text=SOLD_TEXT, minutes=0, thread="t-sale")
    add_mail(
        db, "m5", sender="support@mail.mercatino-nova.example.com", subject=CANCELLED, text=CANCELLED_TEXT,
        minutes=30, thread="t-sale",
    )  # fmt: skip
    add_mail(
        db, "p1", sender="news@mercatino-nova.example.com", subject="October news",
        text="Our news for the month.", minutes=0,
    )  # fmt: skip
    db.execute("UPDATE email_messages SET intake_status = 'done'")
    for tid, ref, title in (("a", "m1", SHOES), ("b", "p1", NEWS)):
        db.execute(
            "INSERT INTO tasks (id, title, status, source_kind, source_ref, title_key, created_at, "
            "updated_at) VALUES (gen_random_uuid(), %s, 'open', 'email', %s, %s, %s, %s)",
            (title, ref, tid, NOW, NOW),
        )
    model = EventsModel()
    model.say(SOLD, [SOLD_EVENT])
    model.say(CANCELLED, [CANCEL_EVENT])
    return model


def _retriage(db, secrets_key, model, mode):  # type: ignore[no-untyped-def]
    return run_intake(db, secrets_key, model, action=lambda s: s.retriage(SINCE, None, mode))


def _read(db, secrets_key, model) -> None:  # type: ignore[no-untyped-def]
    """The mails read once (as a past `--read` did), with no proposal left."""
    _retriage(db, secrets_key, model, "read")
    db.execute("DELETE FROM assertion WHERE predicate = 'proposed_change'")


def _tasks(db) -> list[tuple]:  # type: ignore[no-untyped-def,type-arg]
    return rows(db, "SELECT title, status, state FROM tasks ORDER BY title")


def _task_id(db, title: str) -> str:  # type: ignore[no-untyped-def]
    return str(rows(db, "SELECT id::text FROM tasks WHERE title = %s", title)[0][0])


def _snapshot(db) -> list[int]:  # type: ignore[no-untyped-def]
    return [
        rows(db, f"SELECT count(*) FROM {t}")[0][0]
        for t in ("assertion", "storyline", "storyline_event", "item_event", "task_evidence", "source_item")
    ] + [rows(db, "SELECT count(*) FROM source_item WHERE read_at IS NOT NULL")[0][0]]


def test_dry_run_calls_no_model_and_writes_nothing(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    model = _world(db)
    _read(db, secrets_key, model)
    calls, before, tasks = len(model.seen), _snapshot(db), _tasks(db)
    report = _retriage(db, secrets_key, model, "dry_run")
    assert len(model.seen) == calls  # the fake gateway saw nothing
    assert {k: len(v) for k, v in report.by_change.items()} == {"void": 1, "not_a_task": 1}
    assert report.by_change["void"] == [_task_id(db, SHOES)]
    assert report.needs_reading == [] and report.proposals == 0
    assert _snapshot(db) == before and _tasks(db) == tasks  # rolled back: no proposal, no state, no read
    assert rows(db, "SELECT count(*) FROM assertion WHERE predicate = 'proposed_change'") == [(0,)]


def test_dry_run_counts_what_needs_a_reading_and_does_not_read_it(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    model = _world(db)  # nothing read yet
    before = _snapshot(db)
    report = _retriage(db, secrets_key, model, "dry_run")
    assert model.seen == []
    assert report.by_change == {} and len(report.needs_reading) == 2
    assert _snapshot(db) == before
    applied = _retriage(db, secrets_key, model, "apply")  # no model call either: left for `--read`
    assert model.seen == [] and applied.accepted == {} and len(applied.needs_reading) == 2
    assert _tasks(db) == [(NEWS, "open", None), (SHOES, "open", None)]


def test_apply_changes_the_tasks_and_is_idempotent(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    model = _world(db)
    _read(db, secrets_key, model)
    calls = len(model.seen)
    report = _retriage(db, secrets_key, model, "apply")
    assert len(model.seen) == calls
    assert {k: len(v) for k, v in report.accepted.items()} == {"void": 1, "not_a_task": 1}
    assert _tasks(db) == [(NEWS, "dismissed", "cancelled"), (SHOES, "dismissed", "cancelled")]
    decisions = rows(db, "SELECT count(*) FROM assertion WHERE predicate = 'owner_decision'")
    assert decisions == [(2,)]
    again = _retriage(db, secrets_key, model, "apply")
    assert again.tasks == 0 and again.accepted == {} and again.unchanged == []
    assert _tasks(db) == [(NEWS, "dismissed", "cancelled"), (SHOES, "dismissed", "cancelled")]
    assert rows(db, "SELECT count(*) FROM assertion WHERE predicate = 'owner_decision'") == decisions


def test_apply_accepts_a_proposal_that_was_written_before(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    model = _world(db)
    written = _retriage(db, secrets_key, model, "read")  # the old mode: proposals only
    assert written.proposals == 2 and _tasks(db) == [(NEWS, "open", None), (SHOES, "open", None)]
    report = _retriage(db, secrets_key, model, "apply")
    assert sum(len(v) for v in report.accepted.values()) == 2
    assert rows(
        db, "SELECT count(*) FROM assertion WHERE predicate = 'proposed_change' AND valid_to IS NULL"
    ) == [(0,)]


def test_what_the_user_already_decided_is_skipped(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    model = _world(db)
    _read(db, secrets_key, model)
    shoes, news = _task_id(db, SHOES), _task_id(db, NEWS)
    # a no in the Forse lane on an event of the sale's email
    event = rows(
        db, "SELECT e.id FROM item_event e JOIN source_item i ON i.id = e.item_id WHERE i.source_ref = 'm1'"
    )
    db.execute(
        "INSERT INTO forse_item (event_id, state, action, reason, answered_at) "
        "VALUES (%s, 'rejected', 'no', 'other', now())",
        (event[0][0],),
    )
    report = _retriage(db, secrets_key, model, "apply")
    assert report.skipped == {"forse_no": [shoes]}
    assert list(report.accepted) == ["not_a_task"] and report.accepted["not_a_task"] == [news]
    assert _tasks(db) == [(NEWS, "dismissed", "cancelled"), (SHOES, "open", None)]
    # a correction, a rule for the sender and a refused proposal
    for why, setup in (
        ("correction", lambda: db.execute(
            "INSERT INTO feedback_events (id, kind, subject, created_at) VALUES (gen_random_uuid(), "
            "'priority', %s, now())", (f"task:{shoes}",))),
        ("sender_rule", lambda: db.execute(
            "INSERT INTO sender_rule (address, rule) VALUES (%s, 'muted')", (MARKET,))),
        ("turned_down", lambda: db.execute(
            "INSERT INTO assertion (subject_kind, subject_id, predicate, value, valid_from, provenance, "
            "confidence) VALUES ('task', %s, 'owner_decision', %s, now(), 'owner', 1.0)",
            (shoes, '{"rejected": "x"}'))),
    ):  # fmt: skip
        db.execute("DELETE FROM forse_item")
        db.execute("DELETE FROM feedback_events")
        db.execute("DELETE FROM sender_rule")
        db.execute("DELETE FROM assertion WHERE predicate = 'owner_decision'")
        setup()
        report = _retriage(db, secrets_key, model, "dry_run")
        assert report.skipped == {why: [shoes]}, why
        assert report.by_change == {} and report.tasks == 1


def test_flagged_tasks_are_not_read_by_the_model(db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    model = _world(db)
    db.execute(
        "INSERT INTO sender_rule (address, rule) VALUES (%s, 'trusted')", ("news@mercatino-nova.example.com",)
    )
    report = _retriage(db, secrets_key, model, "read")
    assert list(report.skipped) == ["sender_rule"] and report.threads == 1
    assert report.messages_read == 2  # the sale's thread; the newsletter was never sent to a model
    assert [s["subject"] for s in model.seen] == [SOLD, CANCELLED]


def test_the_cli_says_to_pick_a_mode(capsys) -> None:  # type: ignore[no-untyped-def]
    assert main(["intake", "retriage", "--since", "2026-01-01"]) == 2
    err = capsys.readouterr().err
    assert "pick one: --dry-run" in err and "--apply" in err and "--read" in err


def test_the_cli_prints_counts_and_ids_only(capsys) -> None:  # type: ignore[no-untyped-def]
    report = RetriageReport(tasks=3, threads=2)
    report.by_change = {"void": ["id-1"], "not_a_task": ["id-2"]}
    report.skipped = {"forse_no": ["id-3"]}
    _print_retriage(report, "dry_run")
    out = capsys.readouterr().out
    assert "dry run: no model was called and nothing was changed." in out
    assert (
        "would propose void: 1: id-1" in out
        and "skipped, already decided by the user (forse_no): 1: id-3" in out
    )


def test_the_docs_and_the_help_name_the_real_flags() -> None:
    docs = (Path(__file__).parents[2] / "docs-site" / "cli.md").read_text()
    line = next(row for row in docs.splitlines() if "intake retriage" in row)
    assert "a dry run first, then `--apply`" not in line
    assert all(flag in line for flag in ("--dry-run", "--apply", "--read"))
    import contextlib
    import io

    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.suppress(SystemExit):
        main(["intake", "retriage", "--help"])
    assert all(flag in out.getvalue() for flag in ("--dry-run", "--apply", "--read"))
    assert "Pisa" not in out.getvalue()


# --- the app's routes ---------------------------------------------------------------------------------------


def test_the_app_lists_and_accepts_a_proposal(client, db, secrets_key) -> None:  # type: ignore[no-untyped-def]
    model = _world(db)
    _retriage(db, secrets_key, model, "read")
    _, token, _ = pair_v2_key(db, "iPhone", "ios")
    auth = {"Authorization": f"Bearer {token}"}
    listed = client.get("/v1/task-proposals", headers=auth)
    assert listed.status_code == 200, listed.text
    got = {p["task"]["title"]: p for p in listed.json()["proposals"]}
    assert {t: p["reason"] for t, p in got.items()} == {SHOES: "void", NEWS: "not_a_task"}
    one = got[SHOES]
    done = client.post(f"/v1/task-proposals/{one['id']}/accept", headers=auth)
    assert done.status_code == 200, done.text
    assert done.json()["reason"] == "void" and done.json()["task"]["status"] == "dismissed"
    assert _tasks(db) == [(NEWS, "open", None), (SHOES, "dismissed", "cancelled")]
    # said twice: the same answer, nothing more done
    decisions = rows(db, "SELECT count(*) FROM assertion WHERE predicate = 'owner_decision'")
    again = client.post(f"/v1/task-proposals/{one['id']}/accept", headers=auth)
    assert again.status_code == 200 and again.json() == done.json()
    assert rows(db, "SELECT count(*) FROM assertion WHERE predicate = 'owner_decision'") == decisions
    assert [
        p["task"]["title"] for p in client.get("/v1/task-proposals", headers=auth).json()["proposals"]
    ] == [NEWS]


def test_an_unknown_proposal_is_404(client, db) -> None:  # type: ignore[no-untyped-def]
    _, token, _ = pair_v2_key(db, "iPhone", "ios")
    auth = {"Authorization": f"Bearer {token}"}
    for bad in (str(uuid.uuid4()), "not-an-id"):
        response = client.post(f"/v1/task-proposals/{bad}/accept", headers=auth)
        assert response.status_code == 404 and response.json()["error"]["code"] == "not_found"
    assert client.post(f"/v1/task-proposals/{uuid.uuid4()}/accept").status_code == 401
