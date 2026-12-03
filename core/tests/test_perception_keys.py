"""The key-facet guard: each validator on published vectors, each structural rule, and purity."""

import inspect
from pathlib import Path

import pytest

from pisa.perception.tools import keys, words
from pisa.perception.tools.keys import KeyRules, KeysError, check_key, validated
from pisa.perception.tools.plan import Shown

RULES = keys.load()


def shown_for(text: str) -> Shown:
    return Shown(local=True, author="counterpart", origin="new", trust="outside", words=words.split(text))


def ptr(a: str | None = None, b: str | None = None, segment: str = "s1") -> dict[str, str]:
    out = {"segment": segment}
    if a:
        out["from"] = f"{segment}.{a}"
    if b:
        out["to"] = f"{segment}.{b}"
    return out


# -- validators on published vectors (GS1 General Specifications, ISO 13616 registry, ISO 8601) --


@pytest.mark.parametrize(
    "value",
    ["96385074", "036000291452", "4006381333931", "9780306406157", "10012345678902", "00012345600012"],
)
def test_gs1_accepts_valid_gtins(value: str) -> None:
    assert keys.gs1(value)


@pytest.mark.parametrize(
    "value",
    ["96385075", "036000291453", "4006381333932", "400638133393", "40063813339311", "40063813339a1", ""],
)
def test_gs1_refuses_a_wrong_check_digit_length_or_character(value: str) -> None:
    assert not keys.gs1(value)


@pytest.mark.parametrize(
    "value",
    [
        "GB82WEST12345698765432",
        "DE89370400440532013000",
        "FR1420041010050500013M02606",
        "NL91ABNA0417164300",
        "CH9300762011623852957",
    ],
)
def test_iban_accepts_registry_examples(value: str) -> None:
    assert keys.iban(value)


@pytest.mark.parametrize(
    "value",
    [
        "GB82WEST12345698765433",  # a wrong digit
        "GB83WEST12345698765432",  # wrong check digits
        "gb82west12345698765432",  # never repaired: lower case
        "GB82 WEST 1234 5698 7654 32",  # print format
        "GB00WEST12345698765432",
        "GB99WEST12345698765432",
        "DE8937040044",  # too short
        "",
    ],
)
def test_iban_refuses(value: str) -> None:
    assert not keys.iban(value)


@pytest.mark.parametrize("value", ["2024-02-29", "20240229", "2000-02-29", "1999-12-31", "0001-01-01"])
def test_iso_date_accepts_real_calendar_dates(value: str) -> None:
    assert keys.iso_date(value)


@pytest.mark.parametrize(
    "value",
    [
        "2023-02-29",
        "1900-02-29",
        "2024-13-01",
        "2024-00-10",
        "2024-04-31",
        "2024-0229",
        "202402-29",
        "0000-01-01",
        "24-02-29",
        "2024-2-9",
        "2024/02/29",
        "",
    ],
)
def test_iso_date_refuses(value: str) -> None:
    assert not keys.iso_date(value)


# -- the rules file ----


def test_the_shipped_rules_and_their_own_digest() -> None:
    assert RULES.validator("gtin", None) == "gs1" and RULES.validator("iban", "any") == "iban"
    assert RULES.validator("tracking_number", None) is None
    assert validated("gtin", None, RULES) and not validated("order_number", None, RULES)
    assert len(RULES.digest) == 64 and keys.load().digest == RULES.digest


def test_an_issuer_rule_wins_over_the_facet_rule(tmp_path: Path) -> None:
    path = tmp_path / "keys.toml"
    path.write_text(
        '[[rule]]\nfacet="x"\nvalidator="gs1"\n[[rule]]\nfacet="x"\nissuer="a"\nvalidator="iso_date"\n',
        encoding="utf-8",
    )
    rules = keys.load(path)
    assert rules.validator("x", "a") == "iso_date" and rules.validator("x", "b") == "gs1"
    assert rules.validator("x", None) == "gs1"
    assert rules.digest != RULES.digest


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ('[[rule]]\nfacet="x"\nvalidator="nope"\n', "unknown_validator"),
        ('[[rule]]\nfacet="x"\nvalidator="gs1"\n[[rule]]\nfacet="x"\nvalidator="iban"\n', "duplicate_rule"),
        ('[[rule]]\nfacet="x"\nvalidator="gs1"\nextra=1\n', "rule_shape"),
        ('[[rule]]\nfacet="x"\n', "rule_shape"),
        ("other = 1\n", "unknown_key"),
        ("[[rule\n", "toml_syntax"),
    ],
)
def test_a_bad_rules_file_is_refused_with_a_code(tmp_path: Path, body: str, code: str) -> None:
    path = tmp_path / "keys.toml"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(KeysError, match=code):
        keys.load(path)


