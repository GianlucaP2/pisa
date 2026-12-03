"""The retention profile setting, the decision function under each profile, and the re-fetch seam with its
fake source."""

import re
import shutil
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from pisa.catalog import BUILTIN_ROOT, CatalogError, load
from pisa.perception import retention as retmod
from pisa.perception.refetch import (
    OUTCOMES,
    ObservationRef,
    RefetchBudget,
    Refetched,
    budget_for,
    may_refetch,
)
from pisa.perception.retention import CODES, Decision, Row, current_profile, decide, profile
from pisa.settings import PerceptionSettings, get_perception_settings

RETENTION = load().retention
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
DAY = timedelta(days=1)
FULL, KNOWLEDGE, ADDENDUM = profile("full"), profile("knowledge"), profile("google-addendum")


def row(**kw: object) -> Row:
    base: dict[str, object] = {
        "layer": "raw",
        "channel": "imap_owned",
        "account_class": "personal",
        "retention_class": "text_30d",
        "source_at": T0,
    }
    base.update(kw)
    return Row(**base)  # type: ignore[arg-type]


def at(r: Row, now: datetime, p: retmod.Profile = FULL) -> Decision:
    return decide(r, now, profile=p, retention=RETENTION)


# -- the setting -----------------------------------------------------------------------------------------


def test_the_setting_defaults_to_full_and_takes_the_three_profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PISA_PERCEPTION_PROFILE", raising=False)
    assert PerceptionSettings(_env_file=None).perception_profile == "full"  # type: ignore[call-arg]
    for name in retmod.PROFILES:
        monkeypatch.setenv("PISA_PERCEPTION_PROFILE", name)
        get_perception_settings.cache_clear()
        assert current_profile().name == name
    monkeypatch.setenv("PISA_PERCEPTION_PROFILE", "forever")
    with pytest.raises(ValidationError):
        PerceptionSettings(_env_file=None)  # type: ignore[call-arg]
    get_perception_settings.cache_clear()


def test_the_corroboration_setting_defaults_to_strict_and_takes_two_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PISA_PERCEPTION_CORROBORATION", raising=False)
    assert PerceptionSettings(_env_file=None).perception_corroboration == "strict"  # type: ignore[call-arg]
    monkeypatch.setenv("PISA_PERCEPTION_CORROBORATION", "two_reads")
    assert PerceptionSettings(_env_file=None).perception_corroboration == "two_reads"  # type: ignore[call-arg]
    monkeypatch.setenv("PISA_PERCEPTION_CORROBORATION", "loose")
    with pytest.raises(ValidationError):
        PerceptionSettings(_env_file=None)  # type: ignore[call-arg]


def test_nothing_outside_perception_reads_the_setting() -> None:
    root = Path(retmod.__file__).resolve().parents[1]  # core/pisa
    readers = {
        p.relative_to(root).as_posix()
        for p in root.rglob("*.py")
        if re.search(
            r"get_perception_settings|perception_profile|perception_corroboration|PerceptionSettings",
            p.read_text(),
        )
    }
    # the retention profile's one reader, and the corroboration rule's one reader for the tools (a turn
    # takes it when it opens): any other reader fails here. The live loop's façade builds its deps from them
    # and the blob folder; the API's readiness and the CLI's `pisa perception` read the blob folder (one home,
    # `PerceptionSettings`)
    assert readers == {
        "settings.py",
        "perception/retention.py",
        "perception/tools/turn.py",
        "services/perception_live.py",
        "api/perception.py",
        "cli_perception.py",
    }


def test_profiles_and_their_refetch_parameter() -> None:
    assert FULL.refetch is None and not FULL.backfill_bounded and FULL.addendum is None
    assert KNOWLEDGE.refetch == ADDENDUM.refetch == "open_matter"
    assert profile("knowledge", refetch="on_request").refetch == "on_request"
    for p in (FULL, KNOWLEDGE, ADDENDUM):  # the kept options
        assert not p.work_accounts and p.disconnect_purge
    for name, kw, code in (
        ("nightly", {}, "profile_unknown"),
        ("knowledge", {"refetch": "timer"}, "refetch_policy_unknown"),
        ("full", {"refetch": "on_request"}, "profile_never_refetches"),
    ):
        with pytest.raises(ValueError, match=code):
            profile(name, **kw)


# -- full ------------------------------------------------------------------------------------------------


def test_full_follows_the_class_periods() -> None:
    r = row()
    assert at(r, T0 + 29 * DAY) == Decision("kept", "within_period", T0 + 30 * DAY)
    assert at(r, T0 + 30 * DAY) == Decision("expired", "period_over")
    media = row(retention_class="media_short", channel="app_capture")
    assert at(media, T0 + 7 * DAY).fate == "expired"
    assert at(replace(media, layer="derived"), T0 + 7 * DAY) == Decision(
        "kept", "within_period", T0 + 30 * DAY
    )


