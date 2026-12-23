"""`pisa doctor --live`: with natural mode set, open a real session with the configured talker and model (a
few seconds, no audio: it spends a little, so it is opt-in), close it, and say OK or the exact refusal: its
kind and code, never the key. Why a natural talk closes at once, without the phone."""

import asyncio
from collections.abc import Mapping
from typing import Any

from pisa.domain import app_id, guide, model_catalog
from pisa.ports.talker import Talker, TalkerConfig, TalkerError
from pisa.settings import Settings

OPEN_WITHIN_S = 15.0


def default_talkers() -> dict[str, Talker]:
    from pisa.connectors.talker_gemini import GeminiLive
    from pisa.connectors.talker_xai import GrokVoice

    return {"gemini": GeminiLive(), "xai": GrokVoice()}


async def talker_check(
    conn: Any, settings: Settings, talkers: Mapping[str, Talker] | None = None
) -> tuple[str, dict[str, object]]:
    """(the doctor's text key, its values): `talker_off` (economy), `talker_no_key`, `talker_ok` or
    `talker_failed` (the refusal's kind, code and the provider's words, the key cut out)."""
    from pisa.infra.keys import KeyStore
    from pisa.services import settings as settings_service

    stored = await settings_service.load(conn, "en-US")
    conversation = stored["conversation"]
    if conversation.get("mode") != "natural":
        return "talker_off", {}
    talker_id = str(conversation.get("talker"))
    talker = (talkers or default_talkers())[talker_id]
    model = model_catalog.default_model("talker", talker_id)
    values: dict[str, object] = {"talker": talker.name, "model": model}
    key = await KeyStore(settings.secrets_key).get(conn, talker.key_provider)
    if not key:
        return "talker_no_key", values | {"provider": talker.key_provider}
    voice = (conversation.get("voices") or {}).get(talker_id) or talker.default_voice
    cfg = TalkerConfig(key=key, voice=voice, lang="en-US", instructions="Pisa's doctor: a connection check.")
    try:
        session = await asyncio.wait_for(talker.open(cfg), OPEN_WITHIN_S)
    except TalkerError as err:
        return "talker_failed", values | {"kind": err.message, "code": err.status or "-",
                                          "reason": _safe(err.reason or "-", key)}  # fmt: skip
    except Exception as exc:  # a timeout, or a connector's unexpected error: its class and its message
        return "talker_failed", values | {"kind": exc.__class__.__name__, "code": "-",
                                          "reason": _safe(str(exc) or "-", key)}  # fmt: skip
    await session.close()
    return "talker_ok", values


def _safe(text: str, key: str) -> str:
    """The provider's exact words, with the key (and anything key-like) masked (`failures.redact`)."""
    from pisa.failures import redact

    return redact(text, key)[:400]


def gmail_catchup_note(settings: Settings) -> str | None:
    """The information line of the one-time catch-up past a withheld period, when some of its windows hit
    the thread cap (`guide.CATCHUP_CAPPED_WORDS`), for `guide.CATCHUP_NOTE_DAYS` after it ran; else None.
    Never a finding: it says what already happened. None over REST and when the database does not answer."""
    from datetime import UTC, datetime, timedelta

    import psycopg

    from pisa.connectors.google.gmail_mcp import THREADS_MAX
    from pisa.domain import locale
    from pisa.services.google_sync import ACCESS_CATCHUP_KEY

    if settings.google_transport != "mcp":
        return None
    try:
        with psycopg.connect(settings.database_url, connect_timeout=3, autocommit=True) as conn:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = %s", (ACCESS_CATCHUP_KEY,)
            ).fetchone()
    except psycopg.Error:
        return None
    done = row[0] if row is not None else None
    if not isinstance(done, dict) or not done.get("done") or int(done.get("capped") or 0) <= 0:
        return None
    try:
        at = datetime.fromisoformat(str(done.get("at")))
    except ValueError:
        return None
    if datetime.now(UTC) - at > timedelta(days=guide.CATCHUP_NOTE_DAYS):
        return None
    return locale.pick(guide.CATCHUP_CAPPED_WORDS, settings.language).format(
        days=int(done.get("days") or 0),
        capped=int(done["capped"]),
        windows=int(done.get("windows") or 0),
        max=THREADS_MAX,
    )


