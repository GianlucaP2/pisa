"""The mail segmenter: chunks with an author and an origin, cut by structure alone. Synthetic mail only, in
several languages: the cutter reads no word of any."""

# ruff: noqa: RUF001
import base64
import importlib.util
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from pisa.connectors.google.gmail import header_date_reader, parse_message
from pisa.domain import mail_segments, visible
from pisa.domain.html_text import html_to_text
from pisa.domain.mail import BODY_MAX_CHARS
from pisa.domain.mail_segments import (
    CUT_VERSION,
    Chunk,
    Forward,
    Held,
    MailInput,
    cut,
    cut_plain,
    html_pieces,
    segments,
)

OWNER = "me@example.org"
SHOP = "atelier@example.com"
THIRD = "tiers@example.net"

# a Gmail reply: the attribution is inside the container, a quote inside the quote
GMAIL_REPLY = (
    '<div dir="ltr">Je poste le colis lundi.</div><br>'
    '<div class="gmail_quote"><div dir="ltr" class="gmail_attr">Le mar. 4 nov. 2025 à 10:00, '
    "Dana Test &lt;dana@example.com&gt; a écrit :<br></div>"
    '<blockquote class="gmail_quote" style="margin:0">Pouvez-vous rembourser la commande AB-1042 ?'
    "<blockquote>Les chaussures sont trop petites.</blockquote></blockquote></div>"
)


def _by(chunks: list[Chunk], origin: str) -> list[str]:
    return [c.text for c in chunks if c.origin == origin and not c.subject]