def test_matter_life_spans() -> None:
    open_ = row(retention_class="structured_matter", channel="api", matter_open=True)
    assert at(open_, T0 + 400 * DAY) == Decision("kept", "matter_open")
    closed = row(retention_class="structured_matter", matter_closed_at=T0 + 10 * DAY, channel="api")
    assert at(closed, T0 + 39 * DAY) == Decision("kept", "within_period", T0 + 40 * DAY)
    assert at(closed, T0 + 40 * DAY) == Decision("expired", "period_over")
    lone = row(retention_class="structured_matter", channel="api")  # supports no matter: from its source
    assert at(lone, T0 + 30 * DAY) == Decision("expired", "period_over")


def test_owner_classes_until_and_unknown_classes() -> None:
    chat = row(retention_class="owner_statement", channel="chat")
    assert at(chat, T0 + 900 * DAY) == Decision("kept", "owner_setting")
    assert at(replace(chat, layer="derived"), T0 + 900 * DAY) == Decision("kept", "until_erased")
    short = row(until=T0 + 3 * DAY)
    assert at(short, T0 + 2 * DAY) == Decision("kept", "within_period", T0 + 3 * DAY)
    assert at(short, T0 + 3 * DAY) == Decision("expired", "until_reached")
    held = row(retention_class="structured_matter", matter_open=True, until=T0 + 5 * DAY)
    assert at(held, T0) == Decision("kept", "matter_open", T0 + 5 * DAY)
    assert at(row(retention_class="nope"), T0) == Decision("expired", "class_unknown")


@pytest.mark.parametrize("p", [FULL, KNOWLEDGE, ADDENDUM], ids=lambda p: p.name)
def test_a_voice_note_s_audio_is_short_and_its_transcript_is_the_owner_s_statement(p: retmod.Profile) -> None:
    """A1's M4 ruling: the transcript (a derived row) is kept as `owner_statement` keeps its derived layer;
    the audio blob (the raw layer) keeps `audio_short`'s seven days."""
    audio = row(retention_class="audio_short", channel="app_capture")
    assert at(audio, T0 + 6 * DAY, p) == Decision("kept", "within_period", T0 + 7 * DAY)
    assert at(audio, T0 + 7 * DAY, p) == Decision("expired", "period_over")
    transcript = replace(audio, layer="derived")
    assert at(transcript, T0 + 900 * DAY, p) == Decision("kept", "until_erased")
    assert at(transcript, T0 + 900 * DAY, p) == at(
        row(retention_class="owner_statement", channel="chat", layer="derived"), T0 + 900 * DAY, p
    )
    assert at(replace(transcript, connected=False), T0, p) == Decision("purged", "disconnected")


@pytest.mark.parametrize(
    ("derived", "code"),
    [
        ('{ as_class = "nope" }', "unknown_retention_class"),
        ('{ as_class = "owner_confirmed" }', "as_class_not_a_period"),
        ('{ as_class = "audio_short" }', "as_class_not_a_period"),
    ],
)
def test_a_class_kept_as_another_must_name_a_class_with_a_period(
    tmp_path: Path, derived: str, code: str
) -> None:
    root = tmp_path / "catalog"
    shutil.copytree(BUILTIN_ROOT, root, ignore=shutil.ignore_patterns("*.py", "__pycache__"))
    path = root / "retention.toml"
    text = path.read_text(encoding="utf-8")
    old = 'derived = { as_class = "owner_statement" }'
    assert old in text
    path.write_text(text.replace(old, f"derived = {derived}"), encoding="utf-8")
    with pytest.raises(CatalogError) as e:
        load([root])
    assert ("retention.toml", "classes.audio_short.derived", code) in {
        (q.file, q.path, q.code) for q in e.value.problems
    }


def test_full_keeps_graph_rows_and_pointers_and_builds_no_channel_cap() -> None:
    g = row(layer="graph", channel="google_api")
    assert at(g, T0 + 365 * DAY) == Decision("kept", "facts_kept")
    assert at(row(layer="pointer", channel="google_api"), T0 + 365 * DAY) == Decision("kept", "pointer_kept")
    assert at(
        row(channel="google_api", retention_class="structured_matter", matter_open=True), T0 + 90 * DAY
    ) == (Decision("kept", "matter_open"))


