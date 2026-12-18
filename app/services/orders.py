"""Order lifecycle: checkout, payment webhooks and stock compensation."""

from __future__ import annotations

import asyncio
import secrets
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import structlog

from app.core.config import get_settings
from app.core.errors import AppError, ConflictError, NotFoundError, PaymentProviderError
from app.core.metrics import ORDER_VALUE, ORDERS_CREATED, ORDERS_PAID, PAYMENT_WEBHOOKS
from app.core.observability import annotate_current_span
from app.db.uow import UnitOfWork
from app.models.coupon import CouponRedemption
from app.models.enums import CartStatus, OrderStatus, WebhookEventType
from app.models.idempotency import StockMovement
from app.models.order import Order, OrderItem
from app.models.user import User
from app.payments.base import PaymentEventType, PaymentIntent, PaymentProvider
from app.payments.registry import get_payment_provider
from app.schemas.order import OrderCreate
from app.services import webhooks as webhook_service
from app.services.coupons import validate_coupon

logger = structlog.get_logger(__name__)

ZERO = Decimal("0.00")

_TRANSITIONS: dict[OrderStatus, set[OrderStatus]] = {
    OrderStatus.PENDING_PAYMENT: {OrderStatus.PAID, OrderStatus.CANCELLED},
    OrderStatus.PAID: {OrderStatus.SHIPPED, OrderStatus.CANCELLED},
    OrderStatus.SHIPPED: {OrderStatus.DELIVERED},
    OrderStatus.DELIVERED: set(),
    OrderStatus.CANCELLED: set(),
}


def _order_number() -> str:
    return f"ORD-{secrets.token_hex(5).upper()}"


def _money(value: Decimal) -> str:
    return f"{value:.2f}"


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _order_event_payload(order: Order) -> dict[str, Any]:
    """JSON-safe order snapshot included in outgoing webhook data."""
    return {
        "id": str(order.id),
        "number": order.number,
        "status": order.status.value,
        "user_id": str(order.user_id),
        "subtotal": _money(order.subtotal),
        "discount_total": _money(order.discount_total),
        "shipping_total": _money(order.shipping_total),
        "total": _money(order.total),
        "currency": order.currency,
        "payment_provider": order.payment_provider,
        "payment_reference": order.payment_reference,
        "shipping_address": order.shipping_address,
        "items": [
            {
                "product_id": str(item.product_id) if item.product_id else None,
                "sku": item.sku,
                "name": item.name,
                "unit_price": _money(item.unit_price),
                "quantity": item.quantity,
                "line_total": _money(item.line_total),
            }
            for item in order.items
        ],
        "created_at": _iso(order.created_at),
        "paid_at": _iso(order.paid_at),
        "cancelled_at": _iso(order.cancelled_at),
    }


async def _create_payment(
    provider: PaymentProvider,
    *,
    order_number: str,
    amount: Decimal,
    currency: str,
    customer_email: str,
) -> PaymentIntent:
    """Call the provider with a hard timeout and a safe error boundary."""
    timeout = get_settings().payment_provider_timeout_seconds
    try:
        return await asyncio.wait_for(
            provider.create_payment(
                order_number=order_number,
                amount=amount,
                currency=currency,
                customer_email=customer_email,
            ),
            timeout=timeout,
        )
    except TimeoutError as exc:
        logger.warning(
            "payment_provider_timeout",
            provider=provider.name,
            order_number=order_number,
            timeout_seconds=timeout,
        )
        raise PaymentProviderError("Payment provider timed out") from exc
    except AppError:
        raise
    except Exception as exc:
        logger.exception(
            "payment_provider_create_failed",
            provider=provider.name,
            order_number=order_number,
        )
        raise PaymentProviderError() from exc


async def _restore_stock(uow: UnitOfWork, order: Order, reason: str) -> None:
    product_ids = sorted({item.product_id for item in order.items if item.product_id})
    products = await uow.products.get_many_for_update([pid for pid in product_ids if pid])
    for item in order.items:
        if item.product_id is None:
            continue
        product = products.get(item.product_id)
        if product is None:
            continue
        product.stock += item.quantity
        uow.stock_movements.add(
            StockMovement(
                product_id=product.id,
                order_id=order.id,
                delta=item.quantity,
                reason=reason,
            )
        )