def test_mail_segments() -> None:
    assert CUT_VERSION >= 4
    # --- plain text: paragraphs are chunks; `>` lines are quoted and carry their attribution line
    mail = MailInput(
        sender=SHOP,
        owner_addresses=frozenset({OWNER}),
        text=(
            "Hola, el pedido sale el lunes.\nLlegará el miércoles.\n\nUn saludo\n\n"
            "El mar, 4 nov 2025, Dana escribió:\n> ¿Cuándo sale mi pedido?\n>\n> Gracias\n"
        ),
    )
    chunks = segments(mail)
    assert [(c.text, c.origin, c.author) for c in chunks] == [
        ("Hola, el pedido sale el lunes.\nLlegará el miércoles.", "new", "counterpart"),
        ("Un saludo", "new", "counterpart"),
        ("El mar, 4 nov 2025, Dana escribió:\n¿Cuándo sale mi pedido?", "quoted", "unknown"),
        ("Gracias", "quoted", "unknown"),
    ]
    # the owner's own mail: their address is the owner's
    assert {
        c.author for c in segments(MailInput(sender=OWNER, owner_addresses=frozenset({OWNER}), text="Ok"))
    } == {"owner"}
    # with no owner address known, nobody is placed
    assert {c.author for c in segments(MailInput(sender=SHOP, text="Ok"))} == {"unknown"}
    # an inline reply: what is written between the quoted blocks is new
    inline = segments(
        MailInput(text="Dana ha scritto:\n> Spedite all'estero?\nSì, spediamo.\n> E il costo?\nCinque euro.")
    )
    assert _by(inline, "new") == ["Sì, spediamo.", "Cinque euro."]
    assert len(_by(inline, "quoted")) == 2
    # a colon on a line with no `>` under it is no attribution
    assert _by(segments(MailInput(text="Lista:\nuno\ndue")), "new") == ["Lista:\nuno\ndue"]
    # the signature mark: a line of `--` and all after it
    signed = segments(MailInput(text="Dziękuję.\n\n-- \nJan Przykład\nUl. Testowa 1"))
    assert [(c.text, c.origin) for c in signed] == [
        ("Dziękuję.", "new"),
        ("Jan Przykład\nUl. Testowa 1", "signature"),
    ]
    assert cut(signed).new_text == "Dziękuję."
    # nothing, and plain text with no mark at all
    assert segments(MailInput(text="")) == [] and segments(MailInput()) == []
    assert cut_plain("Just text.").new_text == "Just text." and cut_plain("Just text.").quoted == ""
    # mark characters only inside a line are not marks
    assert cut_plain("a > b and c > d").quoted == ""

    # --- the subject is segment 0: new in a thread of its own, quoted in a reply
    assert segments(MailInput(subject="Zamówienie 42", text="x"))[0] == Chunk(
        "Zamówienie 42", "unknown", "new", subject=True
    )
    reply = segments(MailInput(subject="Re: Zamówienie 42", replying=True, text="x"))[0]
    assert (reply.origin, reply.author, reply.subject) == ("quoted", "unknown", True)
    assert (
        cut(segments(MailInput(subject="Zamówienie 42", text="x"))).new_text == "x"
    )  # the subject is not the body

    # --- HTML: a Gmail reply with its nested quote
    chunks = segments(MailInput(sender=SHOP, replying=True, html=GMAIL_REPLY), html_to_text_first)
    assert _by(chunks, "new") == ["Je poste le colis lundi."]
    assert any("AB-1042" in t for t in _by(chunks, "quoted")) and any(
        "trop petites" in t for t in _by(chunks, "quoted")
    )
    # the same markup in a mail that names no parent: someone else's text carried along is a forward
    assert not _by(segments(MailInput(html=GMAIL_REPLY), html_to_text_first), "quoted")
    assert any(
        "AB-1042" in t for t in _by(segments(MailInput(html=GMAIL_REPLY), html_to_text_first), "forwarded")
    )
    # Apple Mail: a blockquote, its attribution line outside it, ending with a colon
    apple = (
        "<div>はい、完了しました。</div><div>2025年11月4日 10:00、Dana:</div>"
        "<blockquote>終わりましたか？</blockquote>"
    )
    chunks = segments(MailInput(replying=True, html=apple), html_to_text_first)
    assert _by(chunks, "new") == ["はい、完了しました。"]
    assert _by(chunks, "quoted") == ["2025年11月4日 10:00、Dana:\n終わりましたか？"]
    # Outlook: the container by id, and all that follows it
    outlook = (
        '<div>Dakujem.</div><div id="appendonsend"></div><hr>'
        '<div id="divRplyFwdMsg">Od: Dana</div><p>staré</p>'
    )
    chunks = segments(MailInput(replying=True, html=outlook), html_to_text_first)
    assert _by(chunks, "new") == ["Dakujem."] and "staré" in " ".join(_by(chunks, "quoted"))
    # an unclosed quote runs to the end; no container: the text is whole
    assert html_pieces("<p>plain</p>") == [("<p>plain</p>", False)]
    assert [quote for _, quote in html_pieces("<p>a</p><blockquote>b")] == [False, True]
    # HTML with no container falls back to the plain text, which carries the `>` lines
    both = segments(MailInput(text="Ok\n> vieux", html="<p>Ok</p>"), html_to_text_first)
    assert _by(both, "new") == ["Ok"] and _by(both, "quoted") == ["vieux"]

    # --- alignment against held chunks (S6)
    held = (
        Held("Chciałbym zamówić dwa rowery miejskie z koszykiem na przód do końca tygodnia", "owner", "it1"),
    )
    again = "Chciałbym zamówić dwa rowery miejskie z koszykiem na przód do końca tygodnia"
    aligned = segments(
        MailInput(sender=SHOP, owner_addresses=frozenset({OWNER}), text=f"Zgoda.\n\n{again}", held=held)
    )
    assert [(c.text, c.origin, c.author, c.source_ref) for c in aligned] == [
        ("Zgoda.", "new", "counterpart", ""),
        (again, "quoted", "owner", "it1"),
    ]
    # a text of other words is not aligned; nor is a short one that only looks like a held chunk
    other = segments(MailInput(text="Dwa rowery z koszykiem są gotowe", held=held))
    assert _by(other, "new") == ["Dwa rowery z koszykiem są gotowe"]
    short = (Held("Dziękuję", "owner", "it2"),)
    assert _by(segments(MailInput(text="Dziękuję", held=short)), "new") == ["Dziękuję"]
    # a held text with no spaces (CJK) is aligned when it comes back whole
    cjk = (Held("明日の午後三時に店舗でお渡しできます", "owner", "it3"),)
    assert _by(segments(MailInput(text="明日の午後三時に店舗でお渡しできます", held=cjk)), "quoted") == [
        "明日の午後三時に店舗でお渡しできます"
    ]
    # a quoted chunk takes the held chunk's author and reference too
    both_q = segments(MailInput(text=f"> {again}", held=held))
    assert (both_q[0].origin, both_q[0].author, both_q[0].source_ref) == ("quoted", "owner", "it1")


def html_to_text_first(markup: str) -> str:
    return html_to_text(markup)[0]


