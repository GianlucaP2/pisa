"""Dates by code: expressions resolved with ICU's CLDR data, in several languages, across DST and zones.
The module holds no word of any language; German is here as a held-out language (never in a prompt)."""

import importlib.util
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from pisa.domain import when
from pisa.domain.when import Resolved, Unresolved, resolve, resolve_detailed

ROME = ZoneInfo("Europe/Rome")
NEW_YORK = ZoneInfo("America/New_York")
# a Wednesday
SENT = datetime(2026, 3, 11, 10, 0, tzinfo=ROME)


def at(expr: str, lang: str, *, sent: datetime = SENT, tz: str = "Europe/Rome", **kw) -> Resolved | None:
    return resolve(expr, lang=lang, sent_at=sent, tz=tz, **kw)


def local(out: Resolved | None) -> str:
    assert out is not None
    return out.start.replace(tzinfo=None).isoformat(timespec="minutes")


def elapsed(out: Resolved) -> float:
    return (out.end.astimezone(UTC) - out.start.astimezone(UTC)).total_seconds()


def reason(expr: str, lang: str = "en", *, sent: datetime = SENT, tz: str = "Europe/Rome") -> str:
    out = resolve_detailed(expr, lang=lang, sent_at=sent, tz=tz)
    assert isinstance(out, Unresolved), out
    return out.reason


# (lang, expression, local start, precision)
ROWS = [
    # Italian
    ("it", "domani", "2026-03-12T00:00", "day"),
    ("it", "dopodomani alle 17", "2026-03-13T17:00", "instant"),
    ("it", "ieri", "2026-03-10T00:00", "day"),
    ("it", "venerdì", "2026-03-13T00:00", "day"),
    ("it", "venerdì prossimo", "2026-03-13T00:00", "day"),
    ("it", "tra 3 giorni", "2026-03-14T00:00", "day"),
    ("it", "tra tre settimane", "2026-04-01T00:00", "day"),
    ("it", "23/4", "2026-04-23T00:00", "day"),
    ("it", "giovedì 19 marzo", "2026-03-19T00:00", "day"),
    ("it", "domani 17:30", "2026-03-12T17:30", "instant"),
    ("it", "3 ore fa", "2026-03-11T07:00", "instant"),
    # English
    ("en", "tomorrow", "2026-03-12T00:00", "day"),
    ("en", "next Friday", "2026-03-13T00:00", "day"),
    ("en", "Thu 19 March", "2026-03-19T00:00", "day"),
    ("en", "March 19th", "2026-03-19T00:00", "day"),
    ("en", "in two weeks", "2026-03-25T00:00", "day"),
    ("en", "in 2 weeks", "2026-03-25T00:00", "day"),
    ("en", "5 pm", "2026-03-11T17:00", "instant"),
    ("en", "tomorrow at 5pm", "2026-03-12T17:00", "instant"),
    ("en", "tomorrow at 5:30 PM", "2026-03-12T17:30", "instant"),
    ("en", "23/4/2026", "2026-04-23T00:00", "day"),
    ("en", "20th", "2026-03-20T00:00", "day"),
    ("en", "next week", "2026-03-15T00:00", "week"),
    ("en", "next month", "2026-04-01T00:00", "month"),
    ("en", "last year", "2025-01-01T00:00", "year"),
    ("en", "2026-04-03", "2026-04-03T00:00", "day"),
    ("en", "2026-04-03T15:30", "2026-04-03T15:30", "instant"),
    ("en", "in 90 minutes", "2026-03-11T11:30", "instant"),
    # French
    ("fr", "demain", "2026-03-12T00:00", "day"),
    ("fr", "après-demain à 9 h 15", "2026-03-13T09:15", "instant"),
    ("fr", "vendredi prochain", "2026-03-13T00:00", "day"),
    ("fr", "23/04/2026", "2026-04-23T00:00", "day"),
    ("fr", "la semaine prochaine", "2026-03-16T00:00", "week"),
    ("fr", "dans 3 jours", "2026-03-14T00:00", "day"),
    ("fr", "1er avril", "2026-04-01T00:00", "day"),
    ("fr", "il y a 2 jours", "2026-03-09T00:00", "day"),
    # Spanish
    ("es", "mañana", "2026-03-12T00:00", "day"),
    ("es", "pasado mañana", "2026-03-13T00:00", "day"),
    ("es", "19 de marzo", "2026-03-19T00:00", "day"),
    ("es", "19 de marzo de 2027", "2027-03-19T00:00", "day"),
    ("es", "el próximo viernes", "2026-03-13T00:00", "day"),
    ("es", "dentro de tres días", "2026-03-14T00:00", "day"),
    ("es", "mañana 17:30", "2026-03-12T17:30", "instant"),
    ("es", "hace 2 semanas", "2026-02-25T00:00", "day"),
]