async def create_order(uow: UnitOfWork, user: User, data: OrderCreate) -> tuple[Order, str | None]:
    cart = await uow.carts.get_active_for_user(user.id, lock=True)
    if cart is None or not cart.items:
        raise ConflictError("CART_EMPTY", "Cart is empty")

    products = await uow.products.get_many_for_update(
        sorted({item.product_id for item in cart.items})
    )
    for item in cart.items:
        product = products.get(item.product_id)
        if product is None or not product.is_active:
            raise ConflictError(
                "PRODUCT_UNAVAILABLE", "One or more products are no longer available"
            )
        if item.quantity > product.stock:
            raise ConflictError(
                "INSUFFICIENT_STOCK",
                f"Only {product.stock} unit(s) of '{product.name}' available",
            )

    subtotal = sum(
        (products[item.product_id].price * item.quantity for item in cart.items),
        ZERO,
    )
    coupon, discount = await validate_coupon(uow, data.coupon_code, subtotal)
    shipping_total = ZERO
    total = subtotal - discount + shipping_total
    provider = get_payment_provider()

    order = Order(
        number=_order_number(),
        user_id=user.id,
        status=OrderStatus.PENDING_PAYMENT,
        subtotal=subtotal,
        discount_total=discount,
        shipping_total=shipping_total,
        total=total,
        currency=products[cart.items[0].product_id].currency,
        coupon_id=coupon.id if coupon else None,
        shipping_address=data.shipping_address.model_dump(),
        payment_provider=provider.name,
    )
    for item in cart.items:
        product = products[item.product_id]
        order.items.append(
            OrderItem(
                product_id=product.id,
                sku=product.sku,
                name=product.name,
                unit_price=product.price,
                quantity=item.quantity,
                line_total=product.price * item.quantity,
            )
        )
    uow.orders.add(order)
    await uow.flush()

    for item in cart.items:
        product = products[item.product_id]
        product.stock -= item.quantity
        uow.stock_movements.add(
            StockMovement(
                product_id=product.id,
                order_id=order.id,
                delta=-item.quantity,
                reason="order_created",
            )
        )

    if coupon is not None:
        coupon.uses += 1
        uow.coupons.add_redemption(
            CouponRedemption(
                coupon_id=coupon.id,
                order_id=order.id,
                user_id=user.id,
                amount=discount,
            )
        )

    cart.status = CartStatus.CHECKED_OUT

    intent = await _create_payment(
        provider,
        order_number=order.number,
        amount=order.total,
        currency=order.currency,
        customer_email=user.email,
    )
    order.payment_reference = intent.reference
    await webhook_service.emit_event(
        uow,
        user_id=user.id,
        event=WebhookEventType.ORDER_CREATED,
        data=_order_event_payload(order),
    )
    await uow.commit()
    ORDERS_CREATED.labels(currency=order.currency).inc()
    ORDER_VALUE.labels(currency=order.currency).observe(float(total))
    annotate_current_span(
        **{
            "order.id": str(order.id),
            "order.number": order.number,
            "order.total": float(total),
            "order.currency": order.currency,
            "payment.provider": provider.name,
        }
    )
    logger.info("order_created", order_id=str(order.id), number=order.number, total=str(total))
    return order, intent.client_secret


async def cancel_order(uow: UnitOfWork, user: User, order_id: uuid.UUID) -> Order:
    order = await uow.orders.get_for_user(order_id, user.id, lock=True)
    if order is None:
        raise NotFoundError("ORDER_NOT_FOUND", "Order not found")
    if order.status is not OrderStatus.PENDING_PAYMENT:
        raise ConflictError(
            "ORDER_CANNOT_BE_CANCELLED", "Only orders awaiting payment can be cancelled"
        )
    order.status = OrderStatus.CANCELLED
    order.cancelled_at = datetime.now(UTC)
    await _restore_stock(uow, order, "order_cancelled")
    await webhook_service.emit_event(
        uow,
        user_id=user.id,
        event=WebhookEventType.ORDER_CANCELLED,
        data=_order_event_payload(order),
    )
    await uow.commit()
    return order


