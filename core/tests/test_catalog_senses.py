"""The catalog's senses and retention classes: what loads, and what a bad entry does to the load."""

from pathlib import Path

import pytest

from pisa.catalog import BUILTIN_ROOT, CatalogError, load
from pisa.catalog.models import CLOUD_ORDER
from tests.catalog_world import edit, make, write

SENSES = {
    "mail", "chat", "calendar", "voice", "photo", "video", "document", "api.courier", "api.bank", "contacts",
    "answer",
}  # fmt: skip


@pytest.fixture
def world(tmp_path: Path) -> Path:
    return make(tmp_path)


def codes(root: Path) -> set[tuple[str, str, str]]:
    try:
        load([root])
    except CatalogError as err:
        return {(p.file, p.path, p.code) for p in err.problems}
    return set()


def test_the_builtin_catalog_carries_the_eleven_senses_and_the_retention_classes() -> None:
    cat = load()
    assert set(cat.senses) == SENSES
    assert set(cat.retention.classes) == {
        "media_short",
        "audio_short",
        "text_30d",
        "structured_matter",
        "owner_statement",
        "owner_confirmed",
    }
    for name, sense in cat.senses.items():
        assert sense.source.sense == name
        assert sense.policy.retention in cat.retention.classes


def test_the_ceilings_are_the_ones_the_spec_names() -> None:
    cloud = {n: s.policy.cloud for n, s in load().senses.items()}
    assert cloud["photo"] == cloud["video"] == "never"
    assert cloud["calendar"] == "codes_only"
    assert cloud["mail"] == cloud["chat"] == cloud["voice"] == "allowed"
    assert {n for n, s in load().senses.items() if s.policy.filter == "required"} == {"photo", "video"}
    assert CLOUD_ORDER == ("never", "codes_only", "consent", "allowed")


def test_the_periods_are_the_owner_s() -> None:
    classes = load().retention.classes
    assert classes["media_short"].raw.days == 7 and classes["audio_short"].raw.days == 7  # type: ignore[union-attr]
    assert classes["text_30d"].raw.days == classes["text_30d"].derived.days == 30  # type: ignore[union-attr]
    assert classes["media_short"].derived.days == 30  # type: ignore[union-attr]
    assert classes["structured_matter"].raw.matter_life_plus_days == 30  # type: ignore[union-attr]
    assert classes["owner_confirmed"].raw.until_erased and classes["owner_confirmed"].graph_only  # type: ignore[union-attr]


def test_the_digest_follows_senses_and_retention(world: Path, tmp_path: Path) -> None:
    before = load([world]).digest
    edit(world, "senses/mail.toml", "# Mail:", "# Mail, in other words:")
    assert load([world]).digest == before  # a comment is not meaning
    edit(world, "senses/mail.toml", 'cloud = "allowed"', 'cloud = "consent"')
    after = load([world]).digest
    assert after.senses != before.senses and after.catalog != before.catalog
    assert after.playbooks == before.playbooks
    edit(world, "retention.toml", "{ days = 7 }", "{ days = 6 }")
    assert load([world]).digest.retention != after.retention


