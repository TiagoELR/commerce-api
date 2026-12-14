"""Administrative endpoints (products, categories, coupons, orders)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response

from app.api.deps import CurrentAdmin, Uow
from app.core.errors import NotFoundError
from app.core.pagination import PageParams, page_params
from app.models.enums import OrderStatus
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
)
from app.services import catalog as catalog_service
from app.services import coupons as coupon_service
from app.services import orders as order_service

router = APIRouter(prefix="/admin", tags=["admin"])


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
async def create_product(payload: ProductCreate, admin: CurrentAdmin, uow: Uow) -> ProductRead:
    product = await catalog_service.create_product(uow, payload)
    return ProductRead.model_validate(product)


@router.patch("/products/{product_id}", response_model=ProductRead)
async def update_product(
    product_id: uuid.UUID, payload: ProductUpdate, admin: CurrentAdmin, uow: Uow
) -> ProductRead:
    product = await catalog_service.get_product(uow, product_id)
    product = await catalog_service.update_product(uow, product, payload)
    return ProductRead.model_validate(product)


@router.delete("/products/{product_id}", status_code=204)
async def deactivate_product(product_id: uuid.UUID, admin: CurrentAdmin, uow: Uow) -> Response:
    product = await catalog_service.get_product(uow, product_id)
    product.is_active = False
    await uow.commit()
    return Response(status_code=204)


@router.get("/categories", response_model=list[CategoryRead])
async def list_categories(admin: CurrentAdmin, uow: Uow) -> list[CategoryRead]:
    rows = await uow.categories.list_all(active_only=False)
    return [CategoryRead.model_validate(row) for row in rows]


@router.post("/categories", response_model=CategoryRead, status_code=201)
async def create_category(payload: CategoryCreate, admin: CurrentAdmin, uow: Uow) -> CategoryRead:
    category = await catalog_service.create_category(uow, payload)
    return CategoryRead.model_validate(category)


@router.patch("/categories/{category_id}", response_model=CategoryRead)
async def update_category(
    category_id: uuid.UUID, payload: CategoryUpdate, admin: CurrentAdmin, uow: Uow
) -> CategoryRead:
    category = await uow.categories.get(category_id)
    if category is None:
        raise NotFoundError("CATEGORY_NOT_FOUND", "Category not found")
    category = await catalog_service.update_category(uow, category, payload)
    return CategoryRead.model_validate(category)


@router.delete("/categories/{category_id}", status_code=204)
async def deactivate_category(category_id: uuid.UUID, admin: CurrentAdmin, uow: Uow) -> Response:
    category = await uow.categories.get(category_id)
    if category is None:
        raise NotFoundError("CATEGORY_NOT_FOUND", "Category not found")
    category.is_active = False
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
async def create_coupon(payload: CouponCreate, admin: CurrentAdmin, uow: Uow) -> CouponRead:
    coupon = await coupon_service.create_coupon(uow, payload)
    return CouponRead.model_validate(coupon)


@router.patch("/coupons/{coupon_id}", response_model=CouponRead)
async def update_coupon(
    coupon_id: uuid.UUID, payload: CouponUpdate, admin: CurrentAdmin, uow: Uow
) -> CouponRead:
    coupon = await coupon_service.get_coupon(uow, coupon_id)
    coupon = await coupon_service.update_coupon(uow, coupon, payload)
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
) -> OrderRead:
    order = await uow.orders.get(order_id)
    if order is None:
        raise NotFoundError("ORDER_NOT_FOUND", "Order not found")
    order = await order_service.update_order_status(uow, order, payload.status)
    return OrderRead.model_validate(order)
