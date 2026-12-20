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
from app.core.errors import (
    AppError,
    ConflictError,
    NotFoundError,
    PaymentProviderError,
    ServiceUnavailableError,
    UnsupportedPaymentOperation,
)
from app.core.metrics import (
    ORDER_VALUE,
    ORDERS_CREATED,
    ORDERS_PAID,
    PAYMENT_REFUNDS,
    PAYMENT_WEBHOOKS,
)
from app.core.observability import annotate_current_span
from app.db.uow import UnitOfWork
from app.models.coupon import CouponRedemption
from app.models.enums import CartStatus, OrderStatus, RefundStatus, WebhookEventType
from app.models.idempotency import IdempotencyKey, StockMovement
from app.models.order import Order, OrderItem
from app.models.refund import Refund
from app.models.user import User
from app.payments.base import (
    PaymentEventData,
    PaymentEventType,
    PaymentIntent,
    PaymentProvider,
    RefundResult,
)
from app.payments.registry import configured_provider_name, get_payment_provider, get_provider_spec
from app.schemas.order import OrderCreate, OrderCreated, RefundCreate
from app.services import webhooks as webhook_service
from app.services.coupons import validate_coupon

logger = structlog.get_logger(__name__)

ZERO = Decimal("0.00")
CENT = Decimal("0.01")
REFUNDABLE_STATUSES = frozenset({OrderStatus.PAID, OrderStatus.SHIPPED, OrderStatus.DELIVERED})
_REFUND_SUCCESS_STATUSES = frozenset({"succeeded", "refunded", "approved", "paid"})
_REFUND_FAILED_STATUSES = frozenset({"failed", "canceled", "cancelled"})

_TRANSITIONS: dict[OrderStatus, set[OrderStatus]] = {
    OrderStatus.PENDING_PAYMENT: {OrderStatus.PAID, OrderStatus.CANCELLED},
    # Paid orders can only leave PAID through the refund endpoint.
    OrderStatus.PAID: {OrderStatus.SHIPPED},
    OrderStatus.SHIPPED: {OrderStatus.DELIVERED},
    OrderStatus.DELIVERED: set(),
    OrderStatus.CANCELLED: set(),
    OrderStatus.REFUNDED: set(),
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
        "refunded_amount": _money(order.refunded_amount),
        "refunded_at": _iso(order.refunded_at),
    }


def _refund_event_payload(order: Order, refund: Refund) -> dict[str, Any]:
    """Order snapshot plus the specific refund that triggered the event."""
    return {
        **_order_event_payload(order),
        "refund": {
            "id": str(refund.id),
            "provider": refund.provider,
            "reference": refund.reference,
            "amount": _money(refund.amount),
            "currency": refund.currency,
            "status": refund.status.value,
            "reason": refund.reason,
        },
    }


def _apply_refund_amount(order: Order, amount: Decimal, now: datetime) -> bool:
    """Accumulate a successful refund and mark the order fully refunded.

    Returns True when the order transitioned to ``REFUNDED``.
    """
    order.refunded_amount = (order.refunded_amount + amount).quantize(CENT)
    if order.refunded_amount >= order.total:
        order.refunded_amount = order.total.quantize(CENT)
        order.status = OrderStatus.REFUNDED
        order.refunded_at = now
        return True
    return False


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


async def _refund_payment(
    provider: PaymentProvider,
    *,
    reference: str,
    amount: Decimal,
    currency: str,
    reason: str | None,
    idempotency_key: str,
) -> RefundResult:
    """Call the provider refund with timeout and a safe error boundary."""
    timeout = get_settings().payment_provider_timeout_seconds
    try:
        return await asyncio.wait_for(
            provider.refund(
                reference=reference,
                amount=amount,
                currency=currency,
                reason=reason,
                idempotency_key=idempotency_key,
            ),
            timeout=timeout,
        )
    except TimeoutError as exc:
        PAYMENT_REFUNDS.labels(provider=provider.name, result="timeout").inc()
        logger.warning(
            "payment_refund_timeout",
            provider=provider.name,
            reference=reference,
            timeout_seconds=timeout,
        )
        raise PaymentProviderError("Payment provider timed out") from exc
    except AppError as exc:
        PAYMENT_REFUNDS.labels(provider=provider.name, result=exc.code.lower()).inc()
        raise
    except Exception as exc:
        PAYMENT_REFUNDS.labels(provider=provider.name, result="error").inc()
        logger.exception(
            "payment_refund_failed",
            provider=provider.name,
            reference=reference,
        )
        raise PaymentProviderError() from exc


