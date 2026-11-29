"""Round 4 of v0.1.7: a matter exists from its first sign, doubt lives on it as pending evidence, and a step
is judged by what the matter expects, in the order things happened, not by the model's word for its doubt
nor by the order the mail arrived in.

Reproduced from the audit's rows (the dataset `tests/data/storylines.jsonl`, synthetic; the events model is
the eval adapter's fake, made to doubt the way the real model did on those rows):
- M1: a doubtful opening event used to wait apart and the matter never existed (S142, S163), so the user's
  reply and the other side's thanks had nothing to join (S129);
- M3: a step the storyline waits for, on its exact key, waited on the model's doubt words (S014); a close that
  doubts still waits, now on its storyline (S010); the user's reply was judged against what arrived after it
  (S116, S125: the other side's thanks read first);
- M7: a message that changes nothing is in no storyline (S113);
- the shuffled-arrival experiment: a refund whose shop answer is read before the user's request (S055, S062,
  S073, S080), and the user's chat words said before their mail is read (S003, S028, S087, S115, S145).
And the two permanent checks the experiments became: the model's confidence words, made unstable (`--noise`),
and the arrival order (`--shuffle`), change no outcome they should not.
"""

import argparse
import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from pisa.domain.playbooks import Ev
from tests.conftest import _admin_url  # pyright: ignore[reportPrivateUsage]

ROOT = Path(__file__).resolve().parents[2]
EVAL = ROOT / "scripts" / "eval"
DATA = Path(__file__).parent / "data" / "storylines.jsonl"
TERMINAL = {"resolved", "dropped", "granted", "refused", "delivered", "cancelled", "returned", "completed"}


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, EVAL / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def scenarios(*ids: str) -> list[dict[str, Any]]:
    wanted = set(ids)
    return [s for line in DATA.read_text().splitlines() if (s := json.loads(line))["id"] in wanted]


def reorder(scenario: dict[str, Any], *order: str) -> dict[str, Any]:
    """The scenario with its items fed in another order (short names: `s055-2`, `s028-chat1`); every item
    keeps its own date."""
    full = {i.strip("<>").split("@")[0]: i for i in scenario["arrival_order"]}
    return {**scenario, "arrival_order": [full[o] for o in order]}


