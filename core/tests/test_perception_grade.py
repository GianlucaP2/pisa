"""The grade function (spec 3.5): pure, from the supports alone. Each rule of the table, independence clause
by clause, expiry, and the properties of the corroboration rule: under `strict` evidence made by models alone
is never above a hypothesis; under `two_reads` it is at most `corroborated`, and only from two independent
observations read in two model calls; under both a single call never corroborates, and trust or taint never
changes a grade (an outside segment with taint `none` is evidence like any other)."""

from dataclasses import replace
from itertools import combinations
from uuid import UUID, uuid4

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pisa.perception.store.grade import (
    KINDS,
    MAKERS,
    Corroboration,
    SupportFacts,
    confirmed_by,
    grade,
    independent,
)

CALL_1, CALL_2 = uuid4(), uuid4()
CORROBORATIONS: tuple[Corroboration, ...] = ("strict", "two_reads")


def obs(n: int) -> bytes:
    return bytes([n]) * 32


def seg(n: int) -> bytes:
    return bytes([100 + n]) * 32


def ev(
    n: int,
    *,
    by: str = "model",
    turn: UUID | None = CALL_1,
    sense: str = "mail",
    author: str = "counterpart",
    **kw,
) -> SupportFacts:
    """Evidence from observation `n`, segment `n`."""
    fields = {
        "kind": "evidence", "added_by": by, "observation_id": obs(n), "sense": sense, "trust": "outside",
        "turn_id": turn if by == "model" else None, "segment_id": seg(n), "author": author, "origin": "new",
        "content_sha": bytes([200 + n]) * 32, "fidelity": "rendition",
    }  # fmt: skip
    fields.update(kw)
    return SupportFacts(**fields)


def test_one_maker_one_turn_is_a_hypothesis() -> None:
    assert grade([ev(1)], corroboration="strict") == ("hypothesis", ("evidence",))
    assert grade([ev(1), ev(2, sense="chat", author="owner")], corroboration="strict") == (
        "hypothesis",
        ("evidence",),
    )


def test_nothing_is_a_hypothesis_with_no_basis() -> None:
    assert grade([], corroboration="strict") == ("hypothesis", ())


def test_models_alone_never_corroborate_even_across_calls() -> None:
    two_calls = [ev(1, turn=CALL_1), ev(2, turn=CALL_2, sense="chat", author="owner")]
    assert grade(two_calls, corroboration="strict")[0] == "hypothesis"


def test_two_reads_lets_two_calls_corroborate_but_never_confirm() -> None:
    two_calls = [ev(1, turn=CALL_1), ev(2, turn=CALL_2, sense="chat", author="owner")]
    assert grade(two_calls, corroboration="two_reads") == ("corroborated", ("evidence",))
    assert grade(two_calls, corroboration="strict") == ("hypothesis", ("evidence",))


def test_two_reads_still_needs_independence_and_two_calls() -> None:
    same_obs = [ev(1, turn=CALL_1), ev(1, turn=CALL_2, segment_id=seg(2))]
    same_call = [ev(1, turn=CALL_1), ev(2, turn=CALL_1, sense="chat", author="owner")]
    no_call = [ev(1, turn=None), ev(2, turn=None, sense="chat", author="owner")]
    for supports in (same_obs, same_call, no_call):
        assert grade(supports, corroboration="two_reads")[0] == "hypothesis"


def test_the_rules_agree_when_one_support_is_not_from_a_model() -> None:
    model, code = ev(1), ev(2, by="code", sense="chat", author="owner")
    for rule in ("strict", "two_reads"):
        assert grade([model, code], corroboration=rule) == ("corroborated", ("evidence",))


def test_an_unknown_rule_is_refused() -> None:
    with pytest.raises(ValueError, match="corroboration_unknown"):
        grade([ev(1)], corroboration="loose")  # type: ignore[arg-type]


def test_independent_evidence_with_one_not_from_a_model_corroborates() -> None:
    model, code = ev(1), ev(2, by="code", sense="chat", author="owner")
    assert grade([model, code], corroboration="strict") == ("corroborated", ("evidence",))
    assert (
        grade(
            [ev(1, by="code"), ev(2, by="code", sense="api.courier", author="system")], corroboration="strict"
        )[0]
        == "corroborated"
    )


def test_the_same_observation_corroborates_nothing() -> None:
    a = ev(1)
    b = ev(1, by="code", segment_id=seg(9), author="owner", content_sha=b"\x01" * 32)
    assert not independent(a, b)
    assert grade([a, b], corroboration="strict")[0] == "hypothesis"


def test_the_same_author_and_sense_corroborate_nothing() -> None:
    a, b = ev(1), ev(2, by="code")  # both a counterpart's mail
    assert grade([a, b], corroboration="strict")[0] == "hypothesis"
    assert (
        grade([a, replace(b, author="third_party")], corroboration="strict")[0] == "corroborated"
    )  # another author
    assert (
        grade([a, replace(b, sense="api.courier")], corroboration="strict")[0] == "corroborated"
    )  # another sense