# held out: never in a prompt, never used to shape the code
HELD_OUT = [
    ("de", "morgen", "2026-03-12T00:00", "day"),
    ("de", "übermorgen", "2026-03-13T00:00", "day"),
    ("de", "19. März 2026", "2026-03-19T00:00", "day"),
    ("de", "nächsten Freitag", "2026-03-13T00:00", "day"),
    ("de", "in drei Wochen", "2026-04-01T00:00", "day"),
    ("de", "19.3.2026", "2026-03-19T00:00", "day"),
    ("de", "morgen um 17 Uhr", "2026-03-12T17:00", "instant"),
    ("de", "vor 2 Tagen", "2026-03-09T00:00", "day"),
]


@pytest.mark.parametrize(("lang", "expr", "start", "precision"), ROWS)
def test_when_resolution(lang: str, expr: str, start: str, precision: str) -> None:
    out = at(expr, lang)
    assert local(out) == start
    assert out is not None and out.precision == precision


@pytest.mark.parametrize(("lang", "expr", "start", "precision"), HELD_OUT)
def test_when_resolution_held_out_language(lang: str, expr: str, start: str, precision: str) -> None:
    out = at(expr, lang)
    assert local(out) == start
    assert out is not None and out.precision == precision


def test_when_resolution_spelling_and_case_do_not_matter() -> None:
    for expr in ("Domani", "DOMANI", "domani "):
        assert local(at(expr, "it")) == "2026-03-12T00:00"
    assert local(at("tomorrow", "en-GB")) == "2026-03-12T00:00"
    assert local(at("domani", "it-CH")) == "2026-03-12T00:00"


def test_when_resolution_periods_have_an_end() -> None:
    week = at("la semaine prochaine", "fr")
    assert week is not None
    # fr weeks begin on Monday: 16 March, then the first moment of the 23rd
    assert (week.start.date(), week.end.date()) == (date(2026, 3, 16), date(2026, 3, 23))
    month = at("next month", "en")
    assert month is not None and (month.start.date(), month.end.date()) == (
        date(2026, 4, 1),
        date(2026, 5, 1),
    )
    day = at("tomorrow", "en")
    assert day is not None and elapsed(day) == 86400


def test_when_resolution_dst_spring_forward() -> None:
    # clocks go forward on 29 March 2026 at 02:00 in Rome
    sent = datetime(2026, 3, 28, 12, 0, tzinfo=ROME)
    after = at("tomorrow at 5pm", "en", sent=sent)
    assert local(after) == "2026-03-29T17:00"
    assert after is not None and after.start.isoformat().endswith("+02:00")
    # the skipped hour does not exist: it is not guessed
    assert reason("tomorrow 02:30", "en", sent=sent) == "nonexistent_time"
    assert at("tomorrow 03:30", "en", sent=sent) is not None
    # the day itself is 23 hours long
    day = at("tomorrow", "en", sent=sent)
    assert day is not None and elapsed(day) == 23 * 3600
    # elapsed time is elapsed time: 24 hours after noon CET is 13:00 CEST
    assert local(at("in 24 hours", "en", sent=sent)) == "2026-03-29T13:00"