@pytest.mark.parametrize(
    ("rel", "old", "new", "expected"),
    [
        (
            "senses/photo.toml",
            'cloud = "never"',
            'cloud = "allowed"',
            ("senses/photo.toml", "policy.cloud", "cloud_above_ceiling"),
        ),
        (
            "senses/photo.toml",
            'cloud = "never"',
            'cloud = "everything"',
            ("senses/photo.toml", "policy.cloud", "bad_value"),
        ),
        (
            "senses/mail.toml",
            'retention = "text_30d"',
            'retention = "forever"',
            ("senses/mail.toml", "policy.retention", "unknown_retention_class"),
        ),
        (
            "senses/mail.toml",
            'retention = "text_30d"',
            'retention = "owner_confirmed"',
            ("senses/mail.toml", "policy.retention", "graph_only_retention_class"),
        ),
        (
            "senses/photo.toml",
            ', filter = "required"',
            "",
            ("senses/photo.toml", "policy.filter", "missing_filter_rule"),
        ),
        (
            "senses/video.toml",
            'filter = "required"',
            'filter = "none"',
            ("senses/video.toml", "policy.filter", "missing_filter_rule"),
        ),
        (
            "senses/photo.toml",
            'people = "others_removed"',
            'people = "none_possible"',
            ("senses/photo.toml", "policy.people", "filter_needs_people"),
        ),
        (
            "senses/chat.toml",
            'source = { sense = "chat"',
            'source = { sense = "talk"',
            ("senses/chat.toml", "source.sense", "name_not_file"),
        ),
        (
            "senses/chat.toml",
            'proof = "device_signature"',
            'proof = "trust_me"',
            ("senses/chat.toml", "source.proof", "bad_value"),
        ),
        (
            "senses/chat.toml",
            "ids    = { subject",
            'color = "red"\nids    = { subject',
            ("senses/chat.toml", "color", "unknown_key"),
        ),
        (
            "senses/chat.toml",
            'subject = "/turn_id"',
            'subject = "turn id"',
            ("senses/chat.toml", "ids.subject", "bad_name"),
        ),
        (
            "senses/api.courier.toml",
            'strength = "key"',
            'strength = "certain"',
            ("senses/api.courier.toml", "map.2.MapKey.strength", "bad_value"),
        ),
        (
            "senses/api.courier.toml",
            'free_text = ["/note"]',
            'free_text = ["note"]',
            ("senses/api.courier.toml", "text.free_text.0", "bad_name"),
        ),
        (
            "senses/api.courier.toml",
            'records = ["tracking"]',
            "records = []",
            ("senses/api.courier.toml", "source.records", "out_of_range"),
        ),
        (
            "retention.toml",
            'raw = { days = 7 }\nderived = { as_class = "owner_statement" }\nused_by = ["voice',
            'raw = { weeks = 1 }\nderived = { as_class = "owner_statement" }\nused_by = ["voice',
            ("retention.toml", "", "unknown_key"),
        ),
    ],
)
def test_a_bad_entry_fails_the_load(
    world: Path, rel: str, old: str, new: str, expected: tuple[str, str, str]
) -> None:
    edit(world, rel, old, new)
    found = codes(world)
    assert (expected[0], expected[2]) in {(f, c) for f, _, c in found}, found
    if expected[1]:
        assert expected in found, found


def test_an_unknown_file_in_senses_and_a_missing_retention_file_are_refused(world: Path) -> None:
    write(world, "senses/notes.md", "x")
    (world / "retention.toml").unlink()
    found = {(f, c) for f, _, c in codes(world)}
    assert ("senses/notes.md", "unexpected_entry") in found and ("retention.toml", "missing_file") in found


def test_a_second_root_cannot_declare_a_sense_twice(world: Path, tmp_path: Path) -> None:
    extra = tmp_path / "extra"
    write(extra, "senses/mail.toml", (BUILTIN_ROOT / "senses" / "mail.toml").read_text())
    assert any(c == "duplicate_name" for _, _, c in codes_two(world, extra))


def codes_two(a: Path, b: Path) -> set[tuple[str, str, str]]:
    try:
        load([a, b])
    except CatalogError as err:
        return {(p.file, p.path, p.code) for p in err.problems}
    return set()


def test_a_sense_a_second_root_adds_loads_with_no_change_to_core(world: Path, tmp_path: Path) -> None:
    extra = tmp_path / "extra"
    write(
        extra,
        "senses/api.shop.toml",
        'source = { sense = "api.shop", records = ["order"], proof = "source_auth", describe = "code",'
        ' channels = ["api"] }\n'
        'policy = { retention = "structured_matter", cloud = "codes_only", people = "none_possible" }\n'
        'ids = { subject = "/id" }\ntext = { segments = "json.fields" }\n',
    )
    assert "api.shop" in load([world, extra]).senses
