"""Administrative endpoints (products, categories, coupons, orders)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request, Response

from app.api.deps import CurrentAdmin, Uow
from app.core.errors import AppError, ConflictError, NotFoundError
from app.core.pagination import PageParams, page_params
from app.models.enums import OrderStatus
from app.repositories.outbox import FAILED
from app.schemas.audit import AuditLogRead, OutboxMessageRead
from app.schemas.catalog import (
    CategoryCreate,
    CategoryRead,
    CategoryUpdate,
    ProductCreate,
    ProductRead,
    ProductUpdate,
)
from app.schemas.common import Page
from app.schemas.order import (
    CouponCreate,
    CouponRead,
    CouponUpdate,
    OrderRead,
    OrderStatusUpdate,
    RefundCreate,
    RefundRead,
)
from app.services import audit as audit_service
from app.services import catalog as catalog_service
from app.services import coupons as coupon_service
from app.services import orders as order_service
from app.services.outbox import RETRYABLE_TOPICS

router = APIRouter(prefix="/admin", tags=["admin"])


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


@router.get("/products", response_model=Page[ProductRead])
async def list_products(
    admin: CurrentAdmin,
    uow: Uow,
    pagination: Annotated[PageParams, Depends(page_params)],
    q: Annotated[str | None, Query(max_length=120)] = None,
    include_inactive: bool = True,
) -> Page[ProductRead]:
    rows, total = await uow.products.search(
        query=q,
        active_only=not include_inactive,
        limit=pagination.limit,
        offset=pagination.offset,
    )
    return Page(
        items=[ProductRead.model_validate(row) for row in rows],
        total=total,
        limit=pagination.limit,
        offset=pagination.offset,
    )


@router.post("/products", response_model=ProductRead, status_code=201)
async def create_product(
    payload: ProductCreate, admin: CurrentAdmin, uow: Uow, request: Request
) -> ProductRead:
    product = await catalog_service.create_product(uow, payload)
    audit_service.record(
        uow,
        actor_id=admin.id,
        action="product.created",
        resource_type="product",
        resource_id=product.id,
        ip_address=_client_ip(request),
        details={"sku": product.sku},
    )
    await uow.commit()
    return ProductRead.model_validate(product)


@router.patch("/products/{product_id}", response_model=ProductRead)
async def update_product(
    product_id: uuid.UUID,
    payload: ProductUpdate,
    admin: CurrentAdmin,
    uow: Uow,
    request: Request,
) -> ProductRead:
    product = await catalog_service.get_product(uow, product_id)
    product = await catalog_service.update_product(uow, product, payload)
    audit_service.record(
        uow,
        actor_id=admin.id,
        action="product.updated",
        resource_type="product",
        resource_id=product.id,
        ip_address=_client_ip(request),
        details={"fields": sorted(payload.model_dump(exclude_unset=True).keys())},
    )
    await uow.commit()
    return ProductRead.model_validate(product)


@router.delete("/products/{product_id}", status_code=204)
async def deactivate_product(
    product_id: uuid.UUID, admin: CurrentAdmin, uow: Uow, request: Request
) -> Response:
    product = await catalog_service.get_product(uow, product_id)
    product.is_active = False
    audit_service.record(
        uow,
        actor_id=admin.id,
        action="product.deactivated",
        resource_type="product",
        resource_id=product.id,
        ip_address=_client_ip(request),
    )
    await uow.commit()
    return Response(status_code=204)


@router.get("/categories", response_model=list[CategoryRead])
async def list_categories(admin: CurrentAdmin, uow: Uow) -> list[CategoryRead]:
    rows = await uow.categories.list_all(active_only=False)
    return [CategoryRead.model_validate(row) for row in rows]


@router.post("/categories", response_model=CategoryRead, status_code=201)
async def create_category(
    payload: CategoryCreate, admin: CurrentAdmin, uow: Uow, request: Request
) -> CategoryRead:
    category = await catalog_service.create_category(uow, payload)
    audit_service.record(
        uow,
        actor_id=admin.id,
        action="category.created",
        resource_type="category",
        resource_id=category.id,
        ip_address=_client_ip(request),
        details={"slug": category.slug},
    )
    await uow.commit()
    return CategoryRead.model_validate(category)


@router.patch("/categories/{category_id}", response_model=CategoryRead)
async def update_category(
    category_id: uuid.UUID,
    payload: CategoryUpdate,
    admin: CurrentAdmin,
    uow: Uow,
    request: Request,
) -> CategoryRead:
    category = await uow.categories.get(category_id)
    if category is None:
        raise NotFoundError("CATEGORY_NOT_FOUND", "Category not found")
    category = await catalog_service.update_category(uow, category, payload)
    audit_service.record(
        uow,
        actor_id=admin.id,
        action="category.updated",
        resource_type="category",
        resource_id=category.id,
        ip_address=_client_ip(request),
        details={"fields": sorted(payload.model_dump(exclude_unset=True).keys())},
    )
    await uow.commit()
    return CategoryRead.model_validate(category)


@router.delete("/categories/{category_id}", status_code=204)
async def deactivate_category(
    category_id: uuid.UUID, admin: CurrentAdmin, uow: Uow, request: Request
) -> Response:
    category = await uow.categories.get(category_id)
    if category is None:
        raise NotFoundError("CATEGORY_NOT_FOUND", "Category not found")
    category.is_active = False
    audit_service.record(
        uow,
        actor_id=admin.id,
        action="category.deactivated",
        resource_type="category",
        resource_id=category.id,
        ip_address=_client_ip(request),
    )
    await uow.commit()
    return Response(status_code=204)


@router.get("/coupons", response_model=Page[CouponRead])
async def list_coupons(
    admin: CurrentAdmin,
    uow: Uow,
    pagination: Annotated[PageParams, Depends(page_params)],
) -> Page[CouponRead]:
    rows, total = await uow.coupons.list_paginated(limit=pagination.limit, offset=pagination.offset)
    return Page(
        items=[CouponRead.model_validate(row) for row in rows],
        total=total,
        limit=pagination.limit,
        offset=pagination.offset,
    )


@router.post("/coupons", response_model=CouponRead, status_code=201)
async def create_coupon(
    payload: CouponCreate, admin: CurrentAdmin, uow: Uow, request: Request
) -> CouponRead:
    coupon = await coupon_service.create_coupon(uow, payload)
    audit_service.record(
        uow,
        actor_id=admin.id,
        action="coupon.created",
        resource_type="coupon",
        resource_id=coupon.id,
        ip_address=_client_ip(request),
        details={"code": coupon.code},
    )
    await uow.commit()
    return CouponRead.model_validate(coupon)


@router.patch("/coupons/{coupon_id}", response_model=CouponRead)
async def update_coupon(
    coupon_id: uuid.UUID,
    payload: CouponUpdate,
    admin: CurrentAdmin,
    uow: Uow,
    request: Request,
) -> CouponRead:
    coupon = await coupon_service.get_coupon(uow, coupon_id)
    coupon = await coupon_service.update_coupon(uow, coupon, payload)
    audit_service.record(
        uow,
        actor_id=admin.id,
        action="coupon.updated",
        resource_type="coupon",
        resource_id=coupon.id,
        ip_address=_client_ip(request),
        details={"fields": sorted(payload.model_dump(exclude_unset=True).keys())},
    )
    await uow.commit()
    return CouponRead.model_validate(coupon)


@router.get("/orders", response_model=Page[OrderRead])
async def list_orders(
    admin: CurrentAdmin,
    uow: Uow,
    pagination: Annotated[PageParams, Depends(page_params)],
    status: OrderStatus | None = None,
) -> Page[OrderRead]:
    rows, total = await uow.orders.list_all(
        limit=pagination.limit,
        offset=pagination.offset,
        status=status.value if status else None,
    )
    return Page(
        items=[OrderRead.model_validate(row) for row in rows],
        total=total,
        limit=pagination.limit,
        offset=pagination.offset,
    )


@router.patch("/orders/{order_id}/status", response_model=OrderRead)
async def update_order_status(
    order_id: uuid.UUID,
    payload: OrderStatusUpdate,
    admin: CurrentAdmin,
    uow: Uow,
    request: Request,
) -> OrderRead:
    order = await order_service.update_order_status(uow, order_id, payload.status)
    audit_service.record(
        uow,
        actor_id=admin.id,
        action="order.status_updated",
        resource_type="order",
        resource_id=order.id,
        ip_address=_client_ip(request),
        details={"status": payload.status.value},
    )
    await uow.commit()
    return OrderRead.model_validate(order)


@router.post("/orders/{order_id}/refund", response_model=RefundRead, status_code=201)
async def refund_order(
    order_id: uuid.UUID,
    admin: CurrentAdmin,
    uow: Uow,
    request: Request,
    payload: RefundCreate | None = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=120)] = None,
) -> RefundRead:
    refund = await order_service.refund_order(
        uow,
        order_id,
        payload or RefundCreate(),
        actor_id=admin.id,
        idempotency_key=idempotency_key,
    )
    audit_service.record(
        uow,
        actor_id=admin.id,
        action="order.refunded",
        resource_type="order",
        resource_id=order_id,
        ip_address=_client_ip(request),
        details={
            "refund_id": str(refund.id),
            "provider": refund.provider,
            "reference": refund.reference,
            "amount": f"{refund.amount:.2f}",
            "status": refund.status.value,
            "reason": refund.reason,
        },
    )
    await uow.commit()
    return RefundRead.model_validate(refund)


@router.get("/orders/{order_id}/refunds", response_model=list[RefundRead])
async def list_order_refunds(
    order_id: uuid.UUID,
    admin: CurrentAdmin,
    uow: Uow,
) -> list[RefundRead]:
    order = await uow.orders.get(order_id)
    if order is None:
        raise NotFoundError("ORDER_NOT_FOUND", "Order not found")
    rows = await uow.refunds.list_for_order(order_id)
    return [RefundRead.model_validate(row) for row in rows]


@router.get("/audit-logs", response_model=Page[AuditLogRead])
async def list_audit_logs(
    admin: CurrentAdmin,
    uow: Uow,
    pagination: Annotated[PageParams, Depends(page_params)],
    action: Annotated[str | None, Query(max_length=80)] = None,
    resource_type: Annotated[str | None, Query(max_length=60)] = None,
) -> Page[AuditLogRead]:
    rows, total = await uow.audit.list_paginated(
        limit=pagination.limit,
        offset=pagination.offset,
        action=action,
        resource_type=resource_type,
    )
    return Page(
        items=[AuditLogRead.model_validate(row) for row in rows],
        total=total,
        limit=pagination.limit,
        offset=pagination.offset,
    )


@router.get("/outbox/dead-letters", response_model=Page[OutboxMessageRead])
async def list_outbox_dead_letters(
    admin: CurrentAdmin,
    uow: Uow,
    pagination: Annotated[PageParams, Depends(page_params)],
) -> Page[OutboxMessageRead]:
    rows, total = await uow.outbox.list_failed(limit=pagination.limit, offset=pagination.offset)
    return Page(
        items=[OutboxMessageRead.model_validate(row) for row in rows],
        total=total,
        limit=pagination.limit,
        offset=pagination.offset,
    )


@router.post("/outbox/dead-letters/{message_id}/retry", response_model=OutboxMessageRead)
async def retry_outbox_dead_letter(
    message_id: uuid.UUID,
    admin: CurrentAdmin,
    uow: Uow,
    request: Request,
) -> OutboxMessageRead:
    message = await uow.outbox.get_for_update(message_id)
    if message is None:
        raise NotFoundError("OUTBOX_MESSAGE_NOT_FOUND", "Outbox message not found")
    if message.status != FAILED:
        raise ConflictError("OUTBOX_MESSAGE_NOT_FAILED", "Message is not in the dead-letter state")
    if message.topic not in RETRYABLE_TOPICS:
        raise AppError("UNKNOWN_OUTBOX_TOPIC", "Unknown outbox topic", status_code=400)
    message = await uow.outbox.requeue(message)
    audit_service.record(
        uow,
        actor_id=admin.id,
        action="outbox.requeued",
        resource_type="outbox_message",
        resource_id=message.id,
        ip_address=_client_ip(request),
        details={"topic": message.topic},
    )
    await uow.commit()
    return OutboxMessageRead.model_validate(message)