def test_a_quote_of_the_other_is_not_independent() -> None:
    owner_text = ev(1, by="code", sense="chat", author="owner")
    quoted = ev(2, author="owner", origin="quoted", quote_of=seg(1))
    assert not independent(owner_text, quoted) and not independent(quoted, owner_text)
    assert (
        grade([owner_text, replace(quoted, author="counterpart")], corroboration="strict")[0] == "hypothesis"
    )


def test_a_forwarded_or_quoted_copy_is_not_independent() -> None:
    first = ev(1, by="code")
    copy = ev(2, author="third_party", origin="forwarded", content_sha=first.content_sha)
    assert grade([first, copy], corroboration="strict")[0] == "hypothesis"
    assert (
        grade([first, replace(copy, origin="new")], corroboration="strict")[0] == "corroborated"
    )  # the same words, written anew


def test_two_readings_of_one_blob_are_not_independent() -> None:
    blob = b"\x07" * 32
    a = ev(1, by="code", blob=blob, fidelity="reading")
    b = ev(2, sense="photo", author="third_party", blob=blob, fidelity="reading")
    assert grade([a, b], corroboration="strict")[0] == "hypothesis"
    assert grade([a, replace(b, blob=b"\x08" * 32)], corroboration="strict")[0] == "corroborated"


def test_one_model_call_never_corroborates_itself() -> None:
    a = ev(1, turn=CALL_1)
    b = ev(2, turn=CALL_1, sense="chat", author="owner")
    assert not independent(a, b)
    a_untagged, b_untagged = replace(a, turn_id=None), replace(b, turn_id=None)
    assert not independent(a_untagged, b_untagged)  # no call id: assumed one call


def test_a_structure_support_from_code_corroborates() -> None:
    structure = SupportFacts("structure", "code", obs(3), "mail", "outside")
    assert grade([ev(1), structure], corroboration="strict") == ("corroborated", ("evidence", "structure"))
    assert grade([ev(1), replace(structure, added_by="model")], corroboration="strict") == (
        "hypothesis",
        ("evidence",),
    )
    assert grade([ev(1), replace(structure, state="expired")], corroboration="strict") == (
        "hypothesis",
        ("evidence",),
    )


def test_a_key_match_by_code_on_a_span_that_is_not_a_reading_confirms() -> None:
    key = SupportFacts(
        "key_match", "code", obs(1), "mail", "outside", segment_id=seg(1), fidelity="rendition"
    )
    assert grade([ev(1), key], corroboration="strict") == ("confirmed", ("evidence", "key_match"))
    assert confirmed_by(*grade([ev(1), key], corroboration="strict")) == "key"
    for fidelity in ("source", "decoded"):
        assert grade([replace(key, fidelity=fidelity)], corroboration="strict")[0] == "confirmed"
    assert grade([replace(key, fidelity="reading")], corroboration="strict")[0] == "hypothesis"
    assert grade([replace(key, as_read=True)], corroboration="strict")[0] == "hypothesis"
    assert grade([replace(key, added_by="model")], corroboration="strict")[0] == "hypothesis"
    # a key match rests on the live key facets, not on the text: it holds after the source expires
    assert grade([replace(key, state="expired")], corroboration="strict")[0] == "confirmed"


def test_the_owners_answer_confirms_and_outlives_its_source() -> None:
    answer = SupportFacts("owner", "owner", obs(5), "chat", "owner_proven", segment_id=seg(5), author="owner")
    assert grade([ev(1), answer], corroboration="strict") == ("confirmed", ("evidence", "owner"))
    assert confirmed_by("confirmed", ("evidence", "key_match", "owner")) == "owner"
    assert grade([replace(answer, state="expired")], corroboration="strict")[0] == "confirmed"
    assert grade([replace(answer, trust="owner_likely")], corroboration="strict")[0] == "hypothesis"
    assert grade([replace(answer, added_by="code")], corroboration="strict")[0] == "hypothesis"
    assert confirmed_by("corroborated", ("structure",)) is None


def test_expired_evidence_is_history_not_corroboration() -> None:
    a, b = ev(1), ev(2, by="code", sense="chat", author="owner")
    assert grade([a, replace(b, state="expired")], corroboration="strict") == ("hypothesis", ("evidence",))
    assert grade([replace(a, state="expired"), replace(b, state="expired")], corroboration="strict") == (
        "hypothesis",
        (),
    )


def test_instructions_signatures_and_boilerplate_support_nothing() -> None:
    code = ev(2, by="code", sense="chat", author="owner")
    assert grade([ev(1, instruction=True), code], corroboration="strict") == ("hypothesis", ("evidence",))
    for origin in ("signature", "boilerplate"):
        assert grade([ev(1, origin=origin)], corroboration="strict") == ("hypothesis", ())
    assert grade([replace(code, segment_id=None)], corroboration="strict") == (
        "hypothesis",
        (),
    )  # evidence must point at a span


