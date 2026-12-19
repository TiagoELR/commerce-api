"""Import all models so metadata and Alembic autogenerate see them."""

from app.db.base import Base
from app.models.api_key import ApiKey
from app.models.audit import AuditLog
from app.models.cart import Cart, CartItem
from app.models.catalog import Category, Product
from app.models.coupon import Coupon, CouponRedemption
from app.models.idempotency import IdempotencyKey, StockMovement
from app.models.order import Order, OrderItem, PaymentEvent
from app.models.outbox import OutboxMessage
from app.models.refund import Refund
from app.models.user import (
    Address,
    EmailVerificationToken,
    PasswordResetToken,
    RefreshToken,
    User,
)
from app.models.webhook import WebhookEndpoint

__all__ = [
    "Address",
    "ApiKey",
    "AuditLog",
    "Base",
    "Cart",
    "CartItem",
    "Category",
    "Coupon",
    "CouponRedemption",
    "EmailVerificationToken",
    "IdempotencyKey",
    "Order",
    "OrderItem",
    "OutboxMessage",
    "PasswordResetToken",
    "PaymentEvent",
    "Product",
    "Refund",
    "RefreshToken",
    "StockMovement",
    "User",
    "WebhookEndpoint",
]
