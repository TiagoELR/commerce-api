"""Customer order endpoints with idempotent checkout."""

from __future__ import annotations

import hashlib
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header
from fastapi.responses import JSONResponse

from app.api.deps import Uow, require_scope
from app.core.errors import AppError, ConflictError, NotFoundError
from app.core.metrics import CHECKOUT_ATTEMPTS
from app.core.pagination import PageParams, page_params
from app.core.rate_limit import api_key_limiter, checkout_limiter
from app.models.enums import ApiScope
from app.models.idempotency import IdempotencyKey
from app.models.user import User
from app.schemas.common import Page
from app.schemas.order import OrderCreate, OrderCreated, OrderRead
from app.services import orders as order_service

router = APIRouter(prefix="/orders", tags=["orders"], dependencies=[Depends(api_key_limiter)])


def _hash_payload(payload: OrderCreate) -> str:
    return hashlib.sha256(payload.model_dump_json().encode("utf-8")).hexdigest()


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
    record: IdempotencyKey | None = None
    if idempotency_key:
        request_hash = _hash_payload(payload)
        record = await uow.idempotency.get_by_key(user.id, idempotency_key)
        if record is not None:
            return _replay(record, request_hash)
        claimed = await uow.idempotency.add_if_absent(
            user_id=user.id, key=idempotency_key, request_hash=request_hash
        )
        if not claimed:
            existing = await uow.idempotency.get_by_key(user.id, idempotency_key)
            if existing is None:  # pragma: no cover - defensive
                raise ConflictError(
                    "IDEMPOTENCY_REQUEST_IN_PROGRESS",
                    "A request with this key is in progress",
                )
            return _replay(existing, request_hash)
        record = await uow.idempotency.get_by_key(user.id, idempotency_key)
        if record is None:  # pragma: no cover - defensive
            raise RuntimeError("Idempotency key vanished after claim")

    try:
        order, client_secret = await order_service.create_order(uow, user, payload)
    except AppError as exc:
        CHECKOUT_ATTEMPTS.labels(result=exc.code.lower()).inc()
        raise
    CHECKOUT_ATTEMPTS.labels(result="success").inc()
    result = OrderCreated.model_validate(order)
    result.payment_client_secret = client_secret

    if record is not None:
        record.response_status = 201
        record.response_body = result.model_dump(mode="json")
        await uow.commit()
    return result


def _replay(record: IdempotencyKey, request_hash: str) -> JSONResponse:
    if record.request_hash != request_hash:
        raise ConflictError(
            "IDEMPOTENCY_KEY_REUSED",
            "This Idempotency-Key was used with a different payload",
        )
    if record.response_body is None:
        raise ConflictError(
            "IDEMPOTENCY_REQUEST_IN_PROGRESS", "A request with this key is in progress"
        )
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
