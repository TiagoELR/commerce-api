"""Public catalog endpoints."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.api.deps import Uow
from app.core.errors import NotFoundError
from app.core.pagination import PageParams, page_params
from app.schemas.catalog import CategoryRead, ProductRead
from app.schemas.common import Page

router = APIRouter(tags=["catalog"])


@router.get("/categories", response_model=list[CategoryRead])
async def list_categories(uow: Uow) -> list[CategoryRead]:
    rows = await uow.categories.list_all(active_only=True)
    return [CategoryRead.model_validate(row) for row in rows]


@router.get("/products", response_model=Page[ProductRead])
async def list_products(
    uow: Uow,
    pagination: Annotated[PageParams, Depends(page_params)],
    q: Annotated[str | None, Query(max_length=120)] = None,
    category_id: uuid.UUID | None = None,
) -> Page[ProductRead]:
    rows, total = await uow.products.search(
        query=q,
        category_id=category_id,
        active_only=True,
        limit=pagination.limit,
        offset=pagination.offset,
    )
    return Page(
        items=[ProductRead.model_validate(row) for row in rows],
        total=total,
        limit=pagination.limit,
        offset=pagination.offset,
    )


@router.get("/products/{slug}", response_model=ProductRead)
async def get_product(slug: str, uow: Uow) -> ProductRead:
    product = await uow.products.get_by_slug(slug)
    if product is None or not product.is_active:
        raise NotFoundError("PRODUCT_NOT_FOUND", "Product not found")
    return ProductRead.model_validate(product)
