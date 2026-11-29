"""Redeem code format: generation, Crockford normalization, CSV cell escaping."""

import re

import pytest

from app.services.redemptions import ALPHABET, _cell, format_code, generate_code, normalize_code

CODE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{4}(-[0-9A-HJKMNP-TV-Z]{4}){3}$")


def test_alphabet_is_crockford() -> None:
    assert len(ALPHABET) == 32 and len(set(ALPHABET)) == 32
    assert not set("ILOU") & set(ALPHABET)


def test_generated_codes_are_grouped_crockford() -> None:
    codes = {generate_code() for _ in range(2000)}
    assert len(codes) == 2000  # 80 bits: no collisions in practice
    assert all(CODE.match(c) for c in codes)


def test_generated_codes_use_the_whole_alphabet() -> None:
    seen = set("".join(generate_code() for _ in range(500)).replace("-", ""))
    assert seen == set(ALPHABET)


def test_format_code() -> None:
    assert format_code("ABCDEFGHJKMNPQRS") == "ABCD-EFGH-JKMN-PQRS"


@pytest.mark.parametrize(
    "typed",
    [
        "ABCD-EFGH-JKMN-PQRS",
        "abcd-efgh-jkmn-pqrs",
        "abcdefghjkmnpqrs",
        " ABCD EFGH JKMN PQRS ",
        "AB-CD-EF-GH-JK-MN-PQ-RS",
    ],
)
def test_normalize_accepts_case_spaces_and_dashes(typed: str) -> None:
    assert normalize_code(typed) == "ABCD-EFGH-JKMN-PQRS"


def test_normalize_reads_confusable_letters_as_digits() -> None:
    assert normalize_code("OOOO-IIII-LLLL-oil0") == "0000-1111-1111-0110"


@pytest.mark.parametrize(
    "typed", ["", "ABCD-EFGH-JKMN", "ABCD-EFGH-JKMN-PQRSX", "ABCD-EFGH-JKMN-PQRU", "ABCD-EFGH-JKMN-PQ!S"]
)
def test_normalize_rejects_what_cant_be_a_code(typed: str) -> None:
    assert normalize_code(typed) is None


@pytest.mark.parametrize(
    ("value", "cell"),
    [
        ("=HYPERLINK(1)", "'=HYPERLINK(1)"),
        ("+1", "'+1"),
        ("-1", "'-1"),
        ("@cmd", "'@cmd"),
        ("plain@example.com", "plain@example.com"),
        (None, ""),
        (42, "42"),
    ],
)
def test_csv_cells_neutralize_formulas(value: object, cell: str) -> None:
    assert _cell(value) == cell
