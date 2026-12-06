"""Request models for the post-suspension waitlist and boarding flow."""

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class WaitlistRegistration(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="allow")

    utterance: str = Field(min_length=2, max_length=200)
    service_day: date | None = None
    context_scope: Literal["bay", "island"] | None = None
    departure: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_-]{1,15}$")
    arrival: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_-]{1,15}$")
    # Optional structured overrides; the 原话 is parsed when these are absent.
    people: int | None = Field(default=None, ge=1, le=200)
    bicycles: int | None = Field(default=None, ge=0, le=200)
    cars: int | None = Field(default=None, ge=0, le=200)


class RecommendRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="allow")

    sailing_code: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_-]{1,20}$")
    departure: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_-]{1,15}$")
    arrival: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_-]{1,15}$")
    service_day: date | None = None
    group_ids: list[int] | None = Field(default=None, max_length=200)
    policy: Literal["priority", "max_people", "fifo"] = "priority"


class ConfirmRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="allow")

    sailing_code: str = Field(pattern=r"^[A-Z][A-Z0-9_-]{1,20}$")
    group_ids: list[int] | None = Field(default=None, min_length=1, max_length=200)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=120)


class SingleGroupConfirm(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="allow")

    sailing_code: str = Field(pattern=r"^[A-Z][A-Z0-9_-]{1,20}$")
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=120)


class SailingConfirmRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="allow")

    group_ids: list[int] | None = Field(default=None, min_length=1, max_length=200)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=120)
