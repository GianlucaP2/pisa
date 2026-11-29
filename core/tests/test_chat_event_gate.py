"""A chat turn through the structural gate (V017-DESIGN 2.12): the user's words are one owner chunk, the
tool's
arguments are an event's fields, and `gate.check` keeps or refuses them as it does for mail. Invented turns in
four languages, no model, no database."""

from datetime import UTC, datetime

import pytest

from pisa.domain import chat_turn, gate
from pisa.domain.playbooks import CATALOG

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
SEEN = gate.Seen(True, NOW, "Europe/Rome")


def check(words: str, **given: str | bool) -> gate.Understood:
    fields = {"refers_to": "o1", "kind": "shipped", "quote": words, "status": "done"} | given
    event = chat_turn.ChatEvent(**fields)  # type: ignore[arg-type]
    chunk = chat_turn.Words(words)
    kind = str(fields["kind"])
    playbook = next(n for n, pb in CATALOG.playbooks.items() if kind in pb.kinds)  # a storyline that has it
    slots = {"o1": gate.Slot("story-1", playbook), "o2": gate.Slot("story-2", "matter")}
    got = chat_turn.extraction(event, chunk, playbook=playbook, slot=event.refers_to, lang="en")
    return gate.check(SEEN, [chunk], slots, got)


def why(found: gate.Understood) -> list[str]:
    return [reason for _, reason in found.dropped]


@pytest.mark.parametrize(
    ("words", "kind"),
    [
        ("Ho già spedito il pacco", "shipped"),
        ("I already paid the invoice", "paid"),
        ("Ya está resuelto", "acknowledged"),
        ("C'est annulé", "cancelled"),
    ],
)
def test_an_owner_chunk_passes(words: str, kind: str) -> None:
    status = "refused" if kind == "cancelled" else "done"
    found = check(words, kind=kind, status=status)
    assert why(found) == [] and len(found.events) == 1
    ev = found.events[0]
    assert (ev.kind, ev.actor, ev.storyline, ev.asserted) == (kind, "owner", "story-1", True)


def test_words_not_said_this_turn_are_refused() -> None:
    assert why(check("Ho già spedito", quote="Ho già pagato")) == ["quote_not_verbatim"]
    assert why(check("Ho già spedito", quote="ok")) == ["quote_not_verbatim"]  # too short to show anything
    # an email's sentence the user did not say
    assert why(check("What does the mail say?", quote="I already shipped it")) == ["quote_not_verbatim"]


def test_a_kind_the_owner_cannot_author_is_refused() -> None:
    assert "request_to_owner" not in chat_turn.OWNER_KINDS and "refund_refused" not in chat_turn.OWNER_KINDS
    found = check("Mi hanno chiesto una foto", kind="request_to_owner", status="requested")
    assert found.events == [] and why(found) == ["wrong_author"]


@pytest.mark.parametrize("status", ["requested", "promised", "tentative", "refused"])
def test_only_the_status_the_act_asserts_steps(status: str) -> None:
    found = check("Hai spedito? Devo spedire. Non ancora.", quote="Devo spedire", status=status)
    assert len(found.events) == 1 and found.events[0].asserted is False


def test_a_status_the_kind_asserts_is_kept() -> None:
    assert check("Ho spedito", status="done").events[0].asserted is True


def test_a_bad_ref_is_read_as_new_and_the_linker_decides() -> None:
    found = check("Ho spedito", refers_to="o9")
    assert found.events[0].storyline is None and found.counts["refers_unknown"] == 1


def test_a_date_is_the_words_as_said() -> None:
    found = check("Ho spedito ieri", when="ieri")
    assert found.events[0].when_expr == "ieri"
    dropped = check("Ho spedito ieri", when="domani")  # not in the words: the date goes, the event stays
    assert dropped.events[0].when_expr is None and dropped.counts["when_not_verbatim"] == 1


def test_closing_needs_the_storyline_named() -> None:
    keys, who = ["ORD-12345"], ["Lena Bianchi", "market"]
    assert chat_turn.names("Ho spedito ORD-12345", keys=keys, who=who)  # its key, whole
    assert not chat_turn.names("Ho spedito ORD-123456", keys=keys, who=who)  # not the whole token
    assert chat_turn.names("Risolto con Lena", keys=keys, who=who)  # the other side's stored name
    assert not chat_turn.names("Risolto con Len", keys=keys, who=who)  # a part too short or not said
    assert not chat_turn.names("Risolto", keys=keys, who=who)  # nothing names it
