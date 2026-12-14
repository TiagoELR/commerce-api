"""Coupon validation and pricing rules."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from app.core.errors import AppError, ConflictError, NotFoundError
from app.db.uow import UnitOfWork
from app.models.coupon import Coupon
from app.models.enums import CouponType
from app.schemas.order import CouponCreate, CouponUpdate

ZERO = Decimal("0.00")


def quantize(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


async def validate_coupon(
    uow: UnitOfWork, code: str | None, subtotal: Decimal
) -> tuple[Coupon | None, Decimal]:
    if not code:
        return None, ZERO

    coupon = await uow.coupons.get_by_code(code.strip().upper(), lock=True)
    now = datetime.now(UTC)
    if coupon is None or not coupon.is_active:
        raise AppError("COUPON_INVALID", "Coupon is invalid", status_code=422)
    if coupon.valid_from > now or (coupon.valid_until and coupon.valid_until <= now):
        raise AppError("COUPON_EXPIRED", "Coupon is not valid at this time", status_code=422)
    if coupon.max_uses is not None and coupon.uses >= coupon.max_uses:
        raise AppError("COUPON_EXHAUSTED", "Coupon usage limit reached", status_code=422)
    if subtotal < coupon.min_subtotal:
        raise AppError(
            "COUPON_MIN_SUBTOTAL_NOT_MET",
            f"Coupon requires a minimum subtotal of {coupon.min_subtotal:.2f}",
            status_code=422,
        )

    if coupon.type is CouponType.PERCENT:
        discount = subtotal * coupon.value / Decimal("100")
    else:
        discount = coupon.value
    return coupon, min(quantize(discount), subtotal)


async def create_coupon(uow: UnitOfWork, data: CouponCreate) -> Coupon:
    code = data.code.strip().upper()
    if await uow.coupons.get_by_code(code):
        raise ConflictError("COUPON_CODE_TAKEN", "Coupon code is already in use")
    coupon = Coupon(
        code=code,
        type=data.type,
        value=data.value,
        min_subtotal=data.min_subtotal,
        max_uses=data.max_uses,
        valid_from=data.valid_from or datetime.now(UTC),
        valid_until=data.valid_until,
        is_active=data.is_active,
    )
    uow.coupons.add(coupon)
    await uow.commit()
    return coupon


async def get_coupon(uow: UnitOfWork, coupon_id: uuid.UUID) -> Coupon:
    coupon = await uow.coupons.get(coupon_id)
    if coupon is None:
        raise NotFoundError("COUPON_NOT_FOUND", "Coupon not found")
    return coupon


async def update_coupon(uow: UnitOfWork, coupon: Coupon, data: CouponUpdate) -> Coupon:
    changes = data.model_dump(exclude_unset=True)
    if changes.get("value") is not None and coupon.type is CouponType.PERCENT:
        if changes["value"] > 100:
            raise AppError(
                "INVALID_COUPON_VALUE",
                "Percent coupons cannot exceed 100",
                status_code=422,
            )
    for field, value in changes.items():
        setattr(coupon, field, value)
    await uow.commit()
    return coupon
