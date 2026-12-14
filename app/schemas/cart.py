"""Cart schemas with derived totals."""

from __future__ import annotations

import uuid
from decimal import Decimal

from pydantic import BaseModel, Field

from app.schemas.common import Money

ZERO = Decimal("0.00")


class CartItemAdd(BaseModel):
    product_id: uuid.UUID
    quantity: int = Field(ge=1, le=999)


class CartItemUpdate(BaseModel):
    quantity: int = Field(ge=1, le=999)


class CartItemRead(BaseModel):
    id: uuid.UUID
    product_id: uuid.UUID
    name: str
    slug: str
    unit_price: Money
    quantity: int
    line_total: Money
    available_stock: int
    image_url: str | None


class CartRead(BaseModel):
    id: uuid.UUID
    items: list[CartItemRead]
    subtotal: Money
    total_items: int

    @classmethod
    def from_model(cls, cart: object) -> CartRead:
        items: list[CartItemRead] = []
        subtotal = ZERO
        total_items = 0
        for item in cart.items:  # type: ignore[attr-defined]
            line_total = item.product.price * item.quantity
            subtotal += line_total
            total_items += item.quantity
            items.append(
                CartItemRead(
                    id=item.id,
                    product_id=item.product_id,
                    name=item.product.name,
                    slug=item.product.slug,
                    unit_price=item.product.price,
                    quantity=item.quantity,
                    line_total=line_total,
                    available_stock=item.product.stock,
                    image_url=item.product.image_url,
                )
            )
        return cls(id=cart.id, items=items, subtotal=subtotal, total_items=total_items)  # type: ignore[attr-defined]