def run(
    tmp_path: Path,
    rows: list[dict[str, Any]],
    *,
    doubt: dict[str, dict[str, Any]] | None = None,
    name: str = "p",
    **options: Any,
) -> dict[str, dict[str, Any]]:
    """The rows through the adapter's fake (the real kernel), each item's events changed as `doubt` says (by
    the item's short name: `confidence`, `alt_kind`, or `label`, the label of the chunk the event rests on).
    The predictions by scenario id."""
    admin = _admin_url()
    if admin is None:
        pytest.skip("PISA_TEST_ADMIN_URL not set: skipping database tests")
    adapter = load("storylines_adapter")
    told = doubt or {}

    class Doubting(adapter.Fake):  # type: ignore[name-defined, misc]
        def answer(self, body: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
            got = super().answer(body, item)
            change = dict(told.get(item["id"].strip("<>").split("@")[0], {}))
            label = change.pop("label", None)
            for e in got["events"]:
                e.update(change)
                if label is not None:
                    for lb in got["labels"]:
                        if lb["id"] in e["chunk_ids"]:
                            lb["label"] = label
            return got

    adapter.Fake = Doubting  # pyright: ignore[reportAttributeAccessIssue]
    source, out = tmp_path / f"{name}-in.jsonl", tmp_path / f"{name}-out.jsonl"
    source.write_text("".join(json.dumps(s) + "\n" for s in rows))
    args = argparse.Namespace(
        storylines=str(source), output=str(out), fake=True, model=None, admin_url=admin, ids=None, limit=None,
        keep_db=False, jobs=2, **options,
    )  # fmt: skip
    assert adapter.asyncio.run(adapter.run(args)) == 0
    return {p["scenario_id"]: p for p in map(json.loads, out.read_text().splitlines())}


def short(item: str) -> str:
    return item.strip("<>").split("@")[0]


def final(prediction: dict[str, Any]) -> list[tuple[Any, ...]]:
    """What a scenario ended as: each storyline's items, state, next action, waiting, actions and standing."""
    return sorted(
        (
            tuple(sorted(short(i) for i in s["items"])),
            s["state"],
            s["next_action"],
            s["waiting_on"],
            tuple(sorted((a["kind"], a["key"], a["status"]) for a in s["actions"])),
            s.get("standing"),
        )
        for s in prediction["storylines"]
    )


def lane(prediction: dict[str, Any], item: str) -> tuple[str, str]:
    e = next(e for e in prediction["events"] if short(e["item_id"]) == item)
    return e["lane"], e["lane_reason"]


# --- M1: provisional matters -------------------------------------------------------------------------------


def test_a_doubtful_ask_opens_a_provisional_matter(tmp_path: Path) -> None:
    """S142, S163: one request, read at medium. It opens its matter, provisional: the reply is a proposal,
    never a task, and nothing closes; the question waits in the Forse lane."""
    got = run(tmp_path, scenarios("S142", "S163"), doubt={"s142-1": {"confidence": "medium"},
                                                           "s163-1": {"confidence": "medium"}})  # fmt: skip
    for sid in ("S142", "S163"):
        (story,) = got[sid]["storylines"]
        assert [short(i) for i in story["items"]] == [f"{sid.lower()}-1"]
        assert (story["state"], story["standing"]) == ("requested", "provisional")
        assert story["actions"] and all(a["status"] == "proposal" for a in story["actions"])
        assert lane(got[sid], f"{sid.lower()}-1") == ("forse", "medium_confidence")


def test_the_users_reply_confirms_a_provisional_matter(tmp_path: Path) -> None:
    """S129: the ask read at medium opens provisional; the user's reply in the thread is a second, independent
    event: the matter is confirmed, and the other side's thanks closes it."""
    got = run(tmp_path, scenarios("S129"), doubt={"s129-1": {"confidence": "medium"}})
    (story,) = got["S129"]["storylines"]
    assert sorted(short(i) for i in story["items"]) == ["s129-1", "s129-2", "s129-3"]
    assert (story["state"], story["standing"]) == ("resolved", "confirmed")
    assert lane(got["S129"], "s129-1") == ("act", "corroborated")


# --- M3: what the storyline expects, in the order things happened ------------------------------------------


def test_an_expected_step_moves_whatever_the_doubt_words_say(tmp_path: Path) -> None:
    """S014: the courier's "has left our depot" for the tracking number the sale holds, read at medium with a
    second kind. The sale waits for exactly that: it moves, and "ship" is no longer asked."""
    got = run(
        tmp_path, scenarios("S014"), doubt={"s014-5": {"confidence": "medium", "alt_kind": "delivered"}}
    )
    story = next(s for s in got["S014"]["storylines"] if any(short(i) == "s014-5" for i in s["items"]))
    assert story["state"] == "handed_to_courier"
    assert ("do", "ship", "task") not in {(a["kind"], a["key"], a["status"]) for a in story["actions"]}
    assert lane(got["S014"], "s014-5") == ("act", "expected_step")


def test_a_doubtful_close_waits_on_its_storyline(tmp_path: Path) -> None:
    """S010: "delivered", read at medium, would close the sale. A close keeps its question (it needs a high
    reading): it is evidence on the sale that waits, not an item lost apart; the sale stays with the
    courier."""
    got = run(tmp_path, scenarios("S010"), doubt={"s010-4": {"confidence": "medium"}})
    (story,) = got["S010"]["storylines"]
    assert sorted(short(i) for i in story["items"]) == ["s010-1", "s010-2", "s010-3", "s010-4"]
    assert story["state"] == "handed_to_courier" and story["standing"] == "confirmed"
    assert lane(got["S010"], "s010-4") == ("forse", "medium_confidence")


@pytest.mark.parametrize("sid", ["S116", "S125"])
def test_the_users_reply_is_judged_where_it_happened(tmp_path: Path, sid: str) -> None:
    """S116, S125: the other side's thanks (read at medium) arrives before the user's reply it follows. The
    reply is judged at its own place (it answers the ask; it closes nothing), so it is the user's word and
    acts; the medium thanks would close, so it keeps its question. Nothing closes on a medium reading."""
    low = sid.lower()
    got = run(
        tmp_path,
        scenarios(sid),
        doubt={f"{low}-3": {"confidence": "medium"}, f"{low}-2": {"label": "accept"}},
    )
    (story,) = got[sid]["storylines"]
    assert lane(got[sid], f"{low}-2") == ("act", "owner_authored")
    assert story["state"] == "answered"
    assert sorted(short(i) for i in story["items"]) == [f"{low}-1", f"{low}-2", f"{low}-3"]


def test_fit_judges_an_event_at_its_own_place_in_time() -> None:
    """The pure rule behind it: the user's reply, dated between the ask and the thanks, fires the step the ask
    waits for and closes nothing, whatever else was read before it."""
    from pisa.domain.playbooks import fit  # round 4's (imported here so the module loads without it)

    t = datetime(2026, 11, 3, 10, tzinfo=UTC)
    ask = Ev("a", "request_to_owner", t, actor="other", debtor="owner", hard=True)
    thanks = Ev("c", "acknowledged", t + timedelta(days=2), hard=True)
    reply = Ev("b", "owner_replied", t + timedelta(days=1), actor="owner", hard=True)
    for earlier in ([ask], [ask, thanks], [thanks, ask]):
        got = fit("matter", earlier, reply)
        assert (got.closes, got.expected, got.unexpected) == (False, True, False)
    assert fit("matter", [ask, reply], thanks).closes
    assert fit("matter", [ask], thanks).unexpected  # thanks for nothing answered: nothing waits for it


# --- M7: read, nothing changed ------------------------------------------------------------------------------


def test_a_message_that_changes_nothing_is_read_on_its_storyline(tmp_path: Path) -> None:
    """S113: "Great, I will wait for it." carries no event; it is in the thread, so it is on the storyline as
    read. It moves nothing: the promise still stands."""
    got = run(tmp_path, scenarios("S113"))
    (story,) = got["S113"]["storylines"]
    assert sorted(short(i) for i in story["items"]) == ["s113-1", "s113-2", "s113-3"]
    assert (story["state"], story["next_action"]) == ("promised", "reply")
    assert [short(e["item_id"]) for e in got["S113"]["events"]] == ["s113-1", "s113-2"]


# --- the arrival order -------------------------------------------------------------------------------------

REFUND_ORDERS = {
    "S055": [("s055-2", "s055-4", "s055-3", "s055-1"), ("s055-4", "s055-3", "s055-2", "s055-1"),
             ("s055-2", "s055-3", "s055-1", "s055-4")],
    "S073": [("s073-4", "s073-2", "s073-3", "s073-1"), ("s073-3", "s073-4", "s073-2", "s073-1")],
    "S062": [("s062-2", "s062-1")],
    "S080": [("s080-2", "s080-1")],
}  # fmt: skip


def test_a_refund_read_in_any_order_ends_the_same(tmp_path: Path) -> None:
    """The shop's question, its thanks and the user's answer read before the user's own refund request: the
    generic matter they open waits, provisional, closes nothing, and the refund takes it over when its request
    arrives. Every order ends as the dataset's own order does; S055 and S073 stay acknowledged."""
    rows = scenarios(*REFUND_ORDERS)
    base = run(tmp_path, rows, name="base")
    for n in range(3):
        moved = [reorder(s, *REFUND_ORDERS[s["id"]][n]) for s in rows if n < len(REFUND_ORDERS[s["id"]])]
        got = run(tmp_path, moved, name=f"order{n}")
        for s in moved:
            assert final(got[s["id"]]) == final(base[s["id"]]), (s["id"], s["arrival_order"])
            assert not {st["state"] for st in got[s["id"]]["storylines"]} & TERMINAL
    assert [st["state"] for st in base["S055"]["storylines"]] == ["acknowledged"]
    assert [st["state"] for st in base["S073"]["storylines"]] == ["acknowledged"]


CHAT_ORDERS = {
    "S003": ("s003-2", "s003-chat1", "s003-1"),
    "S028": ("s028-chat1", "s028-1"),
    "S087": ("s087-chat1", "s087-1"),
    "S115": ("s115-chat1", "s115-1"),
    "S145": ("s145-3", "s145-2", "s145-chat1", "s145-1"),
}


def test_the_users_words_before_their_mail_are_kept(tmp_path: Path) -> None:
    """ "I already shipped it", "I already paid", "I already cancelled", "I already answered by phone", said
    before the mail they are about is read: kept as pending evidence, and placed when the storyline opens,
    judged at the moment they were said. Each ends as it does when the mail is read first."""
    rows = scenarios(*CHAT_ORDERS)
    base = run(tmp_path, rows, name="base")
    got = run(tmp_path, [reorder(s, *CHAT_ORDERS[s["id"]]) for s in rows], name="chat-first")
    for s in rows:
        assert final(got[s["id"]]) == final(base[s["id"]]), s["id"]
        chat = f"{s['id'].lower()}-chat1"
        assert any(short(i) == chat for st in got[s["id"]]["storylines"] for i in st["items"]), s["id"]


def test_the_shuffle_option_keeps_every_item_and_the_chat_turns_places() -> None:
    adapter = load("storylines_adapter")
    (s145,) = scenarios("S145")
    for seed in ("1", "2", "3"):
        moved = adapter.arrival(s145, seed, False)
        assert sorted(moved) == sorted(s145["arrival_order"])
        kept = adapter.arrival(s145, seed, True)
        assert kept.index("s145-chat1") == s145["arrival_order"].index("s145-chat1")
        assert adapter.arrival(s145, seed, True) == kept  # seeded: the same order every time
    assert adapter.arrival(s145, None, False) == s145["arrival_order"]


# --- the model's doubt words, made unstable ----------------------------------------------------------------

# the rows whose outcome the noise changed before round 4 (seed 1): every playbook, openers, steps and closes
NOISY = (
    "S005 S010 S014 S016 S017 S018 S021 S022 S023 S026 S030 S031 S038 S039 S041 S048 S049 S058 S060 S072 "
    "S076 S084 S085 S086 S089 S091 S093 S094 S101 S102 S105 S106 S112 S114 S118 S120 S126 S129 S130 S133 "
    "S139 S144 S145 S150 S152 S157 S162 S164 S170"
).split()


def test_unstable_confidence_words_change_no_storyline(tmp_path: Path) -> None:
    """`--noise`: a seeded fifth of the events read at medium with a second kind, as the real model's words
    flip between identical runs. The items each storyline gathers stay the clean run's, and nothing closes
    that should not (a close that doubts keeps its question, on its storyline)."""
    score = load("score")
    rows = scenarios(*NOISY)
    clean = score.score(rows, list(run(tmp_path, rows, name="clean").values()))
    for seed in ("1", "2", "3"):
        got = run(tmp_path, rows, name=f"noise{seed}", noise=seed, noise_frac=0.2, noise_conf="medium",
                  noise_alt=True)  # fmt: skip
        report = score.score(rows, list(got.values()))
        assert report["false_close"]["count"] == 0, seed
        complete = report["storyline_completeness"]["value"]
        assert complete >= clean["storyline_completeness"]["value"] - 0.02, (seed, complete)
        # the noise was there: events read at medium moved their storylines all the same
        reasons = {e["lane_reason"] for p in got.values() for e in p["events"]}
        assert reasons & {"expected_step", "corroborated", "medium_confidence", "high_stakes"}, seed
