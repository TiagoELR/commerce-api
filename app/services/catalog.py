"""Catalog use cases (admin mutations + public queries)."""

from __future__ import annotations

import re
import unicodedata
import uuid

from app.core.errors import ConflictError, NotFoundError
from app.db.uow import UnitOfWork
from app.models.catalog import Category, Product
from app.schemas.catalog import CategoryCreate, CategoryUpdate, ProductCreate, ProductUpdate


def slugify(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", normalized).strip("-").lower()
    return slug[:200] or "item"


async def create_category(uow: UnitOfWork, data: CategoryCreate) -> Category:
    slug = data.slug or slugify(data.name)
    if await uow.categories.get_by_slug(slug):
        raise ConflictError("CATEGORY_SLUG_TAKEN", "Category slug is already in use")
    if data.parent_id is not None and await uow.categories.get(data.parent_id) is None:
        raise NotFoundError("PARENT_CATEGORY_NOT_FOUND", "Parent category not found")
    category = Category(
        name=data.name.strip(),
        slug=slug,
        parent_id=data.parent_id,
        is_active=data.is_active,
    )
    uow.categories.add(category)
    await uow.commit()
    return category


async def update_category(uow: UnitOfWork, category: Category, data: CategoryUpdate) -> Category:
    if data.parent_id is not None:
        if data.parent_id == category.id:
            raise ConflictError("INVALID_PARENT", "Category cannot be its own parent")
        if await uow.categories.get(data.parent_id) is None:
            raise NotFoundError("PARENT_CATEGORY_NOT_FOUND", "Parent category not found")
        category.parent_id = data.parent_id
    if data.name is not None:
        category.name = data.name.strip()
    if data.is_active is not None:
        category.is_active = data.is_active
    await uow.commit()
    return category


async def create_product(uow: UnitOfWork, data: ProductCreate) -> Product:
    slug = data.slug or slugify(data.name)
    if await uow.products.get_by_slug(slug):
        raise ConflictError("PRODUCT_SLUG_TAKEN", "Product slug is already in use")
    if await uow.products.get_by_sku(data.sku):
        raise ConflictError("PRODUCT_SKU_TAKEN", "Product SKU is already in use")
    if data.category_id is not None and await uow.categories.get(data.category_id) is None:
        raise NotFoundError("CATEGORY_NOT_FOUND", "Category not found")

    product = Product(
        category_id=data.category_id,
        name=data.name.strip(),
        slug=slug,
        description=data.description,
        sku=data.sku.strip().upper(),
        price=data.price,
        currency=data.currency.upper(),
        stock=data.stock,
        is_active=data.is_active,
        image_url=data.image_url,
        attributes=data.attributes,
    )
    uow.products.add(product)
    await uow.commit()
    return product


async def update_product(uow: UnitOfWork, product: Product, data: ProductUpdate) -> Product:
    if data.category_id is not None:
        if await uow.categories.get(data.category_id) is None:
            raise NotFoundError("CATEGORY_NOT_FOUND", "Category not found")
        product.category_id = data.category_id
    for field in ("name", "description", "price", "currency", "stock", "is_active", "image_url"):
        value = getattr(data, field)
        if value is not None:
            setattr(product, field, value.upper() if field == "currency" else value)
    if data.attributes is not None:
        product.attributes = data.attributes
    await uow.commit()
    return product


async def get_product(uow: UnitOfWork, product_id: uuid.UUID) -> Product:
    product = await uow.products.get(product_id)
    if product is None:
        raise NotFoundError("PRODUCT_NOT_FOUND", "Product not found")
    return product
