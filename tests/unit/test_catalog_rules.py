"""Catalog rules that need no database: slug and price validation, key parsing, search input."""

import re

import pytest
from pydantic import ValidationError

from app.errors import AppError
from app.pagination import encode_cursor
from app.repositories.catalog import like_escape
from app.schemas.catalog import SLUG_PATTERN, CategoryCreate, ImageCreate, PriceCreate, ProductCreate, ProductUpdate
from app.services.catalog import _decode, normalize_license_keys, normalize_query, parse_license_keys_csv


@pytest.mark.parametrize("slug", ["a", "tidy-desk", "v2", "line-icons-2000", "x" * 100])
def test_valid_slugs(slug: str) -> None:
    assert ProductCreate(slug=slug, name="X").slug == slug


@pytest.mark.parametrize(
    "slug",
    ["", "Tidy-Desk", "tidy desk", "-tidy", "tidy-", "tidy--desk", "tidy_desk", "tidy.desk", "café", "x" * 101],
)
def test_invalid_slugs_are_rejected(slug: str) -> None:
    with pytest.raises(ValidationError):
        ProductCreate(slug=slug, name="X")
    with pytest.raises(ValidationError):
        CategoryCreate(slug=slug, name="X")


def test_slug_pattern_matches_the_database_check() -> None:
    # The migration's CHECK uses the same regex; keep them in step.
    assert SLUG_PATTERN == "^[a-z0-9]+(-[a-z0-9]+)*$"
    assert re.fullmatch(SLUG_PATTERN, "ok-slug-1")


def test_product_name_is_trimmed_and_required() -> None:
    assert ProductCreate(slug="a", name="  Tidy  ").name == "Tidy"
    with pytest.raises(ValidationError):
        ProductCreate(slug="a", name="   ")


def test_download_url_must_be_http() -> None:
    assert ProductCreate(slug="a", name="A", download_url="https://x.example/f").download_url == "https://x.example/f"
    with pytest.raises(ValidationError):
        ProductCreate(slug="a", name="A", download_url="javascript:alert(1)")
    with pytest.raises(ValidationError):
        ImageCreate(url="ftp://example.com/a.png")


def test_product_update_tracks_sent_fields_and_rejects_null_required() -> None:
    update = ProductUpdate.model_validate({"category_id": None})
    assert update.model_dump(exclude_unset=True) == {"category_id": None}
    with pytest.raises(ValidationError):
        ProductUpdate.model_validate({"name": None})
    with pytest.raises(ValidationError):
        ProductUpdate.model_validate({"status": "deleted"})


def test_one_time_price() -> None:
    p = PriceCreate(amount_cents=4900, kind="one_time")
    assert (p.interval, p.interval_count, p.trial_days, p.currency) == (None, 1, 0, "USD")


def test_recurring_price_with_trial() -> None:
    p = PriceCreate(amount_cents=900, kind="recurring", interval="month", trial_days=14)
    assert p.trial_days == 14


@pytest.mark.parametrize(
    "body",
    [
        {"amount_cents": 100, "kind": "recurring"},  # recurring needs an interval
        {"amount_cents": 100, "kind": "one_time", "interval": "month"},
        {"amount_cents": 100, "kind": "one_time", "trial_days": 7},
        {"amount_cents": 100, "kind": "one_time", "interval_count": 2},
        {"amount_cents": -1, "kind": "one_time"},
        {"amount_cents": 100, "kind": "one_time", "currency": "EUR"},
        {"amount_cents": 100, "kind": "recurring", "interval": "week"},
        {"amount_cents": 100, "kind": "recurring", "interval": "month", "trial_days": -1},
    ],
)
def test_invalid_prices(body: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        PriceCreate.model_validate(body)


def test_price_amount_must_be_integer_cents() -> None:
    with pytest.raises(ValidationError):
        PriceCreate.model_validate({"amount_cents": 49.99, "kind": "one_time"})
    # Strict: not even an integral float or a numeric string gets coerced into money.
    for value in (4900.0, "4900", True):
        with pytest.raises(ValidationError):
            PriceCreate.model_validate({"amount_cents": value, "kind": "one_time"})
    assert PriceCreate.model_validate_json('{"amount_cents": 4900, "kind": "one_time"}').amount_cents == 4900


def test_csv_parsing_takes_first_column_and_skips_header_and_blanks() -> None:
    body = "﻿key,note\nAAA-111,first\n\nBBB-222\n  CCC-333  ,x\n"
    assert parse_license_keys_csv(body) == ["AAA-111", "", "BBB-222", "CCC-333"]


def test_csv_without_header_keeps_first_row() -> None:
    assert parse_license_keys_csv("AAA\nBBB") == ["AAA", "BBB"]


def test_csv_handles_crlf_and_quotes() -> None:
    assert parse_license_keys_csv('license_key\r\n"AAA-1"\r\nBBB-2\r\n') == ["AAA-1", "BBB-2"]


@pytest.mark.parametrize("body", ["A" * 200_000, "short\n" + "B" * 131_073 + "\n"])
def test_csv_with_oversized_field_is_a_clean_422(body: str) -> None:
    with pytest.raises(AppError) as exc:
        parse_license_keys_csv(body)
    assert (exc.value.code, exc.value.status, exc.value.field) == ("invalid_request", 422, "keys")


def test_normalize_dedupes_in_order_and_counts_received() -> None:
    received, unique = normalize_license_keys(["B", " A ", "", "B", "C", "A"])
    assert received == 5
    assert unique == ["B", "A", "C"]


@pytest.mark.parametrize("bad", ["has space", "tab\there", "ctrl\x00", "x" * 201])
def test_normalize_rejects_bad_keys(bad: str) -> None:
    with pytest.raises(AppError) as exc:
        normalize_license_keys(["GOOD", bad])
    assert exc.value.code == "invalid_license_key"


def test_normalize_caps_batch_size() -> None:
    with pytest.raises(AppError) as exc:
        normalize_license_keys([f"K{i}" for i in range(10_001)])
    assert exc.value.code == "too_many_keys"


def test_normalize_query() -> None:
    assert normalize_query(None) is None
    assert normalize_query("   ") is None
    assert normalize_query("  photo   shop ") == "photo shop"
    with pytest.raises(AppError):
        normalize_query("x" * 101)


def test_like_escape_neutralises_wildcards() -> None:
    assert like_escape("100%_off\\") == "100\\%\\_off\\\\"


def test_cursor_must_match_the_sort() -> None:
    assert _decode(encode_cursor("Name", 3), "name") == ["Name", 3]
    assert _decode(None, "name") is None
    for bad, sort in [
        (encode_cursor(3), "name"),
        (encode_cursor("a", "b"), "name"),
        (encode_cursor(True), "newest"),
        (encode_cursor("x"), "newest"),
        ("not-base64!!", "rank"),
    ]:
        with pytest.raises(AppError) as exc:
            _decode(bad, sort)
        assert exc.value.code == "invalid_cursor"