def test_when_resolution_dst_fall_back() -> None:
    # clocks go back on 25 October 2026 at 03:00 in Rome: 02:30 happens twice, the first one is meant
    sent = datetime(2026, 10, 24, 12, 0, tzinfo=ROME)
    out = at("tomorrow 02:30", "en", sent=sent)
    assert out is not None and out.start.isoformat().endswith("+02:00")
    day = at("tomorrow", "en", sent=sent)
    assert day is not None and elapsed(day) == 25 * 3600
    assert local(at("in 24 hours", "en", sent=sent)) == "2026-10-25T11:00"


def test_when_resolution_mail_sent_from_another_timezone() -> None:
    # 23:30 on 6 March in New York is 05:30 on the 7th in Rome
    sent = datetime(2026, 3, 6, 23, 30, tzinfo=NEW_YORK)
    # the day is counted in the user's zone: tomorrow is the 8th for a user in Rome ...
    assert local(at("tomorrow", "en", sent=sent, tz="Europe/Rome")) == "2026-03-08T00:00"
    assert local(at("today", "en", sent=sent, tz="Europe/Rome")) == "2026-03-07T00:00"
    # ... and the 7th for a user in the sender's own zone
    assert local(at("tomorrow", "en", sent=sent, tz="America/New_York")) == "2026-03-07T00:00"
    # a clock time is wall time in the user's zone, whatever offset the mail carries
    out = at("tomorrow 09:00", "en", sent=sent, tz="Europe/Rome")
    assert out is not None and out.start.isoformat() == "2026-03-08T09:00:00+01:00"
    assert out.start.astimezone(UTC).hour == 8
    # the same instant in two representations gives the same answer
    same = datetime(2026, 3, 7, 5, 30, tzinfo=ROME)
    assert at("tomorrow", "en", sent=same) == at("tomorrow", "en", sent=sent)


def test_when_resolution_next_friday_said_on_a_friday() -> None:
    friday = datetime(2026, 3, 13, 9, 0, tzinfo=ROME)
    assert local(at("next Friday", "en", sent=friday)) == "2026-03-20T00:00"
    assert local(at("venerdì prossimo", "it", sent=friday)) == "2026-03-20T00:00"
    assert local(at("this Friday", "en", sent=friday)) == "2026-03-13T00:00"
    assert local(at("last Friday", "en", sent=friday)) == "2026-03-06T00:00"
    # a bare weekday looks strictly ahead when asked, and back to today or before when done
    assert local(at("Friday", "en", sent=friday)) == "2026-03-20T00:00"
    assert local(at("Friday", "en", sent=friday, direction="back")) == "2026-03-13T00:00"
    assert local(at("Friday", "en", sent=SENT, direction="back")) == "2026-03-06T00:00"


def test_when_resolution_tomorrow_just_after_midnight() -> None:
    # Said at 00:30 on the 12th, "tomorrow" is the 13th: the rule is the user's local date of `sent_at`
    sent = datetime(2026, 3, 12, 0, 30, tzinfo=ROME)
    assert local(at("tomorrow", "en", sent=sent)) == "2026-03-13T00:00"
    assert local(at("today", "en", sent=sent)) == "2026-03-12T00:00"
    assert local(at("yesterday", "en", sent=sent)) == "2026-03-11T00:00"
    # and at 23:59 on the 11th it is the 12th
    late = datetime(2026, 3, 11, 23, 59, tzinfo=ROME)
    assert local(at("tomorrow", "en", sent=late)) == "2026-03-12T00:00"


def test_when_resolution_year_missing_and_direction() -> None:
    assert local(at("11 March", "en")) == "2026-03-11T00:00"
    assert local(at("10 March", "en")) == "2027-03-10T00:00"
    assert local(at("10 March", "en", direction="back")) == "2026-03-10T00:00"
    assert local(at("5 pm", "en", sent=datetime(2026, 3, 11, 18, 0, tzinfo=ROME))) == "2026-03-12T17:00"


