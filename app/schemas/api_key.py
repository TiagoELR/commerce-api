"""API key request/response schemas."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import AwareDatetime, BaseModel, Field, StringConstraints, field_validator

from app.models.enums import ApiScope
from app.schemas.common import ORMModel

ApiKeyName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class ApiKeyCreate(BaseModel):
    name: ApiKeyName
    scopes: Annotated[list[ApiScope], Field(min_length=1)]
    expires_at: AwareDatetime | None = None

    @field_validator("scopes")
    @classmethod
    def _sort_unique_scopes(cls, value: list[ApiScope]) -> list[ApiScope]:
        return sorted(set(value), key=lambda scope: scope.value)


class ApiKeyRotateRequest(BaseModel):
    expires_at: AwareDatetime | None = None


class ApiKeyRead(ORMModel):
    id: uuid.UUID
    name: str
    prefix: str
    scopes: list[ApiScope]
    expires_at: datetime
    revoked_at: datetime | None
    revoked_reason: str | None
    last_used_at: datetime | None
    created_at: datetime


class ApiKeyCreated(ApiKeyRead):
    key: str = Field(
        description=(
            "Full API key. Returned only once at creation/rotation; "
            "store it securely because only its hash is persisted."
        )
    )
