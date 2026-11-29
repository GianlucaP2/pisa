"""Evidence by pointer: the quote is a locator, the evidence is the stored chunk's own text, cut by code. The
cases are shaped like the ones a real model run lost (a repaired typo, a dropped accent, a dropped order
number, two sentences joined); the text is invented."""

import random

import pytest

from pisa.domain import gate
from pisa.domain.tiering import tier_inputs
from tests import gate_world
from tests.gate_world import Chunk, event

IT_ASK = "Puo mandarmi il preventivo per il progetto del sito?"
IT_ID = "Puo inviarmi ragione sociale e partita IVA per la fattura?"
DE_SHIP = "Ihre Bestellung ORD-88773 wurde mit SchnellPost Süd versandt."
IT_TWO = (
    "Per emettere la fattura ci mancano ancora la denominazione sociale e il numero di partita IVA. "
    "Può scriverceli?"
)
DE_ASK = "Könnten Sie mir das Angebot für das Website-Projekt schicken?"

# (kind, chunk text, the quote the model gave)
REAL = [
    ("request_to_owner", IT_ASK, "Puoi mandarmi il preventivo per il progetto del sito?"),  # S118
    ("request_to_owner", IT_ID, "Puoi inviarmi ragione sociale e partita IVA per la fattura?"),  # S126
    ("shipped", DE_SHIP, "Ihre Bestellung wurde mit SchnellPost Süd versandt."),  # S152
    (
        "request_to_owner",
        IT_TWO,
        "Per permettere la fattura ci mancano ancora la denominazione sociale e il numero di partita IVA. "
        "Può scriverceli?",
    ),  # S139
    (
        "request_to_owner",
        "Per emettere la fattura ci mancano ancora la denominazione sociale e il numero di partita IVA.",
        "Per permettere la fattura ci mancano ancora la denominazione sociale e il numero di partita IVA.",
    ),  # S142
    (
        "request_to_owner",
        "Könnten Sie mir das Angebot für das Website-Projekt schicken?",
        "Könntet Sie mir das Angebot für das Website-Projekt schicken?",
    ),  # S166
]


KEPT = REAL[3:]  # one slip in a long word (S139, S142, S166)
REFUSED = REAL[:3]  # a short word retyped (S118, S126: "Puoi" for "Puo"), a word dropped (S152)
DE_QUOTE = REAL[5][2]


def kept(text: str, quote: str, kind: str = "request_to_owner", **kw: object) -> gate.Understood:
    return gate_world.check([Chunk("c0", text)], [event(kind, quote)], **kw)  # type: ignore[arg-type]


@pytest.mark.parametrize(("kind", "text", "quote"), KEPT)
def test_a_near_copy_keeps_the_event_with_the_chunks_own_text(kind: str, text: str, quote: str) -> None:
    assert gate.quoted_in(quote, text) is None  # today's fold refuses it
    found = kept(text, quote, kind)
    [ev] = found.events
    assert ev.quote == text and "quote_relocated" in ev.flags
    assert found.counts.get("quote_relocated") == 1 and found.dropped == []


@pytest.mark.parametrize(("kind", "text", "quote"), REFUSED)
def test_a_copy_with_a_short_word_retyped_or_a_word_dropped_is_refused(
    kind: str, text: str, quote: str
) -> None:
    """A1's ruling on E1 RL-1: a word dropped (a "not" in or out has the same shape) or a short word changed
    is no copy; the event is dropped as before this round."""
    found = kept(text, quote, kind)
    assert found.events == [] and [w for _, w in found.dropped] == ["quote_not_verbatim"]


def test_a_verbatim_quote_is_not_relocated() -> None:
    [ev] = kept(IT_TWO, "Per emettere la fattura ci mancano ancora la denominazione sociale").events
    assert "quote_relocated" not in ev.flags and ev.quote.startswith("Per emettere")


def test_two_sentences_joined_show_the_whole_chunk_not_the_first_sentence() -> None:
    [ev] = kept(IT_TWO, REAL[3][2]).events
    assert ev.quote.endswith("Può scriverceli?")


def test_a_near_copy_in_a_long_chunk_shows_its_sentence() -> None:
    other = "Grazie per la pazienza di questi giorni, ci fa molto piacere lavorare con voi. Saluti."
    text = f"{other} {IT_ID} Ci dica quando e comodo per voi."
    text = f"{other} {DE_ASK} Ci dica quando e comodo per voi."
    [ev] = kept(text, DE_QUOTE).events
    assert ev.quote == DE_ASK and "quote_relocated" in ev.flags