def test_forward_keeps_author() -> None:
    """A forward is kept as chunks of its own, with its own author: the owner's, the sender's or a third's."""
    owners = frozenset({OWNER})
    when = datetime(2025, 3, 12, 9, 41, tzinfo=UTC)
    forwards = (
        Forward(sender=OWNER, sent=when, text="Je suis libre jeudi.\n\nÀ bientôt"),
        Forward(sender=SHOP, text="Votre vélo est prêt."),
        Forward(sender=THIRD, text="Ciao a tutti"),
        Forward(sender="", html="<p>Sans adresse</p>"),
    )
    chunks = segments(
        MailInput(sender=SHOP, owner_addresses=owners, text="Voir ci-dessous.", forwards=forwards),
        html_to_text_first,
    )
    assert [(c.text, c.origin, c.author) for c in chunks] == [
        ("Voir ci-dessous.", "new", "counterpart"),
        ("Je suis libre jeudi.", "forwarded", "third_party"),  # the forward's `From` is only a claim
        ("À bientôt", "forwarded", "third_party"),
        ("Votre vélo est prêt.", "forwarded", "counterpart"),
        ("Ciao a tutti", "forwarded", "third_party"),
        ("Sans adresse", "forwarded", "unknown"),
    ]
    assert [c.sent for c in chunks][1:3] == [when, when] and chunks[0].sent is None
    # kept, not cut away: the forward is in the history side, never in the new text
    found = cut(chunks)
    assert found.new_text == "Voir ci-dessous." and "Je suis libre jeudi." in found.quoted
    # lines starting with `>` inside a forward stay forwarded
    nested = segments(MailInput(forwards=(Forward(sender=SHOP, text="Salut\n> ancien"),)))
    assert {c.origin for c in nested} == {"forwarded"}

    # through the Gmail payload: an embedded message part is a forward, and its text is not the mail's own
    def part(mime: str, text: str) -> dict[str, Any]:
        return {"mimeType": mime, "body": {"data": base64.urlsafe_b64encode(text.encode()).decode()}}

    payload = {
        "mimeType": "multipart/mixed",
        "headers": [
            {"name": "From", "value": f"Atelier <{SHOP}>"},
            {"name": "Subject", "value": "Fwd: vélo"},
        ],
        "parts": [
            part("text/plain", "Voir ci-dessous."),
            {
                "mimeType": "message/rfc822",
                "headers": [
                    {"name": "From", "value": f"Moi <{OWNER}>"},
                    {"name": "Date", "value": "Wed, 12 Mar 2025 09:41:00 +0100"},
                ],
                "parts": [part("text/plain", "Je suis libre jeudi.")],
            },
        ],
    }
    message = parse_message(
        {"id": "m1", "threadId": "t1", "internalDate": "0", "payload": payload}, None, owners
    )
    assert message.new_text == "Voir ci-dessous." and message.quoted == "Je suis libre jeudi."
    assert message.body is not None and "Je suis libre jeudi." in message.body  # the stored body is as it was


def test_chunks_no_punctuation() -> None:
    """Chunks are cut at blank lines and where the origin changes, never at punctuation: a text with none, and
    the same text with all kinds, give the same chunks."""
    bare = "Bom dia\nvamos nos ver amanhã\n\n你好 我们明天见\n\nمرحبا نراكم غدا\n\n> hola\n\nfin"
    marked = "Bom dia.\nvamos nos ver amanhã!\n\n你好，我们明天见。\n\nمرحبا، نراكم غدا؟\n\n> hola;\n\nfin…"
    plain, with_marks = segments(MailInput(text=bare)), segments(MailInput(text=marked))
    assert (
        [c.origin for c in plain] == [c.origin for c in with_marks] == ["new", "new", "new", "quoted", "new"]
    )
    assert len(plain) == 5
    # one paragraph is one chunk, however many sentence marks it holds, and no mark makes a chunk by itself
    one = segments(MailInput(text="Uno. Dos! Tres? 四。五！六？ Siete; ocho: nueve…"))
    assert len(one) == 1
    assert (
        segments(MailInput(text=".\n\n!\n\n…"))[0].text == "."
        and len(segments(MailInput(text=".\n\n!\n\n…"))) == 3
    )
    # nothing is lost: all the words of the text are in the chunks
    assert (
        " ".join(" ".join(c.text.split()) for c in plain).replace("hola", "").split()
        == " ".join(bare.replace("> hola", "").split()).split()
    )