async def handle_payment_webhook(
    uow: UnitOfWork,
    provider_name: str,
    payload: bytes,
    headers: Mapping[str, str],
) -> bool:
    provider = get_payment_provider(provider_name)
    try:
        event = provider.parse_webhook(payload, headers)
    except AppError:
        raise
    except Exception as exc:
        logger.exception("payment_provider_parse_failed", provider=provider.name)
        raise PaymentProviderError() from exc

    recorded = await uow.payment_events.add_if_absent(
        provider=provider.name, event_id=event.id, payload=event.raw
    )
    if not recorded:
        PAYMENT_WEBHOOKS.labels(provider=provider.name, result="duplicate").inc()
        return False

    # Lock the order row so cancel/payment transitions serialize: the loser
    # re-reads the committed status and never restores stock twice.
    order = await uow.orders.get_by_payment_reference(event.reference, lock=True)
    if order is None:
        logger.warning("webhook_order_not_found", reference=event.reference)
        await uow.commit()
        PAYMENT_WEBHOOKS.labels(provider=provider.name, result="orphan").inc()
        return True
    annotate_current_span(
        **{
            "order.id": str(order.id),
            "order.number": order.number,
            "payment.provider": provider.name,
            "payment.event_type": str(event.type),
        }
    )

    if event.type is PaymentEventType.SUCCEEDED and order.status is OrderStatus.PENDING_PAYMENT:
        order.status = OrderStatus.PAID
        order.paid_at = datetime.now(UTC)
        ORDERS_PAID.labels(currency=order.currency).inc()
        outcome = "paid"
    elif event.type is PaymentEventType.FAILED and order.status is OrderStatus.PENDING_PAYMENT:
        order.status = OrderStatus.CANCELLED
        order.cancelled_at = datetime.now(UTC)
        await _restore_stock(uow, order, "payment_failed")
        outcome = "failed"
    else:
        outcome = "ignored"
        logger.info(
            "webhook_event_ignored",
            provider=provider.name,
            event_type=event.raw_type or str(event.type),
            order_status=order.status.value,
        )

    if outcome == "paid":
        data = _order_event_payload(order)
        await webhook_service.emit_event(
            uow,
            user_id=order.user_id,
            event=WebhookEventType.ORDER_PAID,
            data=data,
        )
        await webhook_service.emit_event(
            uow,
            user_id=order.user_id,
            event=WebhookEventType.PAYMENT_SUCCEEDED,
            data=data,
        )
    elif outcome == "failed":
        data = _order_event_payload(order)
        await webhook_service.emit_event(
            uow,
            user_id=order.user_id,
            event=WebhookEventType.ORDER_CANCELLED,
            data=data,
        )
        await webhook_service.emit_event(
            uow,
            user_id=order.user_id,
            event=WebhookEventType.PAYMENT_FAILED,
            data=data,
        )
    await uow.commit()
    PAYMENT_WEBHOOKS.labels(provider=provider.name, result=outcome).inc()
    return True


async def update_order_status(uow: UnitOfWork, order_id: uuid.UUID, target: OrderStatus) -> Order:
    order = await uow.orders.get_for_update(order_id)
    if order is None:
        raise NotFoundError("ORDER_NOT_FOUND", "Order not found")
    if target is order.status:
        return order
    if target not in _TRANSITIONS[order.status]:
        raise ConflictError(
            "INVALID_STATUS_TRANSITION",
            f"Cannot transition from {order.status.value} to {target.value}",
        )
    if target is OrderStatus.CANCELLED:
        order.cancelled_at = datetime.now(UTC)
        await _restore_stock(uow, order, "order_cancelled_by_admin")
    if target is OrderStatus.PAID:
        order.paid_at = datetime.now(UTC)
        ORDERS_PAID.labels(currency=order.currency).inc()
    order.status = target
    event = {
        OrderStatus.PAID: WebhookEventType.ORDER_PAID,
        OrderStatus.SHIPPED: WebhookEventType.ORDER_SHIPPED,
        OrderStatus.DELIVERED: WebhookEventType.ORDER_DELIVERED,
        OrderStatus.CANCELLED: WebhookEventType.ORDER_CANCELLED,
    }.get(target)
    if event is not None:
        await webhook_service.emit_event(
            uow,
            user_id=order.user_id,
            event=event,
            data=_order_event_payload(order),
        )
    await uow.commit()
    return order