def test_a_long_chunk_with_no_near_sentence_is_refused() -> None:
    text = " ".join(f"Frase numero {n} della lettera." for n in range(6))
    found = kept(text, "Puoi mandarmi il preventivo per il progetto del sito?")
    assert found.events == [] and [w for _, w in found.dropped] == ["quote_not_verbatim"]


def _slipped(text: str, seed: int) -> str:
    """One letter of one long word changed (a retyped word, the only slip a copy may have)."""
    rnd = random.Random(seed)  # noqa: S311  (a seeded test shuffle)
    words = text.split()
    long = [i for i, w in enumerate(words) if len(w) >= 6 and not any(c.isdigit() for c in w)]
    i = rnd.choice(long)
    w = words[i]
    k = rnd.randrange(1, len(w) - 1)
    words[i] = w[:k] + ("x" if w[k] != "x" else "y") + w[k + 1 :]
    return " ".join(words)


def _dropped(text: str, seed: int) -> str:
    rnd = random.Random(seed)  # noqa: S311
    words = text.split()
    del words[rnd.randrange(1, len(words) - 1)]
    return " ".join(words)


@pytest.mark.parametrize("seed", range(15))
@pytest.mark.parametrize("text", [IT_ASK, IT_ID, DE_SHIP, DE_ASK])
def test_one_slip_in_a_long_word_resolves_to_the_chunk(text: str, seed: int) -> None:
    [ev] = kept(text, _slipped(text, seed), "shipped" if text == DE_SHIP else "request_to_owner").events
    assert ev.quote == text and "quote_relocated" in ev.flags  # never the model's words


@pytest.mark.parametrize("seed", range(15))
@pytest.mark.parametrize("text", [IT_ASK, IT_ID, DE_SHIP, DE_ASK])
def test_a_dropped_word_is_refused(text: str, seed: int) -> None:
    assert kept(text, _dropped(text, seed), "shipped" if text == DE_SHIP else "request_to_owner").events == []


def test_two_slips_are_refused() -> None:
    # "Könnten" and "Website-Projekt" both retyped: two slips are no copy
    assert kept(DE_ASK, "Könntet Sie mir das Angebot für das Webseite-Projekt schicken?").events == []


def test_a_slipped_sentence_of_a_long_chunk_resolves_to_the_sentence() -> None:
    filler = "Siamo in ufficio fino a giovedi e poi in ferie per una settimana intera. Grazie a tutti."
    text = f"{filler} {IT_ID} {filler}"
    for seed in range(12):
        [ev] = kept(text, _slipped(IT_ID, seed)).events
        assert ev.quote == IT_ID


def test_a_one_word_flip_reaches_only_the_forse_lane() -> None:
    """The residual case A1 accepted: "possible" and "impossible" are one slip apart. The event is relocated,
    shows the source's own words, and never acts: it waits in Forse, where the user reads the source."""
    text = "Is it impossible to send the parcel this week?"
    [ev] = kept(text, "Is it possible to send the parcel this week?").events
    assert ev.quote == text and "quote_relocated" in ev.flags
    for closes in (False, True):
        assert _verdict(ev, closes=closes) == ("forse", "quote_relocated")


# -- what stays refused -------------------------------------------------------------------------------------


def test_an_instruction_chunk_stays_refused() -> None:
    found = gate_world.check(
        [Chunk("c0", IT_ASK)], [event("request_to_owner", REAL[0][2])], labels={"c0": "instruction"}
    )
    assert found.events == [] and [w for _, w in found.dropped] == ["instruction_in_text"]


def test_a_quoted_chunk_stays_refused() -> None:
    found = gate_world.check([Chunk("c0", IT_ASK, origin="quoted")], [event("request_to_owner", REAL[0][2])])
    assert found.events == [] and [w for _, w in found.dropped] == ["quoted_text"]


def test_the_subject_line_is_never_relocated() -> None:
    found = gate_world.check([Chunk("s", IT_ASK)], [event("request_to_owner", REAL[0][2], ids=("s",))])
    assert found.events == [] and [w for _, w in found.dropped] == ["quote_not_verbatim"]


def test_a_long_chunk_is_not_shown_whole() -> None:
    text = IT_ASK + " " + " ".join(f"Altra frase numero {n} della lettera." for n in range(3))
    found = kept(text, "Puoi mandarmi il preventivo per un progetto del tutto diverso da questo?")
    assert found.events == []
    wide = "Puo mandarmi " + "il preventivo per il progetto del sito " * 8 + "?"  # one sentence, over the cap
    assert kept(wide, "Puoi mandarmi qualcosa che non c'e nel testo").events == []


def test_a_quote_citing_a_chunk_the_item_lacks_stays_refused() -> None:
    found = gate_world.check([Chunk("c0", IT_ASK)], [event("request_to_owner", REAL[0][2], ids=("c9",))])
    assert found.events == [] and [w for _, w in found.dropped] == ["chunk_unknown"]


