"""Shared response shapes. Money always travels as integer cents plus a currency."""

from pydantic import BaseModel


class Page[T](BaseModel):
    items: list[T]
    next_cursor: str | None = None


class ErrorDetail(BaseModel):
    code: str
    message: str
    field: str | None = None


class ErrorResponse(BaseModel):
    error: ErrorDetail


class Address(BaseModel):
    line1: str = ""
    line2: str = ""
    city: str = ""
    region: str = ""  # state
    postal_code: str = ""
    country: str = "US"
