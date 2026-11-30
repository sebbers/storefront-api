"""Ops probe shapes."""

from typing import Literal

from pydantic import BaseModel, Field


class ReadyOut(BaseModel):
    status: Literal["ready", "migrations_pending", "database_unavailable"]
    current: str | None = Field(description="The database's migration revision (null if it couldn't be read)")
    expected: str | None = Field(description="The migration head this code needs")
