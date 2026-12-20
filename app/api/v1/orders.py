"""Customer order endpoints with idempotent checkout."""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Header
from fastapi.responses import JSONResponse

from app.api.deps import Uow, require_scope
from app.core.config import get_settings
from app.core.errors import AppError, ConflictError, NotFoundError
from app.core.metrics import CHECKOUT_ATTEMPTS
from app.core.pagination import PageParams, page_params
from app.core.rate_limit import api_key_limiter, checkout_limiter
from app.db.uow import UnitOfWork
from app.models.enums import ApiScope
from app.models.idempotency import IdempotencyKey
from app.models.user import User
from app.schemas.common import Page
from app.schemas.order import OrderCreate, OrderCreated, OrderRead
from app.services import orders as order_service

router = APIRouter(prefix="/orders", tags=["orders"], dependencies=[Depends(api_key_limiter)])


def _hash_payload(payload: OrderCreate) -> str:
    return hashlib.sha256(payload.model_dump_json().encode("utf-8")).hexdigest()


def _in_progress() -> ConflictError:
    return ConflictError(
        "IDEMPOTENCY_REQUEST_IN_PROGRESS",
        "A request with this key is in progress",
    )


async def _claim_or_replay(
    uow: UnitOfWork,
    *,
    user_id: uuid.UUID,
    key: str,
    request_hash: str,
) -> tuple[IdempotencyKey | None, JSONResponse | None]:
    stale_before = datetime.now(UTC) - timedelta(
        seconds=get_settings().idempotency_in_progress_timeout_seconds
    )
    for _ in range(2):
        existing = await uow.idempotency.get_by_key(user_id, key)
        if existing is not None:
            if existing.request_hash != request_hash:
                raise ConflictError(
                    "IDEMPOTENCY_KEY_REUSED",
                    "This Idempotency-Key was used with a different payload",
                )
            if existing.response_body is not None:
                return None, _replay(existing, request_hash)
            created_at = existing.created_at
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=UTC)
            if created_at >= stale_before:
                raise _in_progress()
            # Conditional delete: only an unfinished claim past the timeout can
            # be reclaimed, never a completed response or a fresh in-flight one.
            reclaimed = await uow.idempotency.delete_stale_claim(
                user_id=user_id,
                key=key,
                older_than=stale_before,
            )
            if not reclaimed:
                raise _in_progress()
        if await uow.idempotency.add_if_absent(
            user_id=user_id,
            key=key,
            request_hash=request_hash,
        ):
            record = await uow.idempotency.get_by_key(user_id, key)
            if record is None:  # pragma: no cover - defensive
                raise RuntimeError("Idempotency key vanished after claim")
            return record, None
        # Lost the claim race; loop re-reads once to replay a completed response.
    existing = await uow.idempotency.get_by_key(user_id, key)
    if existing is None:  # pragma: no cover - defensive
        raise _in_progress()
    return None, _replay(existing, request_hash)


@router.post(
    "",
    response_model=OrderCreated,
    status_code=201,
    dependencies=[Depends(checkout_limiter)],
)
async def create_order(
    payload: OrderCreate,
    user: Annotated[User, Depends(require_scope(ApiScope.ORDERS_WRITE))],
    uow: Uow,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=120)] = None,
) -> OrderCreated | JSONResponse:
    normalized_key = idempotency_key.strip() if idempotency_key else None
    record: IdempotencyKey | None = None
    if normalized_key:
        record, replay = await _claim_or_replay(
            uow,
            user_id=user.id,
            key=normalized_key,
            request_hash=_hash_payload(payload),
        )
        if replay is not None:
            return replay

    try:
        order, client_secret = await order_service.create_order(
            uow,
            user,
            payload,
            idempotency_record=record,
        )
    except AppError as exc:
        CHECKOUT_ATTEMPTS.labels(result=exc.code.lower()).inc()
        raise
    CHECKOUT_ATTEMPTS.labels(result="success").inc()
    result = OrderCreated.model_validate(order)
    result.payment_client_secret = client_secret
    return result


def _replay(record: IdempotencyKey, request_hash: str) -> JSONResponse:
    if record.request_hash != request_hash:
        raise ConflictError(
            "IDEMPOTENCY_KEY_REUSED",
            "This Idempotency-Key was used with a different payload",
        )
    if record.response_body is None:
        raise _in_progress()
    return JSONResponse(content=record.response_body, status_code=record.response_status or 201)


@router.get("", response_model=Page[OrderRead])
async def list_orders(
    user: Annotated[User, Depends(require_scope(ApiScope.ORDERS_READ))],
    uow: Uow,
    pagination: Annotated[PageParams, Depends(page_params)],
) -> Page[OrderRead]:
    rows, total = await uow.orders.list_for_user(
        user.id, limit=pagination.limit, offset=pagination.offset
    )
    return Page(
        items=[OrderRead.model_validate(row) for row in rows],
        total=total,
        limit=pagination.limit,
        offset=pagination.offset,
    )


@router.get("/{order_id}", response_model=OrderRead)
async def get_order(
    order_id: uuid.UUID,
    user: Annotated[User, Depends(require_scope(ApiScope.ORDERS_READ))],
    uow: Uow,
) -> OrderRead:
    order = await uow.orders.get_for_user(order_id, user.id)
    if order is None:
        raise NotFoundError("ORDER_NOT_FOUND", "Order not found")
    return OrderRead.model_validate(order)


@router.post("/{order_id}/cancel", response_model=OrderRead)
async def cancel_order(
    order_id: uuid.UUID,
    user: Annotated[User, Depends(require_scope(ApiScope.ORDERS_WRITE))],
    uow: Uow,
) -> OrderRead:
    order = await order_service.cancel_order(uow, user, order_id)
    return OrderRead.model_validate(order)