# -- the structural rules ----


def run(
    text: str, pointer: dict[str, str], facet: str = "order_number", rules: KeyRules = RULES
) -> str | None:
    return check_key(shown_for(text), pointer, facet, None, rules, text=text)


def test_a_clean_run_of_several_words_is_one_key() -> None:
    text = "Your order KN-37710 is confirmed."
    # words: Your order KN - 37710 is confirmed .
    assert run(text, ptr("1.3", "1.5")) is None


def test_a_span_with_whitespace_inside_is_refused() -> None:
    text = "Your order KN 37710 is confirmed."
    assert run(text, ptr("1.3", "1.4")) == "key_whitespace"


def test_a_span_across_two_sentences_is_refused() -> None:
    text = "Order KN-1. Total 20 EUR."
    assert run(text, ptr("1.3", "2.1")) == "key_span_sentences"


def test_a_span_with_no_letter_or_digit_is_refused() -> None:
    text = "Order ---- shipped."
    assert run(text, ptr("1.2", "1.2")) == "key_no_alnum"


def test_a_pointer_to_unshown_words_is_unresolved() -> None:
    assert run("Order KN-1.", ptr("1.2", "1.9")) == "key_span_unresolved"
    assert check_key(Shown(True, "a", "new", "outside"), ptr("1.1", "1.2"), "x", None, RULES, text="a b") == (
        "key_span_unresolved"
    )


def test_a_whole_field_segment_is_one_span() -> None:
    value = "ZX-1100-300"
    field = Shown(local=True, author="counterpart", origin="structured", trust="outside")
    assert check_key(field, {"segment": "s2"}, "tracking_number", None, RULES, text=value) is None
    assert (
        check_key(field, {"segment": "s2"}, "tracking_number", None, RULES, text="ZX 1100")
        == "key_whitespace"
    )


def test_a_whole_segment_of_two_sentences_is_not_one_span() -> None:
    text = "Order KN-1. Thanks."
    assert run(text, {"segment": "s1"}) == "key_span_sentences"


def test_a_whole_segment_with_whitespace_is_refused() -> None:
    assert run("KN 1", {"segment": "s1"}) == "key_whitespace"


def test_the_text_is_required() -> None:
    text = "Order KN-1."
    assert check_key(shown_for(text), ptr("1.2", "1.4"), "order_number", None, RULES) == "key_text_missing"


# -- the standard check, on the span ----


def test_a_gtin_span_must_pass_gs1_and_is_never_repaired() -> None:
    good, bad = "Code 4006381333931 here.", "Code 4006381333932 here."
    assert run(good, ptr("1.2", "1.2"), "gtin") is None
    assert run(bad, ptr("1.2", "1.2"), "gtin") == "key_invalid"
    assert run(bad, ptr("1.2", "1.2"), "order_number") is None  # no validator for that facet


def test_an_iban_span_must_pass_the_mod_97() -> None:
    assert run("IBAN DE89370400440532013000 ok", ptr("1.2", "1.2"), "iban") is None
    assert run("IBAN DE89370400440532013001 ok", ptr("1.2", "1.2"), "iban") == "key_invalid"
    # the print format has spaces: it is several words, never one key
    assert run("IBAN DE89 3704 0044 0532 0130 00 ok", ptr("1.2", "1.7"), "iban") == "key_whitespace"


def test_a_key_without_a_validator_passes_the_structure_and_is_not_validated() -> None:
    assert run("Parcel ZX-1100-300 now", ptr("1.2", "1.4"), "tracking_number") is None
    assert not validated("tracking_number", "any", RULES)
    assert not keys.verified(
        shown_for("Parcel ZX-1100-300 now"),
        ptr("1.2", "1.4"),
        "tracking_number",
        None,
        RULES,
        text="Parcel ZX-1100-300 now",
    )
    text = "Code 4006381333931 here."
    assert keys.verified(shown_for(text), ptr("1.2", "1.2"), "gtin", None, RULES, text=text)


# -- purity ----


def test_the_guard_is_pure_and_holds_no_word_list() -> None:
    text = "Code 4006381333931 here."
    shown = shown_for(text)
    first = check_key(shown, ptr("1.2", "1.2"), "gtin", None, RULES, text=text)
    assert first == check_key(shown, ptr("1.2", "1.2"), "gtin", None, RULES, text=text)
    source = inspect.getsource(keys)
    for banned in ("import os", "import time", "datetime", "random", "psycopg", "open("):
        assert banned not in source.split('"""', 2)[2]
    assert "frozenset" not in source and "_WORDS" not in source
