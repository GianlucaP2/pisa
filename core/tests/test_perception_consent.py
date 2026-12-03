"""The second reading's AI consent (design 4.4, approved verbatim): the slot `perception.extract` with its
name, description and categories as data in `domain/disclosure.py`; the one line the consent sheet and
`pisa consent` show when the entry is present; and the existing fresh-consent mechanism, which needs nothing
more than the slot's entry: a model on the slot is a processor the user has not allowed, so every run ends
`ai_consent_required` until they allow again, and a server whose slot is empty changes nothing."""

import asyncio
from datetime import UTC, datetime
from typing import Any

import psycopg

from pisa.domain import disclosure as rules
from pisa.domain.ai import SLOTS_BY_ID
from pisa.domain.setup_models import TEXT_SLOTS
from pisa.services import disclosure
from tests.conftest import dsn, pair_v2

SLOT = "perception.extract"

NAME = {"en": "Second reading of mail", "it": "Seconda lettura della posta"}
DESCRIPTION = {
    "en": "Reads each new mail a second time to follow what is still open (orders, deliveries, "
    "refunds, appointments) and to prepare pisa's questions. It never acts and never sends anything.",
    "it": "Legge ogni nuova mail una seconda volta per seguire ciò che è ancora in sospeso (ordini, "
    "consegne, rimborsi, appuntamenti) e per preparare le domande di pisa. Non agisce mai e non invia "
    "mai nulla.",
}
LINE = {
    "en": "New: your mail is read twice. The second reading goes to {provider} ({model}): each new "
    "mail's text and the names, addresses and reference numbers pisa already holds about the same "
    "matter.",
    "it": "Novità: la tua posta viene letta due volte. La seconda lettura va a {provider} ({model}): il "
    "testo di ogni nuova mail e i nomi, gli indirizzi e i numeri di riferimento che pisa ha già sullo "
    "stesso argomento.",
}


# -- the strings, verbatim -----------------------------------------------------------------------------------


def test_the_slot_s_strings_are_the_approved_ones_and_the_slot_carries_them() -> None:
    assert rules.PERCEPTION_SLOT == SLOT
    assert {k: v for k, v in rules.SLOT_TEXT[SLOT].items() if k != "phrase"} == {
        "name": NAME,
        "description": DESCRIPTION,
    }
    spec = SLOTS_BY_ID[SLOT]
    assert (spec.name, spec.description) == (NAME["en"], DESCRIPTION["en"])


def test_the_consent_line_is_the_approved_one_in_both_languages() -> None:
    assert rules.SECOND_READING == LINE
    for lang in ("en", "it"):
        line = rules.SECOND_READING[lang].format(provider="Anthropic", model="a-model")
        assert "{" not in line and "pisa" in line and "Pisa" not in line


def test_the_processor_names_mail_and_people_and_the_perception_feature() -> None:
    entry = rules.processor(SLOT, "anthropic", "Anthropic", "cloud", "a-model")
    assert entry["dataCategories"] == ["mail", "people"] and entry["features"] == ["perception"]


def test_the_slot_is_not_in_the_setup_list() -> None:
    assert SLOT not in TEXT_SLOTS  # no default model: the user picks one, signed


def test_the_line_is_shown_only_when_the_entry_is_present() -> None:
    other = rules.processor("chat.conversation", "anthropic", "Anthropic", "cloud", "x")
    entry = rules.processor(SLOT, "openai", "OpenAI", "cloud", "m-1")
    assert rules.second_reading([other], "en") is None
    assert rules.second_reading([], "it") is None
    assert rules.second_reading([other, entry], "en") == LINE["en"].format(provider="OpenAI", model="m-1")
    assert rules.second_reading([entry], "it") == LINE["it"].format(provider="OpenAI", model="m-1")