def gmail_stalled_findings(settings: Settings) -> list[str]:
    """The doctor's `gmail_sync_stalled` lines, in the server's language, while the watchdog's state is set
    (read live, so it never shows stale): for `withheld`, one line per reason code Gmail held threads back
    for (`guide.OMITTED_WORDS`, code and count); for `approval_waiting` `guide.APPROVAL_WAITING_WORDS` and the
    read that waits (`google_prompts.TOOL_WAITS`), then
    the withheld lines; for the other causes their words and the hint, then the
    withheld lines when the last whole listing left threads out too. None over REST, and when the database
    does not answer (the doctor is offline first: it says nothing it cannot read)."""
    import psycopg

    from pisa.domain import locale
    from pisa.services.gmail_watchdog import stalled_now
    from pisa.services.google_prompts import TOOL_WAITS

    if settings.google_transport != "mcp":
        return []
    try:
        with psycopg.connect(settings.database_url, connect_timeout=3, autocommit=True) as conn:
            state = stalled_now(conn)
            waits = conn.execute(
                "SELECT DISTINCT prompt ->> 'tool' FROM google_prompts "
                "WHERE product = 'gmail' AND answered_at IS NULL ORDER BY 1"
            ).fetchall()
    except psycopg.Error:
        return []
    if state is None:
        return []
    words = locale.pick(guide.OMITTED_WORDS, settings.language)
    counts: dict[str, int] = state.get("omitted") or {}
    withheld = [f"{words.get(code, words['OTHER'])} ({code}: {n})" for code, n in sorted(counts.items())]
    cause = state.get("cause")
    if cause == "withheld":  # Gmail's own reasons say it: the hint (it reads it later) would not hold
        return withheld
    if cause == "approval_waiting":  # a Google question waits in the app: answering it is the way on
        said = locale.pick(guide.APPROVAL_WAITING_WORDS, settings.language)
        named = [locale.pick(TOOL_WAITS[t], settings.language) for (t,) in waits if t in TOOL_WAITS]
        return [" ".join([said, *named]), *withheld]
    if cause == "short":  # each cause in its own words; the hint is the same
        said = guide.doctor_text(
            "gmail_sync_stalled_short", settings.language, n=int(state.get("checks") or 0)
        )
    elif cause == "baseline":
        said = guide.doctor_text(
            "gmail_sync_stalled_baseline", settings.language,
            week=int(state.get("week") or 0), expected=int(state.get("expected") or 0),
        )  # fmt: skip
    else:
        values = {"hours": state["hours"], "count": state["unheld_threads"]}
        said = guide.doctor_text("gmail_sync_stalled", settings.language, **values)
    return [f"{said} " + guide.doctor_text("gmail_sync_stalled_hint", settings.language), *withheld]


def apple_legacy_findings(settings: Settings) -> list[str]:
    """The doctor's `apple_legacy_kept` line while conversations of before 0051 still hold the phone's or
    Apple's map results (the worker's start clears them, `services/apple_legacy.py`: still there, it has
    not run since the update or it failed). Read live; none when the database does not answer."""
    import psycopg

    from pisa.services import apple_legacy

    try:
        with psycopg.connect(settings.database_url, connect_timeout=3, autocommit=True) as conn:
            n = apple_legacy.kept(conn)
    except psycopg.Error:
        return []
    return [guide.doctor_text(apple_legacy.DOCTOR_KEY, settings.language, n=n)] if n else []