def test_when_resolution_a_word_that_is_a_weekday_and_a_month_beside_another_month_is_the_weekday() -> None:
    # Italian "mar" is both martedi and marzo: beside a number it reads as the month, unless another word
    # of the expression can only be a month (or a numeric date gives one)
    sent = datetime(2026, 11, 5, 9, 0, tzinfo=ROME)
    assert local(at("mar 17 nov, 15:00", "it", sent=sent)) == "2026-11-17T15:00"
    assert local(at("mar 17.11.", "it", sent=sent)) == "2026-11-17T00:00"
    assert local(at("17 mar", "it", sent=sent)) == "2027-03-17T00:00"
    assert reason("mar 18 nov", "it", sent=sent) == "weekday_mismatch"  # 18 Nov 2026 is a Wednesday


def test_when_resolution_a_day_and_month_date_may_end_with_its_dot() -> None:
    sent = datetime(2026, 11, 16, 10, 0, tzinfo=ROME)
    assert local(at("Mi 25.11., 08:15", "de", sent=sent)) == "2026-11-25T08:15"
    assert local(at("25.11.", "de", sent=sent)) == "2026-11-25T00:00"
    assert local(at("25.11.2026", "de", sent=sent)) == "2026-11-25T00:00"


def test_when_resolution_numeric_dates_follow_the_locale() -> None:
    # with no region, the language's regional variants all count: a day over 12 settles it, else unresolved
    assert reason("4/3/2026", "en") == "ambiguous_numeric"
    assert local(at("4/3/2026", "en-GB")) == "2026-03-04T00:00"
    assert local(at("4/3/2026", "en-US")) == "2026-04-03T00:00"
    assert local(at("13/3/2026", "en")) == "2026-03-13T00:00"
    assert local(at("3/13/2026", "en")) == "2026-03-13T00:00"
    assert local(at("4/3/2026", "it")) == "2026-03-04T00:00"
    assert reason("31/2/2026", "it") == "invalid_date"


@pytest.mark.parametrize(
    ("expr", "why"),
    [
        ("", "empty"),
        ("   ", "empty"),
        ("soon", "extra_words"),
        ("by Friday", "extra_words"),
        ("end of the month", "extra_words"),
        ("within 14 days of delivery", "extra_words"),
        ("every Tuesday", "extra_words"),
        ("Monday to Wednesday", "extra_words"),
        ("15", "bare_number"),
        ("tomorrow tomorrow", "conflict"),
        ("Fri 19 March", "weekday_mismatch"),
        ("2031-01-01", "out_of_range"),
        ("in 99 years", "out_of_range"),
        ("30 February", "invalid_date"),
    ],
)
def test_when_resolution_unresolvable_gives_none(expr: str, why: str) -> None:
    assert at(expr, "en") is None
    assert reason(expr, "en") == why


def test_when_resolution_unresolvable_in_other_languages() -> None:
    assert at("a fine mese", "it") is None
    assert at("bientôt", "fr") is None
    assert at("pronto", "es") is None
    assert at("bald", "de") is None


def test_when_resolution_input_errors() -> None:
    assert at("tomorrow", "und") is None
    assert at("tomorrow", "") is None
    with pytest.raises(ValueError, match="aware"):
        resolve("tomorrow", lang="en", sent_at=datetime(2026, 3, 11, 10, 0), tz="Europe/Rome")


def test_when_resolution_a_word_of_another_language_is_not_read() -> None:
    assert at("domani", "en") is None
    assert at("tomorrow", "it") is None


def test_no_language_rules() -> None:
    """The module reads no word of any language: no regex with letters, and no `re` at all."""
    spec = importlib.util.spec_from_file_location(
        "language_rules", Path(__file__).resolve().parents[2] / "scripts" / "ci" / "language_rules.py"
    )
    assert spec and spec.loader
    rules = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rules)
    module = Path(when.__file__ or "")
    assert rules.regex_sites([module]) == []
    source = module.read_text()
    assert "import re" not in source and "from re " not in source