def test_an_outside_segment_with_taint_none_is_evidence_like_any_other() -> None:
    """A1's ruling 7: the gate's `none` adds no taint and grants no trust."""
    outside = ev(1, by="code", outside=True, trust="outside")
    owned = ev(1, by="code", outside=False, trust="owner_proven")
    partner = ev(2, sense="chat", author="owner")
    assert (
        grade([outside, partner], corroboration="strict")
        == grade([owned, partner], corroboration="strict")
        == ("corroborated", ("evidence",))
    )
    assert (
        grade([outside], corroboration="strict")
        == grade([owned], corroboration="strict")
        == ("hypothesis", ("evidence",))
    )
    # and it never stands for the owner, whatever kind it is filed as
    as_owner = replace(outside, kind="owner", added_by="owner")
    assert grade([as_owner], corroboration="strict") == ("hypothesis", ())


_bytes = st.sampled_from([obs(1), obs(2), obs(3)])
_maybe = st.one_of(st.none(), st.sampled_from([seg(1), seg(2), seg(3)]))
_turns = st.sampled_from([CALL_1, CALL_2, None])


def _support(
    added_by: st.SearchStrategy[str], kind: st.SearchStrategy[str]
) -> st.SearchStrategy[SupportFacts]:
    return st.builds(
        SupportFacts,
        kind=kind,
        added_by=added_by,
        observation_id=_bytes,
        sense=st.sampled_from(["mail", "chat", "photo", "api.courier"]),
        trust=st.sampled_from(["owner_proven", "owner_likely", "known", "outside", "lookalike"]),
        state=st.sampled_from(["resolved", "expired"]),
        turn_id=_turns,
        segment_id=_maybe,
        author=st.sampled_from(["owner", "counterpart", "third_party", "system", None]),
        origin=st.sampled_from(["new", "quoted", "forwarded", "scene", "structured", None]),
        instruction=st.booleans(),
        outside=st.booleans(),
        quote_of=_maybe,
        content_sha=st.one_of(st.none(), _bytes),
        fidelity=st.sampled_from(["source", "rendition", "decoded", "reading", None]),
        as_read=st.booleans(),
        blob=st.one_of(st.none(), _bytes),
    )


@settings(max_examples=400, deadline=None)
@given(st.lists(_support(st.just("model"), st.sampled_from(KINDS)), max_size=8))
def test_property_strict_model_made_supports_alone_are_never_above_a_hypothesis(
    supports: list[SupportFacts],
) -> None:
    assert grade(supports, corroboration="strict")[0] == "hypothesis"


@settings(max_examples=400, deadline=None)
@given(st.lists(_support(st.just("model"), st.sampled_from(KINDS)), max_size=8))
def test_property_two_reads_model_evidence_is_at_most_corroborated_and_needs_two_calls(
    supports: list[SupportFacts],
) -> None:
    g, _ = grade(supports, corroboration="two_reads")
    assert g != "confirmed"
    if g == "corroborated":
        counted = [
            s
            for s in supports
            if s.kind == "evidence"
            and s.state == "resolved"
            and not s.instruction
            and s.origin not in ("signature", "boilerplate")
        ]
        assert any(a.turn_id != b.turn_id and independent(a, b) for a, b in combinations(counted, 2))


@settings(max_examples=400, deadline=None)
@given(
    st.lists(_support(st.sampled_from(["model", "code"]), st.just("evidence")), max_size=6),
    st.sampled_from(CORROBORATIONS),
)
def test_property_a_single_call_never_corroborates(supports: list[SupportFacts], rule: Corroboration) -> None:
    """Evidence all added by one model call (the same turn, or none) is a hypothesis, under either rule."""
    one_call = [replace(s, added_by="model", turn_id=CALL_1) for s in supports]
    assert grade(one_call, corroboration=rule)[0] == "hypothesis"


@settings(max_examples=400, deadline=None)
@given(
    st.lists(_support(st.sampled_from(MAKERS), st.sampled_from(KINDS)), max_size=6),
    st.sampled_from(["owner_likely", "known", "outside", "lookalike", "owner_proven"]),
    st.booleans(),
    st.sampled_from(CORROBORATIONS),
)
def test_property_trust_and_taint_change_no_grade_but_the_owners(
    supports: list[SupportFacts], trust: str, outside: bool, rule: Corroboration
) -> None:
    """Only an owner support reads the observation's trust; nothing reads `outside`."""
    moved = [s if s.kind == "owner" else replace(s, trust=trust, outside=outside) for s in supports]
    assert grade(moved, corroboration=rule) == grade(supports, corroboration=rule)
    flipped = [replace(s, outside=not s.outside) for s in supports]
    assert grade(flipped, corroboration=rule) == grade(supports, corroboration=rule)