def apple_legacy_unclassified_findings(settings: Settings) -> list[str]:
    """The doctor's `apple_legacy_unclassified` line while conversations of before 0051 hold place details
    whose map can't be told (`apple_legacy.unclassified`: left as they are). Read live; none when the database
    does not answer."""
    import psycopg

    from pisa.services import apple_legacy

    try:
        with psycopg.connect(settings.database_url, connect_timeout=3, autocommit=True) as conn:
            n = apple_legacy.unclassified(conn)
    except psycopg.Error:
        return []
    return [guide.doctor_text(apple_legacy.UNCLASSIFIED_KEY, settings.language, n=n)] if n else []


def app_id_findings(settings: Settings) -> list[str]:
    """The doctor's keys for the iPhone app's App ID (`<PISA_APNS_TEAM_ID>.<PISA_APNS_TOPIC>`, what App Attest
    proves a phone's key against), from the settings alone: `app_id_half`, `app_id_team`, `app_id_topic`,
    `app_attest_env`. Both unset is no finding (`app_id_unset` is a note, `app_id_note`)."""
    team, topic = settings.apns_team_id or "", settings.apns_topic or ""
    found: list[str] = []
    if bool(team) != bool(topic):
        found.append("app_id_half")
    else:
        if team and not app_id.is_team_id(team):
            found.append("app_id_team")
        if topic and (topic.startswith(f"{team}.") or not app_id.is_bundle_id(topic)):
            found.append("app_id_topic")
    if settings.app_attest_env == "development" and settings.env == "prod":
        found.append("app_attest_env")
    return found


def app_id_note(settings: Settings) -> bool:
    """Both unset: a note (`app_id_unset`), not a finding: a headless server is fine without an App ID."""
    return not (settings.apns_team_id or settings.apns_topic)


async def phone_without_app_id(conn: Any, settings: Settings) -> bool:
    """An iPhone is paired (not revoked) and no App ID is set, so its key cannot be attested."""
    if settings.apns_team_id and settings.apns_topic:
        return False
    row = await (
        await conn.execute("SELECT 1 FROM devices WHERE platform = 'ios' AND revoked_at IS NULL LIMIT 1")
    ).fetchone()
    return row is not None


PERCEPTION_TABLES_SQL = """
SELECT to_regnamespace('perception') IS NOT NULL
   AND has_schema_privilege('perception', 'USAGE')
   AND EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
               WHERE n.nspname = 'perception' AND c.relkind = 'r')
   AND NOT EXISTS (
       SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
       WHERE n.nspname = 'perception' AND c.relkind = 'r'
         AND NOT (has_table_privilege(c.oid, 'SELECT') AND has_table_privilege(c.oid, 'INSERT')
                  AND has_table_privilege(c.oid, 'DELETE')
                  AND (c.relname = 'change_log' OR has_table_privilege(c.oid, 'UPDATE'))))
"""  # change_log is append-only: the application role is never granted UPDATE on it


def perception_store_unavailable(conn: Any) -> bool:
    """The perception store cannot be read and written by the role `conn` is: the schema is not there (its
    migration has not run), or a table lacks a privilege the application role has (a missing GRANT)."""
    row = conn.execute(PERCEPTION_TABLES_SQL).fetchone()
    return not (row is not None and row[0])


async def live_lines(
    settings: Settings, lang: str, talkers: Mapping[str, Talker] | None = None
) -> tuple[bool, str, str | None]:
    """(the talker is fine, its line, the paired-iPhone-without-an-App-ID finding or None) for `pisa doctor
    --live`."""
    import psycopg

    async with await psycopg.AsyncConnection.connect(settings.database_url, autocommit=True) as conn:
        key, values = await talker_check(conn, settings, talkers)
        phone = await phone_without_app_id(conn, settings)
    finding = guide.doctor_text("app_id_unset_phone", lang) if phone else None
    return key in ("talker_ok", "talker_off"), guide.doctor_text(key, lang, **values), finding