# -- kept options ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("p", [FULL, KNOWLEDGE, ADDENDUM], ids=lambda p: p.name)
def test_work_is_purged_and_disconnect_purges(p: retmod.Profile) -> None:
    for layer in ("raw", "derived", "graph", "pointer"):
        assert at(row(layer=layer, account_class="work"), T0, p) == Decision(
            "purged", "account_class_disabled"
        )
        assert at(row(layer=layer, connected=False), T0, p) == Decision("purged", "disconnected")
    confirmed = row(layer="graph", connected=False, owner_confirmed=True)
    assert at(confirmed, T0, p) == Decision("kept", "owner_confirmed")


def test_addendum_disconnect_deletes_confirmed_facts_unless_kept_as_notes() -> None:
    confirmed = row(layer="graph", channel="google_api", connected=False, owner_confirmed=True)
    assert at(confirmed, T0, ADDENDUM) == Decision("purged", "disconnected")
    assert ADDENDUM.addendum is not None
    notes = retmod.Profile(
        "google-addendum",
        pointer_attached_only=True,
        addendum=retmod.Addendum(confirmed_as_notes=True),
    )
    assert at(confirmed, T0, notes) == Decision("kept", "kept_as_note")


# -- knowledge -------------------------------------------------------------------------------------------


def test_knowledge_caps_raw_copies_and_keeps_facts() -> None:
    rec = row(retention_class="structured_matter", channel="api", matter_open=True)
    assert at(rec, T0 + 29 * DAY, KNOWLEDGE) == Decision("kept", "matter_open", T0 + 30 * DAY)
    assert at(rec, T0 + 30 * DAY, KNOWLEDGE) == Decision("expired", "raw_cap")
    assert at(replace(rec, layer="derived"), T0 + 90 * DAY, KNOWLEDGE) == Decision("kept", "matter_open")
    media = row(retention_class="media_short", channel="app_capture")
    assert at(media, T0 + 7 * DAY, KNOWLEDGE) == Decision("expired", "period_over")  # the class is shorter
    chat = row(retention_class="owner_statement", channel="chat")
    assert at(chat, T0 + 90 * DAY, KNOWLEDGE) == Decision("kept", "owner_setting")
    assert at(row(layer="graph"), T0 + 365 * DAY, KNOWLEDGE) == Decision("kept", "facts_kept")


def test_knowledge_keeps_a_pointer_only_while_attached() -> None:
    assert at(row(layer="pointer", matter_open=True), T0, KNOWLEDGE) == Decision("kept", "pointer_attached")
    assert at(row(layer="pointer", owner_confirmed=True), T0, KNOWLEDGE) == Decision(
        "kept", "pointer_attached"
    )
    assert at(row(layer="pointer"), T0, KNOWLEDGE) == Decision("expired", "pointer_detached")


# -- google-addendum ---------------------------------------------------------------------------------------


def test_addendum_applies_to_its_channel_only_and_from_its_date() -> None:
    effective = datetime(2027, 2, 1, tzinfo=UTC)
    fact = row(layer="graph", channel="google_api")
    assert at(fact, T0 + 45 * DAY, ADDENDUM) == Decision("kept", "within_period", effective)
    assert at(fact, effective, ADDENDUM) == Decision("purged", "addendum_cap")
    late = row(layer="graph", channel="google_api", source_at=effective + 10 * DAY)
    assert at(late, effective + 39 * DAY, ADDENDUM) == Decision("kept", "within_period", effective + 40 * DAY)
    assert at(late, effective + 40 * DAY, ADDENDUM) == Decision("purged", "addendum_cap")
    confirmed = row(layer="graph", channel="google_api", owner_confirmed=True)
    assert at(confirmed, effective + 365 * DAY, ADDENDUM) == Decision("kept", "owner_confirmed")
    owned = row(layer="graph", channel="imap_owned")
    assert at(owned, effective + 365 * DAY, ADDENDUM) == Decision("kept", "facts_kept")
    assert at(row(layer="pointer"), T0, ADDENDUM) == Decision("kept", "pointer_kept")
    assert at(row(layer="pointer", channel="google_api"), T0, ADDENDUM) == Decision(
        "expired", "pointer_detached"
    )


def test_addendum_caps_content_of_its_channel() -> None:
    effective = datetime(2027, 2, 1, tzinfo=UTC)
    rec = row(channel="google_api", retention_class="structured_matter", matter_open=True)
    assert at(rec, effective, ADDENDUM) == Decision("expired", "addendum_cap")
    assert at(replace(rec, channel="imap_owned"), effective, ADDENDUM) == Decision("kept", "matter_open")


def test_every_decision_code_is_listed() -> None:
    assert len(set(CODES)) == len(CODES)
    assert all(re.fullmatch(r"[a-z_]+", c) for c in CODES)
    source = Path(__file__).read_text()
    for code in CODES:
        assert f'"{code}"' in source.split("def test_every_decision_code")[0], code


