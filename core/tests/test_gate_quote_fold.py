"""The gate's verbatim test on the forms a faithful copy of an Italian, English or German request changes (a
quote that leaves words out with an ellipsis, sentence marks the model drops or adds), and what the gate
records of a refused quote: its length and a hash in production, the text only through the eval hook."""

import importlib.util
import sys
from pathlib import Path

import pytest

from pisa.domain import gate
from tests import gate_world
from tests.gate_world import Chunk, event

IT_ASK = (
    "Per emettere la fattura ci mancano ancora la denominazione sociale e il numero di partita IVA. "
    "Può scriverceli?"
)
IT_ACCENTLESS = "Puo inviarmi ragione sociale e partita IVA per la fattura?\n\nSaluti,\nGrace"
DE_ASK = (
    "Hallo, wären Sie so freundlich, uns die unterschriebene Vereinbarung zum Projekt Haus Lichtblick zu "
    "schicken? Spätestens bis Donnerstag, wenn möglich."
)
EN_ASK = "Could you send the photo of the damage? I need it by Friday, if possible."


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        (
            IT_ASK,
            "Per emettere la fattura ci mancano ancora la denominazione sociale e il numero di partita IVA",
        ),
        (IT_ASK, "ci mancano ancora la denominazione sociale e il numero di partita IVA Può scriverceli"),
        (IT_ACCENTLESS, "Può inviarmi ragione sociale e partita IVA per la fattura"),
        (IT_ACCENTLESS, "«Può inviarmi ragione sociale e partita IVA per la fattura?»"),
        (DE_ASK, "wären Sie so freundlich uns die unterschriebene Vereinbarung zum Projekt Haus Lichtblick"),
        (DE_ASK, "zu schicken Spätestens bis Donnerstag wenn möglich"),
        (EN_ASK, "send the photo of the damage I need it by Friday if possible"),
        ("Ho pagato l'ordine ORD-1 ieri.", "Ho pagato l\u2019ordine ORD-1 ieri"),
        ("Ho pagato l'ordine ORD-1 ieri.", "Ho pagato lordine ORD-1 ieri"),
        ("Ci vediamo... forse domani", "Ci vediamo \u2026 forse domani"),  # the text has the ellipsis too
    ],
)
def test_quote_fold_keeps_a_faithful_copy(text: str, quote: str) -> None:
    assert gate.quoted_in(quote, text) is not None


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        # a paraphrase: a word added, one changed, the order turned, an ellipsis over words that come before
        (IT_ACCENTLESS, "Può inviarmi la ragione sociale e la partita IVA per la fattura?"),
        (IT_ASK, "Per emettere la fattura ci mancano la denominazione sociale e il numero di partita IVA"),
        (DE_ASK, "Wären Sie bitte so freundlich, die Vereinbarung zu schicken?"),
        (DE_ASK, "Spätestens bis Freitag, wenn möglich"),
        (EN_ASK, "Could you send me the photo of the damage?"),
        (EN_ASK, "I need it by Friday ... Could you send the photo"),
        # an ellipsis stitches nothing: the text has none, so words far apart are not one quote
        (IT_ASK, "Per emettere la fattura ... Può scriverceli?"),
        (IT_ASK, "Per emettere la fattura ci mancano ancora [...] partita IVA. Può scriverceli?"),
        (
            DE_ASK,
            "wären Sie so freundlich, uns die unterschriebene Vereinbarung \u2026 Spätestens bis Donnerstag",
        ),
        (EN_ASK, "Could you send the photo of the damage? \u2026 I need it by Friday"),
        ("Ich werde nicht zahlen, sagte er. Wir werden morgen zahlen.", "Ich werde ... zahlen"),
        (EN_ASK, "Could ... Fri"),
        # signs and numbers keep their meaning
        ("Total 1.500 EUR, 50% off.", "Total 1,500 EUR"),
        ("Total 1.500 EUR, 50% off.", "Total 1.500 EUR, 50 off"),
        ("Balance -5 EUR today", "Balance 5 EUR today"),
    ],
)
def test_quote_fold_still_refuses_a_paraphrase(text: str, quote: str) -> None:
    assert gate.quoted_in(quote, text) is None


def test_gate_refuses_a_paraphrased_request_and_keeps_a_faithful_one() -> None:
    chunk = [Chunk("c0", LONG)]
    kept = gate_world.check(
        chunk,
        [event("request_to_owner", "Per emettere la fattura ci mancano ancora la denominazione sociale")],
    )
    assert [e.kind for e in kept.events] == ["request_to_owner"]
    lost = gate_world.check(chunk, [event("request_to_owner", "Vi serve la partita IVA per la fattura?")])
    assert lost.events == [] and [why for _, why in lost.dropped] == ["quote_not_verbatim"]


MARKER = "ZXQV-secret-words-of-the-user"
LONG = (
    IT_ASK + " Il resto della nota parla d'altro. Prosegue ancora. E finisce qui."
)  # more than two sentences


def test_a_refused_quote_is_recorded_as_a_length_and_a_hash_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "reject_hook", None)  # production: nothing sets the eval hook
    found = gate_world.check([Chunk("c0", LONG)], [event("request_to_owner", MARKER)])
    assert [why for _, why in found.dropped] == ["quote_not_verbatim"]
    [(what, why, size, digest)] = found.rejected
    assert (what, why, size) == ("request_to_owner", "quote_not_verbatim", len(MARKER))
    assert len(digest) == 8 and MARKER not in digest
    # everything the production log line is built from carries no text
    line = " ".join([*found.rejected_codes(), repr(found.counts), repr(found.dropped), repr(found.rejected)])
    assert MARKER not in line and "ZXQV" not in line


def test_the_eval_hook_gets_the_refused_quote_and_the_adapter_prints_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str, str]] = []
    monkeypatch.setattr(gate, "reject_hook", None)
    monkeypatch.setattr(gate, "reject_hook", lambda what, why, quote: seen.append((what, why, quote)))
    gate_world.check([Chunk("c0", LONG)], [event("request_to_owner", MARKER)])
    assert seen == [("request_to_owner", "quote_not_verbatim", MARKER)]

    path = Path(__file__).resolve().parents[2] / "scripts" / "eval" / "storylines_adapter.py"
    spec = importlib.util.spec_from_file_location("storylines_adapter_quotelog", path)
    assert spec is not None and spec.loader is not None
    adapter = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, adapter)
    monkeypatch.setattr(gate, "check", gate.check)  # the adapter wraps it at import: undone after the test
    monkeypatch.setattr(gate, "reject_hook", None)  # and sets the hook: undone too
    spec.loader.exec_module(adapter)
    assert gate.reject_hook is adapter._note_refused  # pyright: ignore[reportPrivateUsage]
    adapter._CURRENT.set(("S1", "<m@example.com>"))  # pyright: ignore[reportPrivateUsage]
    gate_world.check([Chunk("c0", LONG)], [event("request_to_owner", MARKER)])
    assert adapter._REFUSED[("S1", "<m@example.com>")] == [  # pyright: ignore[reportPrivateUsage]
        ("request_to_owner", "quote_not_verbatim", MARKER)
    ]
