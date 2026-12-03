"""Ingest: the one write entry point. Idempotence, refusals, revisions and deletes, late and out-of-order
arrival, one mail through two channels (`same_capture`), the gate's drops and taints, quotes of the owner,
blob bytes, and the free check: shuffled, late and duplicate arrival give identical tables.

The gates here are stand-ins defined in this file, returning the real `pisa.perception.store.gate.Verdict`, so
each test chooses what the gate says."""

import copy
import hashlib
import random
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
from psycopg import sql

from pisa.perception.observation import segment_id
from pisa.perception.store import ingest as ingest_module
from pisa.perception.store.blobs import BlobStore
from pisa.perception.store.dump import digest, dump
from pisa.perception.store.gate import Verdict
from pisa.perception.store.ingest import ingest
from pisa.perception.store.migrate import migrate
from tests.conftest import drop_database
from tests.perception_examples import EXAMPLES, FAKE_ROOT_SECRET, fresh, seal, seg, span


def verdict(
    ok: bool = True,
    codes: tuple[str, ...] = (),
    taints: Mapping[str, str] | None = None,
    drops: tuple[str, ...] = (),
) -> Verdict:
    return Verdict(ok, codes, dict(taints or {}), drops)


def passes(_obs: Mapping[str, Any]) -> Verdict:
    return verdict()


@pytest.fixture
def store_url(test_database_url: str) -> Iterator[str]:
    parsed = urlparse(test_database_url)
    admin = urlunparse(parsed._replace(path="/postgres"))
    name = parsed.path.lstrip("/") + "_ingest"
    with psycopg.connect(admin, autocommit=True) as conn:
        drop_database(conn, name)
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = urlunparse(parsed._replace(path=f"/{name}"))
    migrate(url)
    yield url
    with psycopg.connect(admin, autocommit=True) as conn:
        drop_database(conn, name)