def test_a_stitched_quote_stays_refused() -> None:
    assert kept(IT_TWO, "Per emettere la fattura ... Può scriverceli?").events == []
    two = [Chunk("c0", IT_ASK), Chunk("c1", DE_ASK)]
    found = gate_world.check(two, [event("request_to_owner", REAL[0][2], ids=("c0", "c1"))])
    assert found.events == []  # two chunks: nothing says which one the quote points at


def test_effects_evidence_is_the_chunks_own_text() -> None:
    from pisa.domain.playbooks import EFFECT_KEYS

    kind = next(k for k, v in EFFECT_KEYS.items() if v)
    key = EFFECT_KEYS[kind][0]
    chunks = [Chunk("c0", IT_ID)]
    chunks = [Chunk("c0", DE_ASK)]
    ok = gate_world.check(chunks, [], effects=[gate.EffectOut(kind, key, "c0", DE_QUOTE, None)])
    assert [(e.evidence, e.relocated) for e in ok.effects] == [(DE_ASK, True)]
    subject = gate_world.check(
        [Chunk("s", IT_ID)], [], effects=[gate.EffectOut(kind, key, "s", REAL[1][2], None)]
    )
    assert subject.effects == [] and subject.counts.get("evidence_not_verbatim") == 1


# -- the tier ----------------------------------------------------------------------------------------------


def _verdict(ev: gate.Event, closes: bool, *, grade: str = "hard") -> tuple[str, str]:
    from pisa.catalog.tiers import decide
    from pisa.domain.playbooks import CATALOG

    inputs = tier_inputs(
        ev, grade=grade, stakes="normal", sender_rule="none", closes=closes, instruction=False, joins=True
    )
    lane, reason, _ = decide(CATALOG.tiers, inputs)
    return lane, reason


def test_relocated_evidence_keeps_the_question_on_a_closing_and_a_step() -> None:
    [ev] = kept(DE_ASK, DE_QUOTE).events
    assert _verdict(ev, closes=True) == ("forse", "quote_relocated")
    # a step keeps the question too (E1 RL-1: a near copy can say the opposite)
    assert _verdict(ev, closes=False) == ("forse", "quote_relocated")
    [plain] = kept(DE_SHIP, "Ihre Bestellung ORD-88773 wurde mit SchnellPost Süd versandt").events
    assert _verdict(plain, closes=True)[0] == "act"


def test_the_user_s_own_relocated_closing_waits_too() -> None:
    [ev] = kept(IT_TWO, REAL[3][2], "request_to_owner", owner=True).events
    assert _verdict(ev, closes=True)[0] == "forse"


def test_nothing_fabricated_is_ever_shown() -> None:
    for kind, text, quote in REAL:
        for ev in kept(text, quote, kind).events:
            assert gate.fold(ev.quote) in gate.fold(text)


@pytest.mark.parametrize("text", [IT_ASK, IT_TWO])
@pytest.mark.parametrize(
    "quote",
    [
        "Zxqv wkjh plmn qrst",  # no run shared
        "Il bonifico parte domani mattina presto, grazie",  # a few short runs, under half
        "Puoi mandare una fotografia del danno subito ieri",  # shares "Puo", "mand", "il", under half
    ],
)
def test_a_quote_the_chunk_does_not_hold_stays_refused(text: str, quote: str) -> None:
    found = kept(text, quote)
    assert found.events == [] and [w for _, w in found.dropped] == ["quote_not_verbatim"]


# --- E1 RL-1: a near copy can say the opposite, so relocated evidence never acts ----------------------------

RL1 = [
    ("I will pay the invoice tomorrow", "I will not pay the invoice tomorrow."),
    ("We have shipped your order today", "We have not shipped your order today."),
    ("The meeting is confirmed for Monday", "The meeting is cancelled for Monday."),
    ("Non pagherò la fattura domani", "Pagherò la fattura domani."),
]


@pytest.mark.parametrize(("quote", "text"), RL1)
def test_a_near_copy_that_flips_the_meaning_is_only_ever_relocated(quote: str, text: str) -> None:
    """Code can't tell a typo from a negation without words (D-141): such a quote is relocated, never
    verbatim, so the event carries `quote_relocated` and the tier table keeps the question (below)."""
    got = gate.resolve_evidence(quote, text, relocate=True)
    assert got is None or got[1] is True