async def _cancel_payment(provider: PaymentProvider, reference: str) -> bool:
    """Cancel the outstanding intent at the provider with a hard timeout."""
    timeout = get_settings().payment_provider_timeout_seconds
    try:
        cancelled = await asyncio.wait_for(
            provider.cancel_payment(reference=reference),
            timeout=timeout,
        )
    except TimeoutError as exc:
        logger.warning(
            "payment_cancel_timeout",
            provider=provider.name,
            reference=reference,
            timeout_seconds=timeout,
        )
        raise PaymentProviderError("Payment provider timed out") from exc
    except AppError:
        raise
    except Exception as exc:
        logger.exception("payment_cancel_failed", provider=provider.name, reference=reference)
        raise PaymentProviderError() from exc
    if not cancelled:
        logger.warning(
            "payment_cancel_not_propagated",
            provider=provider.name,
            reference=reference,
        )
    return cancelled


async def _mark_refund_failed(
    uow: UnitOfWork,
    refund_id: uuid.UUID,
    *,
    provider: str | None = None,
    reference: str | None = None,
) -> None:
    """Persist a failed refund attempt after releasing the provider lock/tx."""
    await uow.rollback()
    refund = await uow.refunds.get_for_update(refund_id)
    if refund is not None and refund.status is RefundStatus.PENDING:
        if provider and reference:
            existing = await uow.refunds.get_by_provider_reference(provider, reference)
            if existing is None or existing.id == refund.id:
                refund.reference = reference
        refund.status = RefundStatus.FAILED
    await uow.commit()


def _validate_refund_result(
    result: RefundResult,
    *,
    amount: Decimal,
    currency: str,
) -> None:
    if not result.reference.strip():
        raise PaymentProviderError("Payment provider returned an incomplete refund")
    if result.amount.quantize(CENT) != amount.quantize(CENT):
        raise PaymentProviderError("Payment provider returned an unexpected refund amount")
    if result.currency and result.currency.strip().upper() != currency.upper():
        raise PaymentProviderError("Payment provider returned an unexpected refund currency")


def _normalize_refund_status(status: str) -> RefundStatus:
    normalized = status.strip().lower()
    if normalized in _REFUND_FAILED_STATUSES:
        return RefundStatus.FAILED
    if normalized in _REFUND_SUCCESS_STATUSES:
        return RefundStatus.SUCCEEDED
    return RefundStatus.PENDING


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


async def create_order(
    uow: UnitOfWork,
    user: User,
    data: OrderCreate,
    *,
    idempotency_record: IdempotencyKey | None = None,
) -> tuple[Order, str | None]:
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
    if idempotency_record is not None:
        # Persist the replay response in the same transaction as the order so a
        # crash can never leave a committed claim pointing at a missing order.
        stored = OrderCreated.model_validate(order)
        stored.payment_client_secret = intent.client_secret
        idempotency_record.response_status = 201
        idempotency_record.response_body = stored.model_dump(mode="json")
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
    if order.payment_reference:
        provider = get_payment_provider(order.payment_provider)
        await _cancel_payment(provider, order.payment_reference)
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