def test_pisa_consent_prints_the_line_under_the_processors() -> None:
    from pisa.cli_consent import shown

    entry = rules.processor(SLOT, "anthropic", "Anthropic", "cloud", "a-model")
    lines = shown(rules.disclosure([entry]), "en")
    assert lines[-1] == LINE["en"].format(provider="Anthropic", model="a-model")
    assert (
        len(
            shown(
                rules.disclosure(
                    [rules.processor("chat.conversation", "anthropic", "Anthropic", "cloud", "x")]
                ),
                "en",
            )
        )
        == 1
    )


# -- the existing mechanism ----------------------------------------------------------------------------------


def on_db(db: psycopg.Connection, work: Any) -> Any:
    async def go() -> Any:
        async with await psycopg.AsyncConnection.connect(dsn(db), autocommit=True) as conn:
            return await work(conn)

    return asyncio.run(go())


def test_a_model_on_the_slot_is_a_processor_the_user_has_not_allowed_until_they_allow_it(
    db: psycopg.Connection,
) -> None:
    device_id, _ = pair_v2(db)  # consented to the disclosure as it is: the slot has no model

    async def refused(conn: Any) -> Any:
        return await disclosure.check(conn, device_id, None, None, None)  # type: ignore[arg-type]

    assert on_db(db, refused) is None  # a server whose slot is empty: nothing changes
    db.execute("UPDATE model_slots SET model_ref = 'anthropic:other-model' WHERE id = %s", (SLOT,))
    why = on_db(db, refused)
    assert why is not None and "allow" in why  # the runs end ai_consent_required (the existing refusal)

    async def now_disclosed(conn: Any) -> Any:
        return await disclosure.current(conn, None)

    doc = on_db(db, now_disclosed)
    mine = [p for p in doc["processors"] if p["slot"] == SLOT]
    assert len(mine) == 1 and mine[0]["dataCategories"] == ["mail", "people"]
    assert rules.second_reading(doc["processors"], "en") is not None  # and the sheet has its line

    async def allow(conn: Any) -> None:
        await disclosure.record(conn, device_id, doc["revision"], False, None, datetime.now(UTC))  # type: ignore[arg-type]

    on_db(db, allow)
    assert on_db(db, refused) is None  # allowed again: the run goes on
    db.execute("UPDATE model_slots SET model_ref = NULL WHERE id = %s", (SLOT,))
    assert on_db(db, refused) is None  # fewer processors send less: still covered


def test_a_revoked_devices_consent_does_not_count_for_the_loop(db: psycopg.Connection) -> None:
    from pisa.db.pool import open_pool
    from pisa.services.perception_live import has_consent

    device_id, _ = pair_v2(db)

    async def covered() -> bool:
        pool = await open_pool(dsn(db), max_size=2)
        await pool.wait()
        try:
            return await has_consent(pool, None)
        finally:
            await pool.close()

    assert asyncio.run(covered()) is True
    db.execute("UPDATE devices SET revoked_at = now() WHERE id = %s", (device_id,))
    assert asyncio.run(covered()) is False  # the revoked phone's consent no longer keeps the reading on


# -- A1's C2-2 and C2-4 ------------------------------------------------------------


def test_the_slot_phrase_fits_inside_a_sentence_in_both_languages() -> None:
    assert rules.SLOT_TEXT[SLOT]["phrase"] == {
        "en": "the second reading of your mail",
        "it": "la seconda lettura della tua posta",
    }
    spec = SLOTS_BY_ID[SLOT]
    assert spec.phrase == "the second reading of your mail" and spec.name == NAME["en"]


def test_the_line_names_every_processor_on_the_slot_the_fallback_included() -> None:
    primary = rules.processor(SLOT, "openai", "OpenAI", "cloud", "m-1")
    fallback = rules.processor(SLOT, "anthropic", "Anthropic", "cloud", "m-2")
    for lang in ("en", "it"):
        line = rules.second_reading([primary, fallback], lang)
        assert line is not None
        assert "OpenAI" in line and "m-1" in line and "Anthropic" in line and "m-2" in line
    single = rules.second_reading([primary], "en")
    assert single == LINE["en"].format(provider="OpenAI", model="m-1")  # one processor: the approved line
