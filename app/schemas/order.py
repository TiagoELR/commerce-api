"""Order and coupon schemas."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field, model_validator

from app.models.enums import CouponType, OrderStatus, RefundStatus
from app.schemas.common import Money, ORMModel


class ShippingAddressInput(BaseModel):
    recipient: str = Field(min_length=2, max_length=200)
    line1: str = Field(min_length=3, max_length=255)
    line2: str | None = Field(default=None, max_length=255)
    city: str = Field(min_length=2, max_length=120)
    state: str = Field(min_length=2, max_length=120)
    postal_code: str = Field(min_length=3, max_length=20)
    country: str = Field(default="BR", min_length=2, max_length=2)
    phone: str | None = Field(default=None, max_length=30)


class OrderCreate(BaseModel):
    shipping_address: ShippingAddressInput
    coupon_code: str | None = Field(default=None, max_length=40)


class OrderItemRead(ORMModel):
    product_id: uuid.UUID | None
    sku: str
    name: str
    unit_price: Money
    quantity: int
    line_total: Money


class OrderRead(ORMModel):
    id: uuid.UUID
    number: str
    status: OrderStatus
    subtotal: Money
    discount_total: Money
    shipping_total: Money
    total: Money
    currency: str
    coupon_id: uuid.UUID | None
    shipping_address: dict[str, Any]
    payment_provider: str
    payment_reference: str | None
    items: list[OrderItemRead]
    created_at: datetime
    paid_at: datetime | None
    cancelled_at: datetime | None
    refunded_amount: Money
    refunded_at: datetime | None


class OrderCreated(OrderRead):
    payment_client_secret: str | None = None


class RefundCreate(BaseModel):
    amount: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    reason: str | None = Field(default=None, max_length=255)


class RefundRead(ORMModel):
    id: uuid.UUID
    order_id: uuid.UUID
    provider: str
    reference: str
    amount: Money
    currency: str
    status: RefundStatus
    reason: str | None
    created_by_id: uuid.UUID | None
    created_at: datetime


class OrderStatusUpdate(BaseModel):
    status: OrderStatus


class CouponCreate(BaseModel):
    code: str = Field(min_length=3, max_length=40)
    type: CouponType
    value: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    min_subtotal: Decimal = Field(default=Decimal("0.00"), ge=0)
    max_uses: int | None = Field(default=None, ge=1)
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    is_active: bool = True

    @model_validator(mode="after")
    def _validate_window(self) -> CouponCreate:
        if self.valid_from and self.valid_until and self.valid_until <= self.valid_from:
            raise ValueError("valid_until must be after valid_from")
        if self.type is CouponType.PERCENT and self.value > 100:
            raise ValueError("percent coupons cannot exceed 100")
        return self


class CouponUpdate(BaseModel):
    value: Decimal | None = Field(default=None, gt=0)
    min_subtotal: Decimal | None = Field(default=None, ge=0)
    max_uses: int | None = Field(default=None, ge=1)
    valid_until: datetime | None = None
    is_active: bool | None = None


class CouponRead(ORMModel):
    id: uuid.UUID
    code: str
    type: CouponType
    value: Money
    min_subtotal: Money
    max_uses: int | None
    uses: int
    valid_from: datetime
    valid_until: datetime | None
    is_active: bool