async def refund_order(
    uow: UnitOfWork,
    order_id: uuid.UUID,
    data: RefundCreate,
    *,
    actor_id: uuid.UUID | None = None,
    idempotency_key: str | None = None,
) -> Refund:
    """Refund all or part of a paid order through its payment provider.

    The pending Refund row is committed before calling the provider so the
    balance is reserved and the provider request can be retried safely with
    the same idempotency key. The row is reconciled afterwards (or by webhook).
    """
    order = await uow.orders.get_for_update(order_id)
    if order is None:
        raise NotFoundError("ORDER_NOT_FOUND", "Order not found")

    normalized_key = (idempotency_key or "").strip()
    if normalized_key:
        existing = await uow.refunds.get_by_order_idempotency(order.id, normalized_key)
        if existing is not None:
            requested = data.amount.quantize(CENT) if data.amount is not None else existing.amount
            if requested != existing.amount.quantize(CENT):
                raise ConflictError(
                    "IDEMPOTENCY_KEY_REUSED",
                    "This Idempotency-Key was used with a different refund amount",
                )
            return existing
    else:
        normalized_key = str(uuid.uuid4())

    if order.status not in REFUNDABLE_STATUSES or order.payment_reference is None:
        raise ConflictError(
            "ORDER_NOT_REFUNDABLE",
            "Only paid, shipped or delivered orders can be refunded",
        )
    pending = await uow.refunds.sum_pending_for_order(order.id)
    remaining = (order.total - order.refunded_amount - pending).quantize(CENT)
    if remaining <= ZERO:
        if order.refunded_amount >= order.total:
            raise ConflictError("ORDER_NOT_REFUNDABLE", "Order is already fully refunded")
        raise ConflictError(
            "ORDER_NOT_REFUNDABLE", "The remaining amount already has a pending refund"
        )
    amount = (data.amount if data.amount is not None else remaining).quantize(CENT)
    if amount <= ZERO:
        raise ConflictError("INVALID_REFUND_AMOUNT", "Refund amount must be positive")
    if amount > remaining:
        raise ConflictError(
            "REFUND_AMOUNT_EXCEEDS_REMAINING",
            f"Maximum refundable amount is {_money(remaining)}",
        )
    provider = get_payment_provider(order.payment_provider)
    if not provider.capabilities.supports_refund:
        raise UnsupportedPaymentOperation("refunds")
    if amount != remaining and not provider.capabilities.supports_partial_refund:
        raise UnsupportedPaymentOperation("partial refunds")

    refund_id = uuid.uuid4()
    refund = Refund(
        id=refund_id,
        order_id=order.id,
        provider=provider.name,
        # Synthetic reference until the provider returns its own identifier.
        reference=f"pending_{refund_id.hex}",
        amount=amount,
        currency=order.currency,
        status=RefundStatus.PENDING,
        reason=data.reason,
        idempotency_key=normalized_key,
        created_by_id=actor_id,
    )
    uow.refunds.add(refund)
    # Persist the reservation and release the order row lock before I/O.
    await uow.commit()

    try:
        result = await _refund_payment(
            provider,
            reference=order.payment_reference,
            amount=amount,
            currency=order.currency,
            reason=data.reason,
            idempotency_key=normalized_key,
        )
    except Exception:
        await _mark_refund_failed(uow, refund_id)
        raise

    status = _normalize_refund_status(result.status)
    if status is RefundStatus.FAILED:
        PAYMENT_REFUNDS.labels(provider=provider.name, result="failed").inc()
        await _mark_refund_failed(
            uow, refund_id, provider=provider.name, reference=result.reference
        )
        raise PaymentProviderError("Payment provider rejected the refund")
    try:
        _validate_refund_result(result, amount=amount, currency=order.currency)
    except PaymentProviderError:
        PAYMENT_REFUNDS.labels(provider=provider.name, result="error").inc()
        await _mark_refund_failed(
            uow, refund_id, provider=provider.name, reference=result.reference
        )
        raise

    # Re-open a short transaction to apply the provider answer.
    await uow.rollback()
    order = await uow.orders.get_for_update(order.id)
    stored_refund = await uow.refunds.get_for_update(refund_id)
    if order is None or stored_refund is None:  # pragma: no cover - defensive
        raise RuntimeError("Reserved refund vanished while waiting for the provider")
    refund = stored_refund
    if refund.status is RefundStatus.SUCCEEDED:
        await uow.commit()
        return refund

    existing_by_ref = await uow.refunds.get_by_provider_reference(provider.name, result.reference)
    if existing_by_ref is not None and existing_by_ref.id != refund.id:
        if existing_by_ref.idempotency_key is None:
            existing_by_ref.idempotency_key = normalized_key
        await uow.refunds.delete(refund)
        refund = existing_by_ref
        if refund.status is RefundStatus.SUCCEEDED:
            await uow.commit()
            return refund
    else:
        refund.reference = result.reference
    refund.status = status

    annotate_current_span(
        **{
            "order.id": str(order.id),
            "order.number": order.number,
            "payment.provider": provider.name,
            "refund.id": str(refund.id),
            "refund.amount": float(refund.amount),
        }
    )
    if status is RefundStatus.PENDING:
        PAYMENT_REFUNDS.labels(provider=provider.name, result="pending").inc()
        logger.info(
            "order_refund_pending",
            order_id=str(order.id),
            refund_id=str(refund.id),
            provider=provider.name,
            amount=str(refund.amount),
        )
        await uow.commit()
        return refund

    fully = _apply_refund_amount(order, refund.amount.quantize(CENT), datetime.now(UTC))
    PAYMENT_REFUNDS.labels(provider=provider.name, result="succeeded").inc()
    payload = _refund_event_payload(order, refund)
    await webhook_service.emit_event(
        uow,
        user_id=order.user_id,
        event=WebhookEventType.PAYMENT_REFUNDED,
        data=payload,
    )
    if fully:
        await webhook_service.emit_event(
            uow,
            user_id=order.user_id,
            event=WebhookEventType.ORDER_REFUNDED,
            data=payload,
        )
    logger.info(
        "order_refunded",
        order_id=str(order.id),
        refund_id=str(refund.id),
        provider=provider.name,
        amount=str(refund.amount),
        fully_refunded=fully,
    )
    await uow.commit()
    return refund