# -- the re-fetch seam -------------------------------------------------------------------------------------


class FakeSource:
    """The fake refetcher: a dict from observation id to the bytes the source has now; counts the calls."""

    def __init__(self, items: dict[str, bytes]) -> None:
        self.items = items
        self.calls: list[str] = []

    def fetch(self, observation_ref: ObservationRef) -> bytes | None:
        self.calls.append(observation_ref.observation_id)
        return self.items.get(observation_ref.observation_id)


REF = ObservationRef("sha256:" + "a" * 64, "google_api", "pisa:mail/acct-1", "<m1@shop.example>", "t-1")
GONE = ObservationRef("sha256:" + "b" * 64, "google_api", "pisa:mail/acct-1", "<m2@shop.example>")


def test_the_policy() -> None:
    assert may_refetch("open_matter", matter_open=True, owner_asked=False)
    assert not may_refetch("open_matter", matter_open=False, owner_asked=True)
    assert may_refetch("on_request", matter_open=False, owner_asked=True)
    assert not may_refetch("on_request", matter_open=True, owner_asked=False)
    assert not may_refetch(None, matter_open=True, owner_asked=True)


def test_the_budget_applies_policy_and_a_daily_quota() -> None:
    source = FakeSource({REF.observation_id: b"raw mail"})
    budget = RefetchBudget(source, "open_matter", quota_per_day=2, zone=UTC)
    now = T0
    assert budget.fetch(REF, now=now, matter_open=False, owner_asked=True) == Refetched("policy_forbids")
    assert source.calls == [] and budget.used(now) == 0
    assert budget.fetch(REF, now=now, matter_open=True, owner_asked=False) == Refetched(
        "refetched", b"raw mail"
    )
    assert budget.fetch(GONE, now=now, matter_open=True, owner_asked=False) == Refetched("source_gone")
    assert budget.used(now) == 2  # a failed attempt costs its unit too
    assert budget.fetch(REF, now=now, matter_open=True, owner_asked=False) == Refetched("quota_exhausted")
    assert len(source.calls) == 2
    tomorrow = datetime(2026, 12, 2, 0, 0, tzinfo=UTC)
    assert budget.used(tomorrow) == 0
    assert budget.fetch(REF, now=tomorrow, matter_open=True, owner_asked=False).outcome == "refetched"
    with pytest.raises(ValueError, match="naive_datetime"):
        budget.fetch(REF, now=datetime(2026, 12, 2), matter_open=True, owner_asked=False)
    assert {r.outcome for r in (Refetched(o) for o in OUTCOMES)} == set(OUTCOMES)


def test_the_quota_day_is_the_users_day() -> None:
    """The daily quota cuts at the end of the user's day in their zone (`overdue.day_end`), like every other
    daily job, never at UTC midnight."""
    rome = ZoneInfo("Europe/Rome")
    source = FakeSource({REF.observation_id: b"raw mail"})
    budget = RefetchBudget(source, "open_matter", quota_per_day=1, zone=rome)
    late = datetime(2026, 12, 1, 22, 30, tzinfo=UTC)  # 23:30 in Rome, 1 December
    assert budget.fetch(REF, now=late, matter_open=True, owner_asked=False).outcome == "refetched"
    after_midnight = datetime(2026, 12, 1, 23, 30, tzinfo=UTC)  # 00:30 in Rome, 2 December: same UTC day
    assert budget.used(after_midnight) == 0
    assert budget.fetch(REF, now=after_midnight, matter_open=True, owner_asked=False).outcome == "refetched"
    next_utc_day = datetime(2026, 12, 2, 0, 30, tzinfo=UTC)  # 01:30 in Rome, still 2 December
    assert budget.used(next_utc_day) == 1
    assert budget.fetch(REF, now=next_utc_day, matter_open=True, owner_asked=False).outcome == (
        "quota_exhausted"
    )


def test_a_profile_gives_its_budget_and_full_never_refetches() -> None:
    source = FakeSource({REF.observation_id: b"x"})
    full = budget_for(FULL, source, UTC)
    assert full.fetch(REF, now=T0, matter_open=True, owner_asked=True) == Refetched("policy_forbids")
    knowledge = budget_for(profile("knowledge", refetch="on_request"), source, UTC)
    assert knowledge.quota_per_day == retmod.REFETCH_QUOTA_PER_DAY
    assert knowledge.fetch(REF, now=T0, matter_open=False, owner_asked=True).outcome == "refetched"
    assert source.calls == [REF.observation_id]
