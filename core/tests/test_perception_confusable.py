"""Look-alike domains (A1's rulings 4 and 6): the bundled Public Suffix List and its organizational domain
(`pisa.perception.domains`), the UTS #39 skeleton over Unicode's `confusables.txt` and the edit-distance rule
(`pisa.perception.confusable`), and who imitates whom among the party domains known (`store.party.Known`).
Pure: no database."""

import hashlib
import re
from datetime import UTC, datetime, timedelta
from uuid import UUID

from pisa.perception import confusable, domains
from pisa.perception.store import party

DATA = domains.DATA
SHOP = "lumen-oak.example"
T0 = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)


def _pinned(file: str) -> tuple[str, str]:
    """(the version words, the SHA-256) `data/README.md` pins for a bundled file."""
    row = next(
        x
        for x in (DATA / "README.md").read_text(encoding="utf-8").splitlines()
        if x.startswith(f"| `{file}`")
    )
    version = row.split("|")[3]
    digest = re.search(r"SHA-256 `([0-9a-f]{64})`", row)
    assert digest is not None
    return version, digest.group(1)


def test_the_bundled_files_are_the_pinned_versions_with_their_licences_beside_them() -> None:
    for file, marks in (
        (
            "public_suffix_list.dat",
            ("// VERSION: 2026-12-01_05-58-15_UTC", "// COMMIT: 72bb6bca9c33c4e9f153402f7a0319d8a4fbc7a5"),
        ),
        ("confusables.txt", ("# Version: 18.0.0", "# Date: 2026-08-06, 01:05:35 GMT")),
    ):
        raw = (DATA / file).read_bytes()
        version, digest = _pinned(file)
        assert hashlib.sha256(raw).hexdigest() == digest, file
        head = raw[:2000].decode("utf-8", errors="ignore")
        for mark in marks:
            assert mark in head and mark.split(": ", 1)[1] in version, (file, mark)
    mpl = (DATA / "LICENSE-MPL-2.0.txt").read_text(encoding="utf-8")
    assert mpl.startswith("Mozilla Public License Version 2.0")
    unicode_licence = (DATA / "LICENSE-Unicode-v3.txt").read_text(encoding="utf-8")
    assert unicode_licence.startswith("UNICODE LICENSE V3")
    # the list keeps its MPL notice (Exhibit A) and carries no "Incompatible With Secondary Licenses" one
    psl = (DATA / "public_suffix_list.dat").read_text(encoding="utf-8")
    assert "Mozilla Public" in psl[:300] and "Incompatible With Secondary Licenses" not in psl


def test_the_registrable_domain_follows_the_list_s_own_algorithm() -> None:
    cases = {
        "example.com": "example.com",
        "a.b.example.com": "example.com",
        "com": None,
        "example.uk.com": "example.uk.com",  # a private rule
        "c.kobe.jp": None,  # a wildcard: *.kobe.jp
        "b.c.kobe.jp": "b.c.kobe.jp",
        "www.city.kobe.jp": "city.kobe.jp",  # an exception: !city.kobe.jp
        "test.ck": None,
        "www.www.ck": "www.ck",
        "x.netlify.app": "x.netlify.app",  # the private section is read: a platform's sites are their owners'
        "netlify.app": None,
        "shishi.公司.cn": "shishi.xn--55qx5d.cn",  # a Unicode rule matches in its A-label form
        "xn--85x722f.xn--55qx5d.cn": "xn--85x722f.xn--55qx5d.cn",
        SHOP: SHOP,  # a name no rule lists: the rule "*" (its last label is the suffix)
        f"orders@mail.{SHOP.upper()}.": SHOP,  # an address, upper case, a trailing dot
        "": None,
        "a..b": None,
    }
    for name, want in cases.items():
        assert domains.registrable(name) == want, name
    assert domains.same_organization(f"mail.{SHOP}", f"news.{SHOP}")
    assert not domains.same_organization("a.netlify.app", "b.netlify.app")
    assert not domains.same_organization("com", "com")  # a public suffix is no organization


def test_the_skeleton_maps_each_character_to_its_prototype() -> None:
    assert confusable.skeleton("0") == "O" and confusable.skeleton("1") == "l"  # DIGIT ZERO, DIGIT ONE
    assert confusable.skeleton("m") == "rn"  # LATIN SMALL LETTER M -> R, N
    assert confusable.skeleton("\u043e") == "o"  # CYRILLIC SMALL LETTER O
    assert confusable.skeleton("paypal") == confusable.skeleton(
        "paypa\u04cf"
    )  # CYRILLIC SMALL LETTER PALOCHKA
    assert confusable.parse("0030 ;\t004F ;\tMA\t# ( 0 → O )\n# a comment\n") == {"0": "O"}