async def _handle_refund_failed_webhook(
    uow: UnitOfWork,
    order: Order,
    provider_name: str,
    event: PaymentEventData,
) -> tuple[str, Refund | None]:
    """Reconcile a failed refund event, releasing the pending reservation."""
    if not event.refund_reference:
        return "ignored", None
    existing = await uow.refunds.get_by_provider_reference(provider_name, event.refund_reference)
    if existing is None or existing.order_id != order.id:
        logger.warning(
            "payment_refund_failed_unknown",
            order_id=str(order.id),
            provider=provider_name,
            refund_reference=event.refund_reference,
        )
        return "ignored", None
    if existing.status is RefundStatus.SUCCEEDED:
        return "ignored", None
    if existing.status is RefundStatus.PENDING:
        existing.status = RefundStatus.FAILED
    logger.info(
        "payment_refund_failed_webhook_applied",
        order_id=str(order.id),
        refund_id=str(existing.id),
        provider=provider_name,
    )
    return "refund_failed", existing


async def _handle_refund_webhook(
    uow: UnitOfWork,
    order: Order,
    provider_name: str,
    event: PaymentEventData,
) -> tuple[str, Refund | None]:
    """Apply a REFUNDED webhook idempotently, reconciling pending refunds."""
    remaining = (order.total - order.refunded_amount).quantize(CENT)
    if remaining <= ZERO:
        return "ignored", None
    existing: Refund | None = None
    if event.refund_reference:
        existing = await uow.refunds.get_by_provider_reference(
            provider_name, event.refund_reference
        )
        if existing is not None and existing.order_id != order.id:
            return "ignored", None
    if existing is not None and existing.status is RefundStatus.SUCCEEDED:
        logger.info(
            "payment_refund_already_applied",
            order_id=str(order.id),
            refund_reference=event.refund_reference,
        )
        return "ignored", None
    if existing is not None:
        amount = existing.amount.quantize(CENT)
        if event.amount is not None and event.amount.quantize(CENT) != amount:
            logger.warning(
                "payment_refund_amount_mismatch",
                order_id=str(order.id),
                provider=provider_name,
                refund_reference=event.refund_reference,
                expected=str(amount),
                received=str(event.amount),
            )
            return "ignored", None
    elif event.amount is not None:
        amount = event.amount.quantize(CENT)
    else:
        amount = remaining
    if existing is None and amount > ZERO:
        existing = await uow.refunds.find_pending_for_amount(order.id, amount)
    if amount <= ZERO or amount > remaining:
        logger.warning(
            "payment_refund_amount_invalid",
            order_id=str(order.id),
            provider=provider_name,
            amount=str(amount),
            remaining=str(remaining),
        )
        return "ignored", None

    if existing is not None:
        refund = existing
        refund.status = RefundStatus.SUCCEEDED
        if event.refund_reference and refund.reference != event.refund_reference:
            other = await uow.refunds.get_by_provider_reference(
                provider_name, event.refund_reference
            )
            if other is None or other.id == refund.id:
                refund.reference = event.refund_reference
    else:
        refund = Refund(
            id=uuid.uuid4(),
            order_id=order.id,
            provider=provider_name,
            reference=event.refund_reference or f"webhook_{uuid.uuid4().hex}",
            amount=amount,
            currency=order.currency,
            status=RefundStatus.SUCCEEDED,
            reason="payment_webhook",
        )
        uow.refunds.add(refund)
    fully = _apply_refund_amount(order, amount, datetime.now(UTC))
    logger.info(
        "payment_refund_webhook_applied",
        order_id=str(order.id),
        refund_id=str(refund.id),
        provider=provider_name,
        amount=str(amount),
        fully_refunded=fully,
    )
    return ("refunded" if fully else "partially_refunded"), refund