def test_when_resolution_never_raises_on_what_a_model_can_be_made_to_say() -> None:
    """E1 WH-1: both values come from model output. A run of 4300 digits raised `ValueError` (Python's int
    limit) and a language that ICU refuses (`en-u1` has the shape the extraction accepts) raised
    `ICUError`; the intake row then stayed pending first, and stopped every later round."""
    assert when.EXPR_MAX_CHARS == 120
    assert reason("9" * 5000) == "too_long"
    assert reason("9" * 4300) == "too_long"
    assert reason("9" * 121) == "too_long"
    assert reason("x" * 121) == "too_long"
    assert at("tomorrow", "en") is not None and at("tomorrow".ljust(120), "en") is not None
    for lang in ("en-u", "en-u1", "en-x1", "de_DE", "en-", "a" * 300):
        assert reason("tomorrow", lang) == "unknown_language", lang
        assert at("tomorrow", lang) is None
    # inside the cap, a long run of digits is only a bad date
    assert isinstance(resolve_detailed("9" * 120, lang="en", sent_at=SENT, tz="Europe/Rome"), Unresolved)


def test_threads_reading_dates_at_once_get_the_serial_answers() -> None:
    """(E1 TR-1) a language's table is shared by every thread: the mail cut runs in threads (a header's date,
    in any language), chat reads dates on the loop. 3200 reads at once, in 8 threads switching as often as
    they can, half chat's and half the cut's, get exactly the answers one thread gets."""
    import sys
    import threading

    sent = datetime(2026, 11, 26, 10, 0, tzinfo=UTC)
    chat = [
        "next Monday at 3 pm", "26 November 2026 10:12", "in two weeks", "tomorrow morning at 9",
        "Friday 4 December 2026 at 18:30", "the day after tomorrow", "3 Jan 2027 08:00", "in 5 days",
    ]  # fmt: skip
    headers = [
        "ven, 13 nov 2026 11:45", "Di, 10. Nov 2026 16:56", "Thu, 12 Nov 2026 15:18", "Sales team 2026",
        "mar, 10 nov 2026 04:52", "9:00", "Mi, 11. Nov 2026 08:16", "2026-11-26 10:12 2026-11-27 11:12",
    ]  # fmt: skip

    def read(k: int, i: int) -> str:
        if k % 2:
            return repr(when.stated_instant(headers[i % len(headers)], sent_at=sent, first=("it-IT", "en")))
        return repr(resolve_detailed(chat[i % len(chat)], lang="en", sent_at=sent, tz="UTC"))

    when.build_tables()
    serial = {(k % 2, i % 8): read(k, i) for k in range(2) for i in range(8)}
    wrong: list[tuple[int, int, str]] = []

    def work(k: int) -> None:
        for i in range(400):
            got = read(k, k + i)
            if got != serial[(k % 2, (k + i) % 8)]:
                wrong.append((k, i, got))

    before = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        threads = [threading.Thread(target=work, args=(k,)) for k in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        sys.setswitchinterval(before)
    assert wrong == []


def test_the_lazy_order_tries_the_known_languages_then_every_other_once() -> None:
    """v0.1.7's lazy order (A1's ruling 7): the languages after the known ones are every other ICU language,
    a language named with a region counting as its language; `stated_instant` reads the known ones first."""
    after = when.languages_after(("it-IT", "en", ""))
    assert "it" not in after and "en" not in after and "de" in after and "ro" in after
    assert list(after) == sorted(after) and len(after) == len(set(after))
    assert when.languages_after(()) == tuple(sorted((*after, "en", "it")))
    sent = datetime(2026, 11, 26, 10, 0, tzinfo=UTC)
    assert when.stated_instant("Mi, 11. Nov 2026 08:16", sent_at=sent, first=("it", "en", "de"))
    assert not when.stated_instant("Sales team 2026", sent_at=sent, first=("it", "en"))
