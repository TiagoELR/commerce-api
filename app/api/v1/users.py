"""Current user endpoints and API key management."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Request, Response

from app.api.deps import CurrentUser, Uow
from app.models.api_key import ApiKey
from app.models.webhook import WebhookEndpoint
from app.schemas.api_key import (
    ApiKeyCreate,
    ApiKeyCreated,
    ApiKeyRead,
    ApiKeyRotateRequest,
)
from app.schemas.auth import ChangePasswordRequest, DeleteAccountRequest
from app.schemas.common import Message
from app.schemas.user import UserRead, UserUpdate
from app.schemas.webhook import (
    WebhookEndpointCreate,
    WebhookEndpointRead,
    WebhookEndpointUpdate,
    WebhookEndpointWithSecret,
)
from app.services import api_keys as api_key_service
from app.services import auth as auth_service
from app.services import webhooks as webhook_service

router = APIRouter(prefix="/users", tags=["users"])


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _created(record: ApiKey, raw_key: str) -> ApiKeyCreated:
    return ApiKeyCreated(**ApiKeyRead.model_validate(record).model_dump(), key=raw_key)


def _webhook_with_secret(record: WebhookEndpoint, secret: str) -> WebhookEndpointWithSecret:
    return WebhookEndpointWithSecret(
        **WebhookEndpointRead.model_validate(record).model_dump(), secret=secret
    )


@router.get("/me", response_model=UserRead)
async def read_me(user: CurrentUser) -> UserRead:
    return UserRead.model_validate(user)


@router.patch("/me", response_model=UserRead)
async def update_me(payload: UserUpdate, user: CurrentUser, uow: Uow) -> UserRead:
    if payload.full_name is not None:
        user.full_name = payload.full_name.strip()
        await uow.commit()
    return UserRead.model_validate(user)


@router.post("/me/change-password", response_model=Message)
async def change_password(payload: ChangePasswordRequest, user: CurrentUser, uow: Uow) -> Message:
    await auth_service.change_password(uow, user, payload.current_password, payload.new_password)
    return Message(detail="Password changed; please sign in again")


@router.delete("/me", status_code=204)
async def delete_me(
    payload: DeleteAccountRequest,
    request: Request,
    user: CurrentUser,
    uow: Uow,
) -> Response:
    ip = request.client.host if request.client else None
    await auth_service.delete_account(uow, user, payload.password, ip_address=ip)
    return Response(status_code=204)


@router.get("/me/api-keys", response_model=list[ApiKeyRead])
async def list_api_keys(user: CurrentUser, uow: Uow) -> list[ApiKeyRead]:
    rows = await api_key_service.list_api_keys(uow, user)
    return [ApiKeyRead.model_validate(row) for row in rows]


@router.post("/me/api-keys", response_model=ApiKeyCreated, status_code=201)
async def create_api_key(
    payload: ApiKeyCreate, user: CurrentUser, uow: Uow, request: Request
) -> ApiKeyCreated:
    record, raw_key = await api_key_service.create_api_key(
        uow, user, payload, ip_address=_client_ip(request)
    )
    return _created(record, raw_key)


@router.delete("/me/api-keys/{key_id}", status_code=204)
async def revoke_api_key(
    key_id: uuid.UUID, user: CurrentUser, uow: Uow, request: Request
) -> Response:
    await api_key_service.revoke_api_key(uow, user, key_id, ip_address=_client_ip(request))
    return Response(status_code=204)


@router.post("/me/api-keys/{key_id}/rotate", response_model=ApiKeyCreated)
async def rotate_api_key(
    key_id: uuid.UUID,
    user: CurrentUser,
    uow: Uow,
    request: Request,
    payload: ApiKeyRotateRequest | None = None,
) -> ApiKeyCreated:
    record, raw_key = await api_key_service.rotate_api_key(
        uow,
        user,
        key_id,
        expires_at=payload.expires_at if payload else None,
        ip_address=_client_ip(request),
    )
    return _created(record, raw_key)


@router.get("/me/webhook-endpoints", response_model=list[WebhookEndpointRead])
async def list_webhook_endpoints(user: CurrentUser, uow: Uow) -> list[WebhookEndpointRead]:
    rows = await webhook_service.list_webhook_endpoints(uow, user)
    return [WebhookEndpointRead.model_validate(row) for row in rows]


@router.post("/me/webhook-endpoints", response_model=WebhookEndpointWithSecret, status_code=201)
async def create_webhook_endpoint(
    payload: WebhookEndpointCreate,
    user: CurrentUser,
    uow: Uow,
    request: Request,
) -> WebhookEndpointWithSecret:
    record, secret = await webhook_service.create_webhook_endpoint(
        uow, user, payload, ip_address=_client_ip(request)
    )
    return _webhook_with_secret(record, secret)


@router.patch("/me/webhook-endpoints/{endpoint_id}", response_model=WebhookEndpointRead)
async def update_webhook_endpoint(
    endpoint_id: uuid.UUID,
    payload: WebhookEndpointUpdate,
    user: CurrentUser,
    uow: Uow,
    request: Request,
) -> WebhookEndpointRead:
    record = await webhook_service.update_webhook_endpoint(
        uow, user, endpoint_id, payload, ip_address=_client_ip(request)
    )
    return WebhookEndpointRead.model_validate(record)


@router.delete("/me/webhook-endpoints/{endpoint_id}", status_code=204)
async def delete_webhook_endpoint(
    endpoint_id: uuid.UUID,
    user: CurrentUser,
    uow: Uow,
    request: Request,
) -> Response:
    await webhook_service.delete_webhook_endpoint(
        uow, user, endpoint_id, ip_address=_client_ip(request)
    )
    return Response(status_code=204)


@router.post(
    "/me/webhook-endpoints/{endpoint_id}/rotate-secret",
    response_model=WebhookEndpointWithSecret,
)
async def rotate_webhook_secret(
    endpoint_id: uuid.UUID,
    user: CurrentUser,
    uow: Uow,
    request: Request,
) -> WebhookEndpointWithSecret:
    record, secret = await webhook_service.rotate_webhook_secret(
        uow, user, endpoint_id, ip_address=_client_ip(request)
    )
    return _webhook_with_secret(record, secret)