async def _handle_late_payment_success(
    uow: UnitOfWork,
    order: Order,
    provider: PaymentProvider,
    event: PaymentEventData,
) -> tuple[str, Refund | None]:
    """Reconcile a payment captured after the order was already cancelled.

    The stock was already restored, so the captured amount is refunded at the
    provider using a deterministic idempotency key and the order becomes
    REFUNDED instead of being silently accepted without fulfillment.
    """
    logger.warning(
        "late_payment_for_cancelled_order",
        order_id=str(order.id),
        provider=provider.name,
        reference=event.reference,
    )
    if order.payment_reference is None:
        return "ignored", None
    if not provider.capabilities.supports_refund:
        logger.error(
            "late_payment_refund_unsupported",
            order_id=str(order.id),
            provider=provider.name,
        )
        raise AppError(
            "LATE_PAYMENT_REQUIRES_REFUND",
            "Payment captured for a cancelled order and provider cannot refund it",
            status_code=502,
        )
    key = f"late-payment:{order.id}"
    existing = await uow.refunds.get_by_order_idempotency(order.id, key)
    if existing is not None:
        if existing.status is RefundStatus.SUCCEEDED:
            return "ignored", None
        if existing.status is RefundStatus.PENDING:
            return "refund_pending", None
        refund = existing
        refund.status = RefundStatus.PENDING
        refund.reference = f"pending_{uuid.uuid4().hex}"
    else:
        refund_id = uuid.uuid4()
        refund = Refund(
            id=refund_id,
            order_id=order.id,
            provider=provider.name,
            reference=f"pending_{refund_id.hex}",
            amount=order.total.quantize(CENT),
            currency=order.currency,
            status=RefundStatus.PENDING,
            reason="late_payment_on_cancelled_order",
            idempotency_key=key,
        )
        uow.refunds.add(refund)

    amount = refund.amount.quantize(CENT)
    try:
        result = await _refund_payment(
            provider,
            reference=order.payment_reference,
            amount=amount,
            currency=order.currency,
            reason=refund.reason,
            idempotency_key=key,
        )
    except Exception:
        raise
    status = _normalize_refund_status(result.status)
    if status is RefundStatus.FAILED:
        PAYMENT_REFUNDS.labels(provider=provider.name, result="failed").inc()
        raise PaymentProviderError("Payment provider rejected the refund")
    try:
        _validate_refund_result(result, amount=amount, currency=order.currency)
    except PaymentProviderError:
        PAYMENT_REFUNDS.labels(provider=provider.name, result="error").inc()
        raise
    refund.reference = result.reference
    refund.status = status
    if status is RefundStatus.PENDING:
        PAYMENT_REFUNDS.labels(provider=provider.name, result="pending").inc()
        logger.info(
            "late_payment_refund_pending",
            order_id=str(order.id),
            refund_id=str(refund.id),
            provider=provider.name,
        )
        return "refund_pending", None
    fully = _apply_refund_amount(order, amount, datetime.now(UTC))
    PAYMENT_REFUNDS.labels(provider=provider.name, result="succeeded").inc()
    logger.info(
        "late_payment_refunded",
        order_id=str(order.id),
        refund_id=str(refund.id),
        provider=provider.name,
        amount=str(amount),
        fully_refunded=fully,
    )
    return ("refunded" if fully else "partially_refunded"), refund