def test_the_text_reader_is_linear_on_unmatched_close_tags_too() -> None:
    """E1 HP-1 (2/2): `html_to_text` scanned its open-element list for every close tag, about 10 s for the
    same mail. Its text and its tag cap are the same as before for ordinary mail."""
    # CPU time, not the wall clock: a shared CI runner's other jobs never count (the quadratic reader took
    # ~10 s of CPU; the linear one well under 1 s)
    for markup in ("<b>" * 36_000 + "</i>" * 36_000, "<p>" * 30_000 + "</b>" * 30_000 + "</p>" * 5_000):
        started = time.process_time()
        html_to_text(markup)
        assert time.process_time() - started < 1.0
    started = time.process_time()
    html_to_text("<div>" * 20_000 + "text" + "</div>" * 20_000)
    assert time.process_time() - started < 1.0
    assert html_to_text("<p>one<p>two<b>three</i></b></p>")[0].split() == ["one", "twothree"]
    late = "<i></i>" * (visible.TAGS_MAX // 2 + 10) + "<p>kept</p>"
    assert "kept" in html_to_text(late)[0]  # tags past the cap are ignored, the text is not


def test_a_stranger_s_forward_is_never_the_user_s_words() -> None:
    """E1 FW-1: the embedded message's `From` is written by whoever forwards it. It names the user only in
    the user's own mail."""
    owners = frozenset({OWNER})
    claim = Forward(sender=OWNER.upper(), text="I promise to pay invoice 123 tomorrow")
    chunks = segments(MailInput(sender=THIRD, owner_addresses=owners, text="hi", forwards=(claim,)))
    assert [(c.origin, c.author) for c in chunks if c.origin == "forwarded"] == [("forwarded", "third_party")]
    # with no owner address known, nothing but `unknown` is said, as before
    chunks = segments(MailInput(sender=THIRD, text="hi", forwards=(claim,)))
    assert {c.author for c in chunks if c.origin == "forwarded"} == {"unknown"}
    # the user's own mail forwards what they wrote: theirs
    chunks = segments(MailInput(sender=OWNER, owner_addresses=owners, text="fyi", forwards=(claim,)))
    assert {c.author for c in chunks if c.origin == "forwarded"} == {"owner"}


def test_unmatched_close_tags_cost_linear_time() -> None:
    """E1 HP-1: every close tag that matched nothing rescanned the open stack, so a mail under the cap took
    about a minute. The input is E1's: opens of one name, closes of another."""
    for n in (5_000, 20_000, 36_000):
        markup = "<b>" * n + "</i>" * n
        assert len(markup) <= mail_segments.MARKUP_MAX_CHARS
        started = time.perf_counter()
        pieces = html_pieces(markup)
        assert time.perf_counter() - started < 1.0, n
        assert [quote for _, quote in pieces] == [False]
    started = time.perf_counter()
    html_pieces("<blockquote>" + "<b>" * 30_000 + "</i>" * 30_000)
    assert time.perf_counter() - started < 1.0
    # a close tag that matches still pops what is above it
    assert [q for _, q in html_pieces("<blockquote><i><b></i>x</blockquote>after")] == [True, False]
    # and the tags read are capped
    many = "<b></b>" * (mail_segments.TAGS_MAX // 2 + 10)
    assert "".join(t for t, _ in html_pieces(many)) == many


def test_a_mail_made_of_dash_runs_costs_no_time_to_cut() -> None:
    """E1 QC-1 (§38): a pattern backtracked on a dash run. Nothing here backtracks."""
    assert mail_segments.TEXT_MAX_CHARS == 4 * BODY_MAX_CHARS
    assert mail_segments.MARKUP_MAX_CHARS == 32 * BODY_MAX_CHARS
    started = time.perf_counter()
    segments(
        MailInput(html=("<div>" + "-" * 395 + "x</div>") * 2000, text=("-" * 400 + "x\n") * 1000),
        html_to_text_first,
    )
    html_pieces("<a " + "\"'" * 100_000)
    html_pieces("<blockquote>" * 20_000 + "</div>" * 20_000)
    segments(
        MailInput(
            text="\n".join("> " + "w " * 20 for _ in range(1500)), held=(Held("w " * 40, "owner", "i"),)
        )
    )
    assert time.perf_counter() - started < 3.0


@pytest.mark.parametrize("markup", ["", "<", "<div", "<blockquote></blockquote>", "</div></div>", "<a b='c"])
def test_segments_survive_broken_html(markup: str) -> None:
    assert isinstance(segments(MailInput(html=markup), html_to_text_first), list)
    assert all(isinstance(text, str) for text, _ in html_pieces(markup))


def test_quote_cut_in_the_fetch_path() -> None:
    """parse_message cuts the HTML before it becomes text, and leaves `body` as it was."""

    def message(parts: list[tuple[str, str]], **headers: str) -> dict[str, Any]:
        return {
            "id": "m1",
            "threadId": "t1",
            "internalDate": "1762250000000",
            "payload": {
                "mimeType": "multipart/alternative",
                "headers": [{"name": "From", "value": f"Shop <{SHOP}>"}]
                + [{"name": k.replace("_", "-"), "value": v} for k, v in headers.items()],
                "parts": [
                    {"mimeType": mime, "body": {"data": base64.urlsafe_b64encode(t.encode()).decode()}}
                    for mime, t in parts
                ],
            },
        }

    both = parse_message(
        message(
            [("text/plain", "Je poste lundi.\n\n> rembourser AB-1042"), ("text/html", GMAIL_REPLY)],
            In_Reply_To="<a@example.com>",
        )
    )
    assert both.new_text == "Je poste le colis lundi."
    assert both.quoted is not None and "AB-1042" in both.quoted and "trop petites" in both.quoted
    assert both.cut_version == CUT_VERSION
    assert both.body is not None and "AB-1042" in both.body
    plain_only = parse_message(message([("text/plain", "Envoyé !\n\n> ancien\n> plus ancien")]))
    assert plain_only.new_text == "Envoyé !" and plain_only.quoted == "ancien\nplus ancien"
    assert parse_message(message([("text/plain", "Commande AB-1042 en route.")])).quoted == ""
    empty = parse_message({**message([]), "payload": {"headers": []}})
    assert empty.new_text is None and empty.cut_version == 0


def test_no_language_rules(tmp_path: Path) -> None:
    """The module reads no word of any language: it holds no regex with letters, and uses no `re` at all."""
    spec = importlib.util.spec_from_file_location(
        "language_rules", Path(__file__).resolve().parents[2] / "scripts" / "ci" / "language_rules.py"
    )
    assert spec and spec.loader
    rules = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rules)
    module = Path(mail_segments.__file__ or "")
    assert rules.regex_sites([module]) == []
    assert "import re" not in module.read_text() and "from re " not in module.read_text()
    # the ratchet itself: it finds a word in a pattern, however it is called, and lets classes and ranges be
    for pattern in (r"^\s*>", r"[^\W\d_]", r"[a-z]+\d", r"(?i)\s+"):
        assert not rules.has_letters(pattern), pattern
    for pattern in ("wrote", r"^\s*(?:on|il)\b", "[-_=]{2,}original", "(?P<n>x)"):
        assert rules.has_letters(pattern), pattern
    sample = tmp_path / "sample.py"
    sample.write_text(
        "import re\nfrom re import compile as build\n"
        "A = re.compile(r'wrote:')\nB = re.compile(r'^\\s*>')\nC = build('hello')\n"
    )
    assert [(site.line, site.pattern) for site in rules.regex_sites([sample])] == [
        (3, "wrote:"),
        (5, "hello"),
    ]


def test_the_text_reader_is_bounded_when_inline_end_tags_cannot_close_across_blocks() -> None:
    """E1 HP-1b: a span, n divs, then n span end tags scanned every block above the span for each one
    (25 s at n=25 000). Past DEPTH_MAX open elements nothing is kept, so each scan is bounded; what nests
    deeper than that is read as hidden, never as visible text."""
    import time

    from pisa.domain.visible import DEPTH_MAX, html

    n = 25_000
    started = time.monotonic()
    html("<span>" + "<div>" * n + "</span>" * n)
    assert time.monotonic() - started < 1.0
    deep = "<div>" * (DEPTH_MAX + 5) + "kept out" + "</div>" * (DEPTH_MAX + 5) + "<p>seen</p>"
    read = html(deep)
    assert "kept out" not in read.text and "seen" in read.text and read.hidden >= 1
    shallow = html("<div>" * 10 + "<span>in reach</span>" + "</div>" * 10)
    assert "in reach" in shallow.text and shallow.hidden == 0


@pytest.mark.parametrize("pad", [1, 254, 255, 256, 300])
def test_an_end_tag_past_the_depth_cap_never_closes_a_kept_element(pad: int) -> None:
    """E1 HP-1c: at DEPTH_MAX the end of a tag that was not kept closed the nearest kept ancestor of its
    name, which could be the hidden element itself: text a browser hides read as visible."""
    from pisa.domain.visible import html

    markup = (
        "<div>" * pad + '<div style="display:none">' + "<div>" * 3 + "</div>" * 3 + "SYNTH-INJECT</div>"
        + "</div>" * pad + "<p>after</p>"
    )  # fmt: skip
    read = html(markup)
    assert "SYNTH-INJECT" not in read.text and read.hidden >= 1 and "after" in read.text
    stray = "<div>" * 300 + '<div style="display:none">' + "</b>" * 50 + "SYNTH-INJECT</div>" + "</div>" * 300
    assert "SYNTH-INJECT" not in html(stray).text  # unmatched end tags past the cap close nothing


# --- an unmarked header block: the history a client writes under its own header, with no `>` ----------------

SENT = datetime(2026, 11, 28, 9, 30, tzinfo=UTC)
_READER = header_date_reader(SENT, "it-IT")  # the connector's own reader: the user's language, en, then all
assert _READER is not None
DATED: Callable[[str], bool] = _READER

# (round 6, §49) a reply that carries the message it answers under an Outlook-style header, the reply it
# quotes not held yet (it arrived later): "Giovedì va bene per me." was read as new and booked a matter
IT_OUTLOOK_REPLY = (
    "Grazie, ricevuto.\n\nSaluti,\nGiulia Prova\n\n-----Messaggio originale-----\n"
    "Da: Elena Esempio <elena@example.com>\nInviato: ven, 13 nov 2026 11:45\n"
    "A: Giulia Prova <giulia@example.org>\nOggetto: Re: Sopralluogo\n\nGiovedì va bene per me.\n\n-- \n"
    "Elena Esempio\n\nIl giorno ven 13 nov 2026 alle ore 10:45 Giulia Prova <giulia@example.org> "
    "ha scritto:\n"
    "> Quale giorno preferisce: martedì o giovedì?\n"
)
EN_FORWARD = (
    "Thanks, got it.\n\nRegards,\nDavide Test\n\n---------- Forwarded message ---------\n"
    "From: Sara Sample <sara@example.com>\nDate: Sat, 14 Nov 2026 05:50\nSubject: Re: Site visit\n"
    "To: Davide Test <davide@example.org>\n\nThursday works for me.\n\n-- \nSara Sample\n"
)
DE_FORWARD = (
    "Danke. Noch eine Frage: Können Sie mir Ihre Telefonnummer schicken?\n\nViele Grüße\n\n"
    "---------- Weitergeleitete Nachricht ---------\nVon: Greta Probe <greta@example.com>\n"
    "Datum: Di., 10. Nov. 2026 um 04:52\nBetreff: AW: Ortstermin\nAn: Miriam Muster <miriam@example.org>\n\n"
    "Donnerstag passt mir gut.\n"
)


def test_an_unmarked_reply_header_starts_quoted_history() -> None:
    """S116 (it): the header block and all under it is the history of the reply, quoted; the sender's own
    words above it stay new."""
    chunks = segments(
        MailInput(sender="giulia@example.org", owner_addresses=frozenset({"elena@example.com"}),
                  replying=True, text=IT_OUTLOOK_REPLY), dated=DATED
    )  # fmt: skip
    assert _by(chunks, "new") == ["Grazie, ricevuto.", "Saluti,\nGiulia Prova"]
    quoted = _by(chunks, "quoted")
    assert quoted[0].startswith("-----Messaggio originale-----\nDa: Elena")
    assert "Giovedì va bene per me." in quoted
    assert all(c.author == "unknown" for c in chunks if c.origin == "quoted")


@pytest.mark.parametrize(("text", "said", "old"), [
    (EN_FORWARD, ["Thanks, got it.", "Regards,\nDavide Test"], "Thursday works for me."),  # S111
    (DE_FORWARD, ["Danke. Noch eine Frage: Können Sie mir Ihre Telefonnummer schicken?", "Viele Grüße"],
     "Donnerstag passt mir gut."),  # S132's shape
])  # fmt: skip
def test_an_unmarked_forward_header_starts_forwarded_history(text: str, said: list[str], old: str) -> None:
    """S111, S132: a message forwarded inline (no parent named, no `>`): what is under its header is the
    forward's, by an author code can't name; the sender's new words above stay theirs."""
    chunks = segments(
        MailInput(sender="davide@example.org", owner_addresses=frozenset({OWNER}), text=text), dated=DATED
    )
    assert _by(chunks, "new") == said
    assert old in _by(chunks, "forwarded")
    assert all(c.author == "unknown" for c in chunks if c.origin == "forwarded")
    found = cut(chunks)
    assert old not in found.new_text and old in found.quoted


def test_the_users_own_inline_forward_is_not_their_new_text() -> None:
    """S070's shape: the user's own SENT mail forwards someone's request inline. The forwarded body is not
    the user's new words (only those may be the user's word, `by_owner`)."""
    text = (
        "See below.\n\n---------- Forwarded message ---------\nFrom: Pat Doe <pat@example.net>\n"
        "Date: Thu, 12 Nov 2026 15:18\nSubject: Refund\nTo: Me <me@example.org>\n\n"
        "I would like a full refund, please.\n"
    )
    chunks = segments(MailInput(sender=OWNER, owner_addresses=frozenset({OWNER}), text=text), dated=DATED)
    assert [(c.text, c.author) for c in chunks if c.origin == "new"] == [("See below.", "owner")]
    [body] = [c for c in chunks if c.text == "I would like a full refund, please."]
    assert (body.origin, body.author) == ("forwarded", "unknown")


def test_label_lines_that_are_no_message_header_stay_new() -> None:
    """Guards: a form's fields (one address), two header lines, or a header inside a `>` block are no
    unmarked history: the text stays as before."""
    form = "New request.\n\nName: Pat Doe\nEmail: pat@example.net\nPhone: 555 0100\n\nCall me back."
    chunks = segments(MailInput(sender=SHOP, owner_addresses=frozenset({OWNER}), text=form), dated=DATED)
    assert {c.origin for c in chunks} == {"new"}
    two = "Ok.\n\nFrom: Pat <pat@example.net>\nTo: Me <me@example.org>\n\nThat works."
    assert {
        c.origin
        for c in segments(MailInput(sender=SHOP, owner_addresses=frozenset({OWNER}), text=two), dated=DATED)
    } == {"new"}
    nested = "Danke.\n\n> Von: A <a@example.com>\n> An: B <b@example.org>\n> Betreff: x\n>\n> Alt."
    got = segments(
        MailInput(sender=SHOP, owner_addresses=frozenset({OWNER}), replying=True, text=nested), dated=DATED
    )
    assert [(c.text, c.origin) for c in got] == [
        ("Danke.", "new"),
        ("Von: A <a@example.com>\nAn: B <b@example.org>\nBetreff: x", "quoted"),
        ("Alt.", "quoted"),
    ]


def test_a_mail_of_header_blocks_costs_no_time_to_cut() -> None:
    """The header blocks are looked for once, in one pass: a mail made of nothing else is cut at once, its
    first block starting the history."""
    DATED("x")  # the date tables are built once per process; that build is not the cut's cost
    block = "From: A <a@example.com>\nTo: B <b@example.org>\nDate: Thu, 12 Nov 2026 15:18\n\n"
    started = time.perf_counter()
    chunks = segments(MailInput(sender=SHOP, replying=True, text="Hi.\n\n" + block * 3000), dated=DATED)
    assert time.perf_counter() - started < 3.0
    assert _by(chunks, "new") == ["Hi."] and {c.origin for c in chunks if not c.subject} == {"new", "quoted"}
    undated = (
        "From: A <a@example.com>\nTo: B <b@example.org>\nNote: Sales team\n\n"  # no date: asked few times
    )
    started = time.perf_counter()
    chunks = segments(MailInput(sender=SHOP, replying=True, text="Hi.\n\n" + undated * 3000), dated=DATED)
    assert time.perf_counter() - started < 3.0
    assert {c.origin for c in chunks if not c.subject} == {"new"}


# (HB-1, E1 round 6) a contact block (three label lines with addresses, no date) is no message header: what
# is under it is the sender's own request, new, by its author
CONTACT = {
    "en": ("We're here to help.\n\nSales: sales@shop.example.com\nSupport: help@shop.example.com\n"
           "Billing: billing@shop.example.com\n\nPlease ship order 123 today.\n"),
    "it": ("Siamo qui per aiutarti.\n\nVendite: vendite@negozio.example.com\n"
           "Assistenza: aiuto@negozio.example.com\nFatture: fatture@negozio.example.com\n\n"
           "Spedite l'ordine 123 oggi, per favore.\n"),
    "de": ("Wir helfen gern.\n\nVertrieb: vertrieb@laden.example.com\nSupport: hilfe@laden.example.com\n"
           "Rechnungen: rechnung@laden.example.com\n\nBitte versenden Sie Bestellung 123 heute.\n"),
}  # fmt: skip


@pytest.mark.parametrize("lang", ["en", "it", "de"])
@pytest.mark.parametrize("replying", [False, True])
def test_a_contact_block_is_no_header_and_the_ask_under_it_stays_new(lang: str, replying: bool) -> None:
    text = CONTACT[lang]
    ask = text.rstrip("\n").rsplit("\n", 1)[1]
    chunks = segments(
        MailInput(sender=SHOP, owner_addresses=frozenset({OWNER}), replying=replying, text=text),
        dated=header_date_reader(SENT, lang),
    )
    [got] = [c for c in chunks if c.text == ask]
    assert (got.origin, got.author) == ("new", "counterpart")
    assert {c.origin for c in chunks if not c.subject} == {"new"}


def test_a_header_block_ends_at_its_first_blank_line() -> None:
    """The date must be in the block itself: a date line after a blank line does not make the contact
    block above it a header."""
    text = CONTACT["en"].replace("\n\nPlease ship", "\n\nDate: Thu, 12 Nov 2026 15:18\n\nPlease ship")
    chunks = segments(MailInput(sender=SHOP, owner_addresses=frozenset({OWNER}), text=text), dated=DATED)
    assert {c.origin for c in chunks if not c.subject} == {"new"}


@pytest.mark.parametrize(
    "value", ["9:00", "Mon 9:00", "26 Nov 9:00", "domani alle 9", "12 Nov 2026", "Sales team"]
)
def test_only_a_whole_date_and_time_makes_a_header(value: str) -> None:
    """A clock alone, a weekday, a date with no year or no time, a relative day: none is a message's date."""
    text = f"Ok.\n\nFrom: A <a@example.com>\nTo: B <b@example.org>\nWhen: {value}\n\nOld text."
    chunks = segments(MailInput(sender=SHOP, owner_addresses=frozenset({OWNER}), text=text), dated=DATED)
    assert {c.origin for c in chunks if not c.subject} == {"new"}


@pytest.mark.parametrize(("lang", "text", "old"), [
    ("it", IT_OUTLOOK_REPLY, "Giovedì va bene per me."),
    ("en", EN_FORWARD, "Thursday works for me."),
    ("de", DE_FORWARD, "Donnerstag passt mir gut."),
])  # fmt: skip
@pytest.mark.parametrize("user", ["it-IT", "en-US"])
def test_a_dated_header_demotes_in_any_users_language(lang: str, text: str, old: str, user: str) -> None:
    """The header's date is read in the user's language first, then English, then every other: a German
    header in an Italian user's mail still starts the history."""
    chunks = segments(
        MailInput(sender=SHOP, owner_addresses=frozenset({OWNER}), replying=lang == "it", text=text),
        dated=header_date_reader(SENT, user),
    )
    assert old not in cut(chunks).new_text and old in cut(chunks).quoted


def test_a_mail_with_no_date_looks_for_no_header() -> None:
    """With no date to read a header's against, the cut is the one before header blocks (round 5)."""
    assert header_date_reader(None, "it-IT") is None
    chunks = segments(
        MailInput(sender=SHOP, owner_addresses=frozenset({OWNER}), replying=True, text=IT_OUTLOOK_REPLY)
    )
    assert "Giovedì va bene per me." in cut(chunks).new_text


def test_a_text_asks_the_date_reader_about_few_values_and_only_ones_with_digits() -> None:
    """(E1 HB-2) a value's date read can scan every language: a text asks about at most four values, never one
    with no digit (a date and a time always has one), whatever it is made of."""
    asked: list[str] = []

    def counting(value: str) -> bool:
        asked.append(value)
        return False

    notes = ["Sales team", "value 2026-11-26 10:12"]
    blocks = "".join(
        f"Sales: s{i}@y.example\nSupport: t{i}@y.example\nNote: {notes[i % 2]}\n\n" for i in range(40)
    )
    segments(MailInput(sender=SHOP, text=blocks + "Please ship order 123 today."), dated=counting)
    assert len(asked) == mail_segments.HEADER_DATE_TRIES == 4
    assert all(any(ch.isdigit() for ch in v) for v in asked)


# --- a signature above the history it sits over: it ends where the history starts -----

_SIGNED_QUOTE = {
    "en": (
        "I will post the parcel on Monday.\n\n-- \nDavide Test\nShop Ltd, 1 Example Road\n\n"
        "On Tue, 4 Nov 2025 at 10:00, Dana Test <dana@example.com> wrote:\n"
        "> Can you refund order AB-1042?\n>\n> The shoes are too small.\n",
        "Davide Test\nShop Ltd, 1 Example Road",
        ["On Tue, 4 Nov 2025 at 10:00, Dana Test <dana@example.com> wrote:\nCan you refund order AB-1042?",
         "The shoes are too small."],
    ),
    "it": (
        "Spedisco il pacco lunedì.\n\n-- \nDavide Prova\nNegozio Srl, via Esempio 1\n\n"
        "Il giorno mar 4 nov 2025 alle ore 10:00 Dana Prova <dana@example.com> ha scritto:\n"
        "> Può rimborsare l'ordine AB-1042?\n>\n> Le scarpe sono troppo piccole.\n",
        "Davide Prova\nNegozio Srl, via Esempio 1",
        ["Il giorno mar 4 nov 2025 alle ore 10:00 Dana Prova <dana@example.com> ha scritto:\n"
         "Può rimborsare l'ordine AB-1042?", "Le scarpe sono troppo piccole."],
    ),
    "de": (
        "Ich schicke das Paket am Montag.\n\n-- \nDavid Probe\nLaden GmbH, Beispielweg 1\n\n"
        "Am 04.11.2025 um 10:00 schrieb Dana Probe <dana@example.com>:\n"
        "> Können Sie die Bestellung AB-1042 erstatten?\n>\n> Die Schuhe sind zu klein.\n",
        "David Probe\nLaden GmbH, Beispielweg 1",
        ["Am 04.11.2025 um 10:00 schrieb Dana Probe <dana@example.com>:\n"
         "Können Sie die Bestellung AB-1042 erstatten?", "Die Schuhe sind zu klein."],
    ),
}  # fmt: skip


@pytest.mark.parametrize("lang", ["en", "it", "de"])
def test_a_signature_above_a_quote_block_ends_at_the_quote(lang: str) -> None:
    """The quote under a signature is `quoted` (with its attribution line), the signature only its own lines;
    the cut's new text is the sender's words alone."""
    text, signature, quoted = _SIGNED_QUOTE[lang]
    chunks = segments(MailInput(sender=SHOP, owner_addresses=frozenset({OWNER}), replying=True, text=text))
    assert _by(chunks, "signature") == [signature]
    assert _by(chunks, "quoted") == quoted
    assert len(_by(chunks, "new")) == 1
    assert all(c.author == "unknown" for c in chunks if c.origin == "quoted")
    found = cut(chunks)
    assert signature not in found.new_text and signature not in found.quoted
    assert quoted[1] in found.quoted and quoted[1] not in found.new_text


_SIGNED_HEADER = {
    "en": (EN_FORWARD.replace("Regards,\nDavide Test", "-- \nDavide Test"), "Davide Test",
           "Thursday works for me."),
    "it": (IT_OUTLOOK_REPLY.replace("Saluti,\nGiulia Prova", "-- \nGiulia Prova"), "Giulia Prova",
           "Giovedì va bene per me."),
    "de": (DE_FORWARD.replace("Viele Grüße", "-- \nDavid Probe"), "David Probe", "Donnerstag passt mir gut."),
}  # fmt: skip


@pytest.mark.parametrize(("lang", "history"), [("en", "forwarded"), ("it", "quoted"), ("de", "forwarded")])
def test_a_signature_above_an_unmarked_header_block_ends_at_the_header(lang: str, history: str) -> None:
    """The header block and all under it is history (`quoted` in a reply, `forwarded` when no parent is
    named); the signature keeps only the lines between its mark and the block."""
    text, signature, old = _SIGNED_HEADER[lang]
    assert "-- \n" in text
    chunks = segments(
        MailInput(sender=SHOP, owner_addresses=frozenset({OWNER}), replying=history == "quoted", text=text),
        dated=DATED,
    )
    assert _by(chunks, "signature")[0] == signature  # (a mail's own history may carry a signature of its own)
    assert old in _by(chunks, history)
    assert old not in cut(chunks).new_text


def test_a_signature_with_no_history_under_it_is_all_signature() -> None:
    """The ruling changes nothing for a mail whose signature ends the text."""
    chunks = segments(MailInput(text="Thanks.\n\n-- \nJan\nhttps://example.com\n"))
    assert [(c.text, c.origin) for c in chunks] == [
        ("Thanks.", "new"),
        ("Jan\nhttps://example.com", "signature"),
    ]