@pytest.fixture
def conn(store_url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(store_url, autocommit=True) as c:
        yield c


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs", FAKE_ROOT_SECRET)


def with_bytes(obs: dict[str, Any]) -> tuple[dict[str, Any], dict[str, bytes]]:
    """The example with real bytes behind each blob part (the examples name digests of labels), resealed."""
    media: dict[str, bytes] = {}
    for part in obs["data"]["parts"]:
        if "blob" in part:
            data = b"synthetic bytes of " + part["id"].encode() + obs["subject"].encode()
            name = "sha256:" + hashlib.sha256(data).hexdigest()
            part["blob"] = {**part["blob"], "digest": name, "size": len(data)}
            media[name] = data
    return seal(obs), media


def every_example() -> tuple[list[dict[str, Any]], dict[str, bytes]]:
    out: list[dict[str, Any]] = []
    media: dict[str, bytes] = {}
    for name in EXAMPLES:
        obs, more = with_bytes(fresh(name))
        out.append(obs)
        media.update(more)
    return out, media


def empty(conn: psycopg.Connection, blobs: BlobStore) -> None:
    names = [
        str(r[0])
        for r in conn.execute(
            "SELECT relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'perception' AND relkind = 'r' AND relname <> 'schema_migrations'"
        ).fetchall()
    ]
    conn.execute(
        sql.SQL("TRUNCATE {} RESTART IDENTITY CASCADE").format(
            sql.SQL(", ").join(sql.Identifier("perception", n) for n in names)
        )
    )
    for path in sorted(blobs.root.rglob("*"), reverse=True) if blobs.root.exists() else []:
        path.unlink() if path.is_file() else path.rmdir()


def run(
    conn: psycopg.Connection,
    blobs: BlobStore,
    observations: Sequence[Mapping[str, Any]],
    media: Mapping[str, bytes],
    gate: Callable[[Mapping[str, Any]], Verdict] = passes,
) -> str:
    empty(conn, blobs)
    for obs in observations:
        ingest(conn, obs, gate=gate, blobs=blobs, media=media)
    return digest(dump(conn))


def count(conn: psycopg.Connection, table: str) -> int:
    row = conn.execute(sql.SQL("SELECT count(*) FROM perception.{}").format(sql.Identifier(table))).fetchone()
    assert row is not None
    return int(row[0])


def raw(name: str) -> bytes:
    return bytes.fromhex(name.removeprefix("sha256:"))


# -- the basics --------------------------------------------------------------------------------------------


def test_every_example_is_written_with_its_parts_segments_and_descriptions(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    observations, media = every_example()
    results = [ingest(conn, o, gate=passes, blobs=blobs, media=media) for o in observations]
    assert [r.status for r in results] == [
        "revised" if "supersedes" in o["data"]["ref"] else "inserted" for o in observations
    ]
    assert count(conn, "observation") == len(observations)
    assert count(conn, "part") == sum(len(o["data"]["parts"]) for o in observations)
    assert count(conn, "segment") == sum(len(o["data"]["segments"]) for o in observations)
    assert count(conn, "description") == sum(len(o["data"].get("descriptions", [])) for o in observations)
    assert count(conn, "blob") == len(media)
    # the stored segment ids are the format's
    for o in observations:
        stored = {
            bytes(r[0]).hex()
            for r in conn.execute(
                "SELECT id FROM perception.segment WHERE observation_id = %s", (raw(o["id"]),)
            ).fetchall()
        }
        assert stored == {segment_id(o["id"], s["part"], s["selector"]) for s in o["data"]["segments"]}
    # the core computes the trust level; the adapter sent none
    levels = dict(conn.execute("SELECT proof, trust FROM perception.observation").fetchall())
    assert levels == {"none": "outside", "device_signature": "owner_proven", "source_auth": "known"}
    log = conn.execute("SELECT op, actor, codes, target_id, before_sha, after_sha FROM perception.change_log")
    assert sorted(log.fetchall()) == sorted(("ingest", "code", [r.status], None, None, None) for r in results)


def test_a_text_segment_hashes_its_span(conn: psycopg.Connection, blobs: BlobStore) -> None:
    mail = fresh("a_order_mail")
    ingest(conn, mail, gate=passes, blobs=blobs)
    confirmed = "Your order LO-48213 is confirmed: Arco desk lamp, brass, €89.00."
    sid = segment_id(mail["id"], "p2", mail["data"]["segments"][2]["selector"])
    row = conn.execute(
        "SELECT content_sha, idx FROM perception.segment WHERE id = %s", (bytes.fromhex(sid),)
    ).fetchone()
    assert row == (hashlib.sha256(confirmed.encode()).digest(), 2)


def test_the_gate_is_required(blobs: BlobStore) -> None:
    with pytest.raises(TypeError):
        ingest(None, fresh("b_chat_turn"), blobs=blobs)  # type: ignore[call-arg, arg-type]


def test_the_same_observation_twice_writes_nothing_the_second_time(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    observations, media = every_example()
    for o in observations:
        ingest(conn, o, gate=passes, blobs=blobs, media=media)
    before = dump(conn)
    log = count(conn, "change_log")
    asked: list[str] = []

    def watching(obs: Mapping[str, Any]) -> Verdict:
        asked.append(obs["id"])
        return verdict()

    again = [ingest(conn, o, gate=watching, blobs=blobs, media=media) for o in observations]
    assert {r.status for r in again} == {"duplicate"}
    assert [r.observation_id for r in again] == [o["id"] for o in observations]
    assert asked == []
    assert count(conn, "change_log") == log
    assert dump(conn) == before


def test_a_refusal_writes_one_journal_row_and_nothing_else(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    photo, media = with_bytes(fresh("d_photo_glance"))

    def refuses(_obs: Mapping[str, Any]) -> Verdict:
        return verdict(ok=False, codes=("frame_unfiltered",))

    for expected_rows in (1, 2):  # one row per arrival: a refusal has no id to fold arrivals by
        result = ingest(conn, photo, gate=refuses, blobs=blobs, media=media)
        assert (result.status, result.codes, result.observation_id) == ("refused", ("frame_unfiltered",), "")
        assert count(conn, "change_log") == expected_rows
    assert count(conn, "observation") == count(conn, "blob") == count(conn, "blob_key") == 0
    assert not blobs.root.exists() or not any(p.is_file() for p in blobs.root.rglob("*"))
    rows = conn.execute(
        "SELECT op, actor, codes, target_kind, target_id, before_sha, after_sha, tool "
        "FROM perception.change_log"
    ).fetchall()
    assert rows == [("ingest_refused", "code", ["frame_unfiltered"], None, None, None, None, None)] * 2


def test_a_refused_photo_comes_in_when_the_gate_passes_it(conn: psycopg.Connection, blobs: BlobStore) -> None:
    photo, media = with_bytes(fresh("d_photo_glance"))
    ingest(conn, photo, gate=lambda _o: verdict(ok=False, codes=("x",)), blobs=blobs, media=media)
    assert ingest(conn, photo, gate=passes, blobs=blobs, media=media).status == "inserted"


def test_blob_bytes_must_be_there_and_be_the_named_ones(conn: psycopg.Connection, blobs: BlobStore) -> None:
    photo, media = with_bytes(fresh("d_photo_glance"))
    (name,) = media
    assert ingest(conn, photo, gate=passes, blobs=blobs).codes == ("blob_missing",)
    wrong = {name: media[name] + b"!"}
    assert ingest(conn, photo, gate=passes, blobs=blobs, media=wrong).codes == ("blob_mismatch",)
    assert count(conn, "observation") == 0
    assert ingest(conn, photo, gate=passes, blobs=blobs, media=media).status == "inserted"
    assert blobs.get(conn, blobs.address(raw(name))) == media[name]
    # no plaintext under the blob root
    for path in blobs.root.rglob("*"):
        if path.is_file():
            assert media[name] not in path.read_bytes()


def test_no_stored_column_holds_a_blob_s_plaintext_digest(conn: psycopg.Connection, blobs: BlobStore) -> None:
    observations, media = every_example()
    for o in observations:
        assert ingest(conn, o, gate=passes, blobs=blobs, media=media).status in ("inserted", "revised")
    assert media
    held = conn.execute(
        "SELECT string_agg(t::text, '') FROM (SELECT p::text AS t FROM perception.part p "
        "UNION ALL SELECT b::text FROM perception.blob b "
        "UNION ALL SELECT s::text FROM perception.segment s) x"
    ).fetchone()
    assert held is not None
    for name, data in media.items():
        plain = raw(name)
        assert plain.hex() not in held[0]
        address = blobs.address(plain)
        assert conn.execute(
            "SELECT count(*) FROM perception.blob WHERE digest = %s", (address,)
        ).fetchone() == (1,)
        assert conn.execute(
            "SELECT bool_and(body_sha = blob_digest) FROM perception.part WHERE blob_digest = %s", (address,)
        ).fetchone() == (True,)
        assert blobs.get(conn, address) == data


def test_one_attachment_in_two_mails_is_one_blob_and_two_parts(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    first, media = with_bytes(fresh("f_invoice_mail"))
    second = copy.deepcopy(first)
    second["subject"] = "<another@lumen-oak.example>"
    seal(second)
    assert ingest(conn, first, gate=passes, blobs=blobs, media=media).status == "inserted"
    assert ingest(conn, second, gate=passes, blobs=blobs).status == "inserted"  # its bytes are stored already
    assert count(conn, "blob") == count(conn, "blob_key") == 1
    assert count(conn, "part") == 2 * len(first["data"]["parts"])


def test_a_failure_midway_leaves_nothing(
    conn: psycopg.Connection, blobs: BlobStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo, media = with_bytes(fresh("d_photo_glance"))

    def broken(*_args: object) -> None:
        raise RuntimeError("disk_full")

    monkeypatch.setattr(ingest_module, "_link_quotes", broken)
    with pytest.raises(RuntimeError):
        ingest(conn, photo, gate=passes, blobs=blobs, media=media)
    for table in ("observation", "part", "segment", "description", "blob", "blob_key", "change_log"):
        assert count(conn, table) == 0, table


# -- the gate's drops and taints ---------------------------------------------------------------------------


def test_a_dropped_part_goes_with_its_segments_and_descriptions(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    courier = fresh("g_courier_status")
    voice, media = with_bytes(fresh("e_voice_note"))
    blob_part = next(p["id"] for p in voice["data"]["parts"] if "blob" in p)
    result = ingest(conn, voice, gate=lambda _o: verdict(drops=(blob_part,)), blobs=blobs, media=media)
    assert result.status == "inserted"
    parts = {r[0] for r in conn.execute("SELECT part_id FROM perception.part").fetchall()}
    assert blob_part not in parts
    on_it = [s["id"] for s in voice["data"]["segments"] if s["part"] == blob_part]
    assert count(conn, "segment") == len(voice["data"]["segments"]) - len(on_it)
    assert count(conn, "blob") == 0
    ingest(conn, courier, gate=passes, blobs=blobs)
    assert count(conn, "observation") == 2


def test_the_gate_s_taint_marks_outside_and_instruction(conn: psycopg.Connection, blobs: BlobStore) -> None:
    chat = fresh("b_chat_turn")  # the owner's own new text: not outside
    stored = segment_id(chat["id"], "p1", chat["data"]["segments"][0]["selector"])
    ingest(conn, chat, gate=lambda _o: verdict(taints={stored: "injected"}), blobs=blobs)
    assert conn.execute("SELECT outside, instruction FROM perception.segment").fetchone() == (True, True)
    empty(conn, blobs)
    ingest(conn, chat, gate=lambda _o: verdict(taints={stored: "quoted"}), blobs=blobs)
    assert conn.execute("SELECT outside, instruction FROM perception.segment").fetchone() == (True, False)
    empty(conn, blobs)
    ingest(conn, chat, gate=passes, blobs=blobs)
    assert conn.execute("SELECT outside, instruction FROM perception.segment").fetchone() == (False, False)


# -- revisions, deletes, earliest capture ------------------------------------------------------------------


def test_a_revision_that_arrives_first_waits_for_the_one_it_supersedes(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    event, update = fresh("c_calendar_event"), fresh("c_calendar_update")
    assert update["data"]["ref"]["supersedes"] == event["id"]
    in_order = run(conn, blobs, [event, update], {})
    late = ingest(conn, update, gate=passes, blobs=blobs)  # a no-op: already in
    assert late.status == "duplicate"
    empty(conn, blobs)
    first = ingest(conn, update, gate=passes, blobs=blobs)
    assert (first.status, first.codes) == ("revised", ("supersedes_pending",))
    assert count(conn, "supersedes_pending") == 1
    assert conn.execute("SELECT supersedes FROM perception.observation").fetchone() == (None,)
    ingest(conn, event, gate=passes, blobs=blobs)
    assert count(conn, "supersedes_pending") == 0
    assert conn.execute(
        "SELECT supersedes FROM perception.observation WHERE id = %s", (raw(update["id"]),)
    ).fetchone() == (raw(event["id"]),)
    assert digest(dump(conn)) == in_order


def test_a_tombstone_is_stored_deleted_and_the_earlier_row_is_kept(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    event, update = fresh("c_calendar_event"), fresh("c_calendar_update")
    update["data"]["ref"]["deleted"] = True
    seal(update)
    ingest(conn, event, gate=passes, blobs=blobs)
    before = conn.execute("SELECT * FROM perception.observation").fetchone()
    assert ingest(conn, update, gate=passes, blobs=blobs).status == "revised"
    rows = dict(conn.execute("SELECT id, deleted FROM perception.observation").fetchall())
    assert rows == {raw(event["id"]): False, raw(update["id"]): True}
    assert (
        conn.execute("SELECT * FROM perception.observation WHERE id = %s", (raw(event["id"]),)).fetchone()
        == before
    )


def test_a_revision_that_names_itself_is_refused(conn: psycopg.Connection, blobs: BlobStore) -> None:
    event = fresh("c_calendar_event")
    event["data"]["ref"]["supersedes"] = event["id"]
    assert ingest(conn, event, gate=passes, blobs=blobs).codes == ("supersedes_self",)


def test_the_earliest_delivery_of_one_capture_is_kept_whatever_the_order(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    early = fresh("g_courier_status")
    late = copy.deepcopy(early)
    late["time"] = late["data"]["times"]["captured"] = "2026-11-17T15:00:00Z"
    assert late["id"] == seal(copy.deepcopy(late))["id"] == early["id"]  # the parts are equal: one capture
    a = run(conn, blobs, [early, late], {})
    b = run(conn, blobs, [late, early], {})
    assert a == b
    row = conn.execute("SELECT t_captured FROM perception.observation").fetchone()
    assert row is not None and row[0].isoformat() == "2026-11-17T14:05:31+00:00"
    assert count(conn, "change_log") == 1


def test_a_source_that_changes_an_item_in_place_gives_two_observations(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    first = fresh("g_courier_status")
    edited = copy.deepcopy(first)
    edited["data"]["parts"][0]["json"]["status"] = "in_transit"
    seal(edited)
    assert ingest(conn, first, gate=passes, blobs=blobs).codes == ()
    assert ingest(conn, edited, gate=passes, blobs=blobs).codes == ("capture_shared",)
    assert count(conn, "observation") == 2
    assert run(conn, blobs, [first, edited], {}) == run(conn, blobs, [edited, first], {})


# -- one mail, several channels ----------------------------------------------------------------------------


def through(mail: dict[str, Any], channel: str) -> dict[str, Any]:
    copy_ = copy.deepcopy(mail)
    copy_["data"]["channel"] = channel
    return seal(copy_)


def test_one_mail_through_two_channels_is_two_observations_joined_by_same_capture(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    owned = through(fresh("a_order_mail"), "imap_owned")
    google = fresh("a_order_mail")
    assert owned["id"] != google["id"]
    a = run(conn, blobs, [owned, google], {})
    pairs = set(
        conn.execute("SELECT observation_id, other_id, channel, other_channel FROM perception.same_capture")
    )
    assert pairs == {
        (raw(owned["id"]), raw(google["id"]), "imap_owned", "google_api"),
        (raw(google["id"]), raw(owned["id"]), "google_api", "imap_owned"),
    }
    channels = dict(conn.execute("SELECT id, channel FROM perception.observation").fetchall())
    assert channels == {raw(owned["id"]): "imap_owned", raw(google["id"]): "google_api"}  # never relabelled
    assert run(conn, blobs, [google, owned], {}) == a


def test_same_capture_leaves_out_other_mails_and_in_place_changes(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    mail = fresh("a_order_mail")
    other = fresh("a_order_mail")
    other["subject"] = "<another@lumen-oak.example>"
    edited = copy.deepcopy(mail)
    edited["data"]["parts"][0]["text"] = "Re: Pickup point?"
    edited["data"]["segments"][0]["selector"] = span("Re: Pickup point?", "Re: Pickup point?")
    for o in (mail, seal(other), seal(edited)):
        ingest(conn, o, gate=passes, blobs=blobs)
    assert count(conn, "observation") == 3
    assert count(conn, "same_capture") == 0


# -- quotes of the owner -----------------------------------------------------------------------------------


def quoting_mail(text: str) -> dict[str, Any]:
    mail = fresh("a_order_mail")
    mail["subject"] = "<q1@lumen-oak.example>"
    body = "Thanks for your note.\n\n" + text + "\n"
    mail["data"]["parts"][1]["text"] = body
    mail["data"]["segments"] = [
        mail["data"]["segments"][0],
        seg(2, "p2", "sentence", span(body, "Thanks for your note."), "counterpart", "new", True),
        seg(3, "p2", "block", span(body, text), "owner", "quoted", True),
    ]
    return seal(mail)


def test_a_quote_of_the_owner_s_text_points_at_it_whatever_arrives_first(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    chat = fresh("b_chat_turn")
    text = chat["data"]["parts"][0]["text"]
    mail = quoting_mail(text)
    owners = bytes.fromhex(segment_id(chat["id"], "p1", chat["data"]["segments"][0]["selector"]))
    a = run(conn, blobs, [chat, mail], {})
    links = conn.execute("SELECT quote_of FROM perception.segment WHERE quote_of IS NOT NULL").fetchall()
    assert links == [(owners,)]
    assert run(conn, blobs, [mail, chat], {}) == a
    # text of an outside capture is never what a quote restates
    outside = copy.deepcopy(chat)
    outside["data"]["trust"] = {"proof": "none"}
    run(conn, blobs, [seal(outside), mail], {})
    assert conn.execute("SELECT count(quote_of) FROM perception.segment").fetchone() == (0,)


# -- the free check ----------------------------------------------------------------------------------------


def arrivals(items: Sequence[dict[str, Any]], seed: int) -> dict[str, list[dict[str, Any]]]:
    rng = random.Random(seed)  # noqa: S311 (a seeded test shuffle)
    n = len(items)
    shuffled = list(items)
    rng.shuffle(shuffled)
    late = sorted(
        range(n), key=lambda i: rng.randint(i + 1, n - 1) + 0.5 if i < n - 1 and rng.random() < 0.4 else i
    )
    twice = sorted([(i, 0, i) for i in range(n)] + [(rng.uniform(i, n), 1, i) for i in range(n)])
    return {
        "shuffled": shuffled,
        "late": [items[i] for i in late],
        "duplicate": [items[i] for _, _, i in twice],
    }


def test_shuffled_late_and_duplicate_arrival_give_identical_tables(
    conn: psycopg.Connection, blobs: BlobStore
) -> None:
    observations, media = every_example()
    chat = observations[1]
    owned = through(observations[0], "imap_owned")
    edited = copy.deepcopy(observations[-1])
    edited["data"]["parts"][0]["json"]["status"] = "in_transit"
    polled_late = copy.deepcopy(observations[-1])
    polled_late["time"] = polled_late["data"]["times"]["captured"] = "2026-11-18T09:00:00Z"
    items = [*observations, owned, seal(edited), polled_late, quoting_mail(chat["data"]["parts"][0]["text"])]

    def gate(obs: Mapping[str, Any]) -> Verdict:  # refuses one, drops and taints others, by structure
        if obs["data"]["sense"] == "voice":
            return verdict(ok=False, codes=("frame_unfiltered",))
        if obs["subject"] == "<d4e8@lumen-oak.example>":  # the invoice mail: its PDF attachment
            return verdict(drops=("p3",))
        if obs["data"]["sense"] != "mail":
            return verdict()
        second = obs["data"]["segments"][1]
        return verdict(taints={segment_id(obs["id"], second["part"], second["selector"]): "forwarded"})

    base = run(conn, blobs, items, media, gate)
    assert count(conn, "same_capture") == 2 and count(conn, "supersedes_pending") == 0
    for seed in range(3):
        for kind, order in arrivals(items, seed).items():
            assert run(conn, blobs, order, media, gate) == base, (kind, seed)