def test_a_look_alike_is_one_skeleton_or_one_edit_away_and_never_one_organization() -> None:
    lookalikes = (
        "lumen-0ak.example",  # DIGIT ZERO: one skeleton
        "lumen-\u043eak.example",  # CYRILLIC SMALL LETTER O: one skeleton
        "xn--lumen-ak-sbh.example",  # the same, as the A-label a header carries
        "lumenoak.example",  # one deletion
        "lumne-oak.example",  # one swap of neighbours
        "lumen-oak.test",  # the same name under another suffix
        "lurnen-oak.example",  # r, n for m: one skeleton
    )
    for other in lookalikes:
        assert confusable.lookalike(SHOP, other), other
        assert confusable.lookalike(other, SHOP), other
    for other in (
        f"mail.{SHOP}",  # one organization
        "lumen-oak-store.example",  # another shop with a longer name: far more than one edit
        "pacco-rapido.example",
    ):
        assert not confusable.lookalike(SHOP, other), other
    # below MIN_LENGTH one edit is no look-alike, a skeleton still is
    assert not confusable.lookalike("ikea.example", "idea.example")
    assert confusable.lookalike("mail.example", "rnail.example")  # r, n for m: one skeleton
    assert confusable.MAX_DISTANCE == 1 and confusable.MIN_LENGTH == 5


def w(hours: float, level: int, n: int) -> party.Witness:
    return party.Witness(T0 + timedelta(hours=hours), level, bytes([n]) * 32, UUID(int=n), UUID(int=100 + n))


def test_the_later_or_weaker_of_two_confusable_domains_is_the_look_alike() -> None:
    k = party.Known()
    k.add(SHOP, w(0, party.FIRST_CONTACT, 1))
    # a confusable domain seen later, as weakly: it imitates the shop; the shop imitates nothing
    hit = k.imitated("orders@lumenoak.example", T0 + timedelta(hours=1), party.FIRST_CONTACT, bytes([2]) * 32)
    assert hit is not None and hit[0] == SHOP and hit[1].facet == UUID(int=1)
    assert k.imitated(f"orders@{SHOP}", T0 + timedelta(hours=2), party.FIRST_CONTACT) is None
    # seen earlier than the shop: the shop is then the look-alike ...
    assert k.imitated("orders@lumenoak.example", T0 - timedelta(hours=1), party.FIRST_CONTACT) is None
    # ... unless it is known more strongly: the user's own mail to the shop outranks any first contact
    k.add("lumenoak.example", w(-1, party.FIRST_CONTACT, 3))
    k.add(SHOP, w(5, party.RECIPIENT_LEVEL, 4))
    assert k.imitated(SHOP, None, party.FIRST_CONTACT) is None
    hit = k.imitated("lumenoak.example", None, party.FIRST_CONTACT)
    assert hit is not None and hit[0] == SHOP
    # one instant, one strength: each imitates the other (fail closed)
    tie = party.Known()
    tie.add(SHOP, w(0, party.FIRST_CONTACT, 1))
    tie.add("lumen-0ak.example", w(0, party.FIRST_CONTACT, 2))
    assert tie.imitated(SHOP, None, party.FIRST_CONTACT) is not None
    assert tie.imitated("lumen-0ak.example", None, party.FIRST_CONTACT) is not None


def test_the_user_s_word_and_the_catalog_are_imitated_by_nothing_they_state() -> None:
    k = party.Known()
    k.add("pacco-rapido.example", party.Witness(None))  # the catalog's carrier: known before everything
    hit = k.imitated("tracking@pacco-rapid0.example", T0, party.FIRST_CONTACT)
    assert hit is not None and hit[0] == "pacco-rapido.example" and hit[1].facet is None
    k.add("pacco-rapid0.example", w(1, party.WORD, 5))  # the user said yes to it
    assert k.imitated("tracking@pacco-rapid0.example", T0, party.FIRST_CONTACT) is None
    # what a mail says of itself is never known before that mail
    one = party.Known()
    one.add(SHOP, w(0, party.FIRST_CONTACT, 7))
    assert (
        one.imitated("lumenoak.example", T0 + timedelta(hours=1), party.FIRST_CONTACT, bytes([7]) * 32)
        is None
    )
