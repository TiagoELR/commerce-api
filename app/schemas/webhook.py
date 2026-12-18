"""Outgoing webhook endpoint request/response schemas."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints, field_validator

from app.models.enums import WebhookEventType
from app.schemas.common import ORMModel

WebhookName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
WebhookUrl = Annotated[str, StringConstraints(strip_whitespace=True, min_length=8, max_length=2048)]


def _sort_unique_events(value: list[WebhookEventType]) -> list[WebhookEventType]:
    return sorted(set(value), key=lambda event: event.value)


class WebhookEndpointCreate(BaseModel):
    name: WebhookName
    url: WebhookUrl
    events: Annotated[list[WebhookEventType], Field(min_length=1)]
    active: bool = True

    @field_validator("events")
    @classmethod
    def _events(cls, value: list[WebhookEventType]) -> list[WebhookEventType]:
        return _sort_unique_events(value)


class WebhookEndpointUpdate(BaseModel):
    name: WebhookName | None = None
    url: WebhookUrl | None = None
    events: Annotated[list[WebhookEventType], Field(min_length=1)] | None = None
    active: bool | None = None

    @field_validator("events")
    @classmethod
    def _events(cls, value: list[WebhookEventType] | None) -> list[WebhookEventType] | None:
        return _sort_unique_events(value) if value is not None else None


class WebhookEndpointRead(ORMModel):
    id: uuid.UUID
    name: str
    url: str
    events: list[WebhookEventType]
    active: bool
    created_at: datetime
    updated_at: datetime


class WebhookEndpointWithSecret(WebhookEndpointRead):
    secret: str = Field(
        description=(
            "HMAC-SHA256 signing secret. Returned only once at creation/secret rotation; "
            "store it securely."
        )
    )
