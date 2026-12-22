"""Property-based invariants for pricing, refunds and input schemas."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import cast

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from app.db.uow import UnitOfWork
from app.models.enums import CouponType, OrderStatus
from app.models.order import Order
from app.schemas.cart import CartItemAdd
from app.schemas.catalog import ProductCreate
from app.services.coupons import quantize, validate_coupon
from app.services.orders import _apply_refund_amount

MONEY = st.decimals(min_value=Decimal("0.01"), max_value=Decimal("100000.00"), places=2)
NON_NEGATIVE_MONEY = st.decimals(
    min_value=Decimal("0.00"), max_value=Decimal("100000.00"), places=2
)


def _coupon(
    *,
    coupon_type: CouponType,
    value: Decimal,
) -> SimpleNamespace:
    now = datetime.now(UTC)
    return SimpleNamespace(
        id=uuid.uuid4(),
        code="SAVE10",
        type=coupon_type,
        value=value,
        min_subtotal=Decimal("0.00"),
        max_uses=None,
        uses=0,
        is_active=True,
        valid_from=now - timedelta(days=1),
        valid_until=now + timedelta(days=1),
    )


class _FakeCoupons:
    def __init__(self, coupon: SimpleNamespace) -> None:
        self.coupon = coupon
        self.requested_code: str | None = None

    async def get_by_code(self, code: str, *, lock: bool = False) -> SimpleNamespace:
        assert lock is True
        self.requested_code = code
        return self.coupon


class _FakeUnitOfWork:
    def __init__(self, coupon: SimpleNamespace) -> None:
        self.coupons = _FakeCoupons(coupon)


class _OrderStub:
    def __init__(self, total: Decimal, refunded_amount: Decimal) -> None:
        self.total = total
        self.refunded_amount = refunded_amount
        self.status = OrderStatus.PAID
        self.refunded_at: datetime | None = None


@given(value=st.decimals(min_value=Decimal("-100000"), max_value=Decimal("100000")))
def test_quantize_always_rounds_half_up_to_two_decimals(value: Decimal) -> None:
    result = quantize(value)
    assert result.as_tuple().exponent == -2
    assert result == quantize(result)
    assert result - value >= Decimal("-0.005")
    assert result - value <= Decimal("0.005")


@given(
    percent=st.decimals(min_value=Decimal("0.01"), max_value=Decimal("100.00"), places=2),
    subtotal=MONEY,
)
@settings(max_examples=75, deadline=None)
def test_percent_coupon_discount_is_bounded_and_rounded(
    percent: Decimal, subtotal: Decimal
) -> None:
    coupon = _coupon(coupon_type=CouponType.PERCENT, value=percent)
    uow = _FakeUnitOfWork(coupon)

    returned, discount = asyncio.run(validate_coupon(cast(UnitOfWork, uow), "  save10 ", subtotal))

    assert returned is coupon
    assert uow.coupons.requested_code == "SAVE10"
    assert discount >= Decimal("0.00")
    assert discount <= subtotal
    assert discount == min(quantize(subtotal * percent / Decimal("100")), subtotal)
    assert discount.as_tuple().exponent == -2


@given(value=MONEY, subtotal=MONEY)
@settings(max_examples=75, deadline=None)
def test_fixed_coupon_discount_never_exceeds_subtotal(value: Decimal, subtotal: Decimal) -> None:
    coupon = _coupon(coupon_type=CouponType.FIXED, value=value)
    uow = _FakeUnitOfWork(coupon)

    _, discount = asyncio.run(validate_coupon(cast(UnitOfWork, uow), "SAVE10", subtotal))

    assert discount == min(value, subtotal)
    assert discount >= Decimal("0.00")
    assert discount <= subtotal


@given(
    total=MONEY,
    previous=NON_NEGATIVE_MONEY,
    amount=NON_NEGATIVE_MONEY,
)
@settings(max_examples=150, deadline=None)
def test_apply_refund_amount_is_monotonic_capped_and_rounded(
    total: Decimal, previous: Decimal, amount: Decimal
) -> None:
    assume(previous <= total)
    order = _OrderStub(total=total, refunded_amount=previous)
    now = datetime(2026, 1, 1, tzinfo=UTC)

    transitioned = _apply_refund_amount(cast(Order, order), amount, now)

    assert order.refunded_amount >= previous
    assert order.refunded_amount <= total.quantize(Decimal("0.01"))
    assert order.refunded_amount.as_tuple().exponent == -2
    if previous + amount >= total:
        assert transitioned is True
        assert order.refunded_amount == total.quantize(Decimal("0.01"))
        assert order.status is OrderStatus.REFUNDED
        assert order.refunded_at == now
    else:
        assert transitioned is False
        assert order.refunded_amount == quantize(previous + amount)
        assert order.status is OrderStatus.PAID
        assert order.refunded_at is None


@given(price=MONEY, stock=st.integers(min_value=0, max_value=1_000_000))
def test_product_schema_accepts_valid_price_and_stock(price: Decimal, stock: int) -> None:
    product = ProductCreate(
        name="Widget",
        sku="SKU-1",
        price=price,
        stock=stock,
    )
    assert product.price == price
    assert product.stock == stock


@given(price=st.integers(min_value=-1_000_000, max_value=0))
def test_product_schema_rejects_non_positive_price(price: int) -> None:
    with pytest.raises(ValidationError):
        ProductCreate(name="Widget", sku="SKU-1", price=Decimal(price), stock=1)


@given(quantity=st.integers(min_value=1, max_value=999))
def test_cart_schema_accepts_in_range_quantity(quantity: int) -> None:
    item = CartItemAdd(product_id=uuid.uuid4(), quantity=quantity)
    assert item.quantity == quantity


@given(quantity=st.integers().filter(lambda value: value < 1 or value > 999))
def test_cart_schema_rejects_out_of_range_quantity(quantity: int) -> None:
    with pytest.raises(ValidationError):
        CartItemAdd(product_id=uuid.uuid4(), quantity=quantity)