async def handle_payment_webhook(
    uow: UnitOfWork,
    provider_name: str,
    payload: bytes,
    headers: Mapping[str, str],
) -> bool:
    requested_name = provider_name.strip().lower()
    get_provider_spec(requested_name)
    if requested_name != configured_provider_name():
        raise AppError(
            "PAYMENT_PROVIDER_MISMATCH",
            "Webhook endpoint does not match the configured payment provider",
            status_code=400,
        )
    provider = get_payment_provider(requested_name)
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
    if event.type is PaymentEventType.IGNORED:
        # Acknowledge unrelated or informational provider events without
        # requiring a matching order reference.
        await uow.commit()
        PAYMENT_WEBHOOKS.labels(provider=provider.name, result="ignored").inc()
        logger.info(
            "webhook_event_ignored",
            provider=provider.name,
            event_type=event.raw_type or str(event.type),
        )
        return True

    # Lock the order row so cancel/payment transitions serialize: the loser
    # re-reads the committed status and never restores stock twice.
    order = await uow.orders.get_by_payment_reference(event.reference, lock=True)
    if order is None:
        logger.warning("webhook_order_not_found", reference=event.reference)
        # Do not commit the event as processed: the provider must retry so a
        # transaction committing the order right after create_payment can win.
        raise ServiceUnavailableError(
            "WEBHOOK_ORDER_NOT_FOUND",
            "Order for payment reference not found; retry later",
        )
    annotate_current_span(
        **{
            "order.id": str(order.id),
            "order.number": order.number,
            "payment.provider": provider.name,
            "payment.event_type": str(event.type),
        }
    )
    if order.payment_provider.strip().lower() != provider.name.strip().lower():
        raise AppError(
            "PAYMENT_PROVIDER_MISMATCH",
            "Order was created with a different payment provider",
            status_code=400,
        )
    if event.currency and event.currency.strip().upper() != order.currency.strip().upper():
        raise AppError(
            "PAYMENT_CURRENCY_MISMATCH",
            "Webhook currency does not match the order",
            status_code=400,
        )
    if event.type is PaymentEventType.SUCCEEDED and event.amount is not None:
        if event.amount.quantize(CENT) != order.total.quantize(CENT):
            raise AppError(
                "PAYMENT_AMOUNT_MISMATCH",
                "Webhook amount does not match the order total",
                status_code=400,
            )

    refund: Refund | None = None
    if event.type is PaymentEventType.SUCCEEDED and order.status is OrderStatus.PENDING_PAYMENT:
        order.status = OrderStatus.PAID
        order.paid_at = datetime.now(UTC)
        ORDERS_PAID.labels(currency=order.currency).inc()
        outcome = "paid"
    elif event.type is PaymentEventType.SUCCEEDED and order.status is OrderStatus.CANCELLED:
        outcome, refund = await _handle_late_payment_success(uow, order, provider, event)
    elif event.type is PaymentEventType.FAILED and order.status is OrderStatus.PENDING_PAYMENT:
        order.status = OrderStatus.CANCELLED
        order.cancelled_at = datetime.now(UTC)
        await _restore_stock(uow, order, "payment_failed")
        outcome = "failed"
    elif event.type is PaymentEventType.REFUNDED and (
        order.status in REFUNDABLE_STATUSES or order.status is OrderStatus.CANCELLED
    ):
        outcome, refund = await _handle_refund_webhook(uow, order, provider.name, event)
    elif event.type is PaymentEventType.REFUND_FAILED and (
        order.status in REFUNDABLE_STATUSES or order.status is OrderStatus.CANCELLED
    ):
        outcome, refund = await _handle_refund_failed_webhook(uow, order, provider.name, event)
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
    elif outcome in {"refunded", "partially_refunded"} and refund is not None:
        data = _refund_event_payload(order, refund)
        await webhook_service.emit_event(
            uow,
            user_id=order.user_id,
            event=WebhookEventType.PAYMENT_REFUNDED,
            data=data,
        )
        if outcome == "refunded":
            await webhook_service.emit_event(
                uow,
                user_id=order.user_id,
                event=WebhookEventType.ORDER_REFUNDED,
                data=data,
            )
    await uow.commit()
    PAYMENT_WEBHOOKS.labels(provider=provider.name, result=outcome).inc()
    return True


async def update_order_status(uow: UnitOfWork, order_id: uuid.UUID, target: OrderStatus) -> Order:
    order = await uow.orders.get_for_update(order_id)
    if order is None:
        raise NotFoundError("ORDER_NOT_FOUND", "Order not found")
    if target is OrderStatus.REFUNDED:
        raise ConflictError(
            "REFUND_ENDPOINT_REQUIRED",
            "Use the refund endpoint to refund an order",
        )
    if target is order.status:
        return order
    if target not in _TRANSITIONS[order.status]:
        raise ConflictError(
            "INVALID_STATUS_TRANSITION",
            f"Cannot transition from {order.status.value} to {target.value}",
        )
    if target is OrderStatus.CANCELLED:
        if order.payment_reference:
            provider = get_payment_provider(order.payment_provider)
            await _cancel_payment(provider, order.payment_reference)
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