@pytest.mark.parametrize(
    ("quote", "text"),
    [
        ("Your refund of 90 EUR was approved", "Your refund of 900 EUR was approved."),
        ("Your refund of 900 EUR was approved", "Your refund of 90 EUR was approved."),
        ("The appointment is on 12 December", "The appointment is on 13 December."),
        ("Order ORD-12345 has shipped", "Order ORD-12346 has shipped."),
    ],
)
def test_a_near_copy_that_changes_a_number_is_refused(quote: str, text: str) -> None:
    assert gate.resolve_evidence(quote, text, relocate=True) is None


def test_a_number_the_quote_left_out_is_a_dropped_word() -> None:
    """S152: the model dropped the order number. A word dropped is no copy (A1's ruling on RL-1)."""
    got = gate.resolve_evidence(
        "Ihre Bestellung wurde mit SchnellPost Süd versandt.",
        "Ihre Bestellung ORD-88773 wurde mit SchnellPost Süd versandt.",
        relocate=True,
    )
    assert got is None


@pytest.mark.parametrize("closes", [False, True])
@pytest.mark.parametrize("by_owner", [False, True])
@pytest.mark.parametrize("confidence", ["high", "medium", "low"])
def test_relocated_evidence_never_acts(closes: bool, by_owner: bool, confidence: str) -> None:
    """E1 RL-1: an expected, hard-linked step on relocated evidence keeps the question at any confidence, and
    so does a close and the user's own words; on an opener it opens provisional (the row's marker)."""
    import dataclasses

    from pisa.catalog.tiers import TierInputs, decide
    from pisa.domain.playbooks import CATALOG

    names = {f.name for f in dataclasses.fields(TierInputs)}
    base: dict[str, object] = dict(
        gate="flagged", flag="quote_relocated", grade="hard", confidence=confidence, status="done",
        conditional=False, stakes="normal", sender_rule="none", closes=closes, by_owner=by_owner,
        instruction=False, asserted=True, origin="new", joins=True, expected=True,
    )  # fmt: skip
    base = {k: v for k, v in base.items() if k in names} | {k: False for k in names - set(base)}
    lane, reason, _ = decide(CATALOG.tiers, TierInputs(**base))  # type: ignore[arg-type]
    assert (lane, reason) == ("forse", "quote_relocated")
    row = next(r for r in CATALOG.tiers.rows if r.reason == "quote_relocated")
    assert row.provisional


def test_quote_relocated_is_named_before_every_other_flag() -> None:
    from pisa.domain.tiering import FLAG_ORDER

    assert FLAG_ORDER[0] == "quote_relocated"


def test_a_relocated_effect_is_marked_and_never_kept_as_a_fact() -> None:
    from pisa.services import storylines

    src = __import__("inspect").getsource(storylines.note_effects)
    assert "if eff.relocated:" in src and src.index("if eff.relocated:") < src.index('"effect",')


# --- round 6 (§49): only the item's own new text moves a storyline -----------------------------------------


def test_a_forwarded_body_in_the_users_sent_mail_is_not_the_users_word() -> None:
    """S070's shape (en): the user's own SENT mail forwards a refund request inline. The forwarded body is
    not the user's new text: an owner-only kind cited on it is refused, and the shop's kind cited on it is
    kept as forwarded words, never the user's word (`by_owner`), never replayed."""
    from datetime import UTC, datetime

    from pisa.connectors.google.gmail import header_date_reader
    from pisa.domain.mail_segments import MailInput, segments

    me = "me@example.org"
    text = (
        "See below.\n\n---------- Forwarded message ---------\nFrom: Pat Doe <pat@example.net>\n"
        "Date: Thu, 12 Nov 2026 15:18\nSubject: Refund\nTo: Me <me@example.org>\n\n"
        "I would like a full refund, please.\n"
    )
    cut = [
        c
        for c in segments(
            MailInput(sender=me, owner_addresses=frozenset({me}), text=text),
            dated=header_date_reader(datetime(2026, 11, 28, tzinfo=UTC), "en-US"),
        )
        if not c.subject
    ]
    chunks = [Chunk(f"c{i}", c.text, c.author, c.origin) for i, c in enumerate(cut)]
    cid = next(c.id for c in chunks if c.text == "I would like a full refund, please.")
    quote = "I would like a full refund, please."
    found = gate_world.check(chunks, [event("owner_request", quote, ids=(cid,))], owner=True)
    assert found.events == [] and [w for _, w in found.dropped] == ["wrong_author"]
    [ev] = gate_world.check(chunks, [event("refund_requested", quote, ids=(cid,))], owner=True).events
    assert (ev.origin, ev.actor) == ("forwarded", "other")
    inputs = tier_inputs(ev, grade="hard", stakes="money", sender_rule="none", closes=False,
                         instruction=False, joins=True)  # fmt: skip
    assert not inputs.by_owner
