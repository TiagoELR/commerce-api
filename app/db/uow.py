"""Unit of Work: one transactional boundary per request."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.addresses import AddressRepository
from app.repositories.api_keys import ApiKeyRepository
from app.repositories.audit import AuditLogRepository
from app.repositories.cart import CartRepository
from app.repositories.catalog import CategoryRepository, ProductRepository
from app.repositories.coupons import CouponRepository
from app.repositories.idempotency import IdempotencyRepository, StockMovementRepository
from app.repositories.orders import OrderRepository, PaymentEventRepository
from app.repositories.outbox import OutboxRepository
from app.repositories.refunds import RefundRepository
from app.repositories.tokens import (
    EmailVerificationTokenRepository,
    PasswordResetTokenRepository,
    RefreshTokenRepository,
)
from app.repositories.users import UserRepository
from app.repositories.webhooks import WebhookEndpointRepository


class UnitOfWork:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.users = UserRepository(session)
        self.refresh_tokens = RefreshTokenRepository(session)
        self.email_tokens = EmailVerificationTokenRepository(session)
        self.password_reset_tokens = PasswordResetTokenRepository(session)
        self.addresses = AddressRepository(session)
        self.api_keys = ApiKeyRepository(session)
        self.categories = CategoryRepository(session)
        self.products = ProductRepository(session)
        self.carts = CartRepository(session)
        self.orders = OrderRepository(session)
        self.payment_events = PaymentEventRepository(session)
        self.refunds = RefundRepository(session)
        self.coupons = CouponRepository(session)
        self.idempotency = IdempotencyRepository(session)
        self.stock_movements = StockMovementRepository(session)
        self.outbox = OutboxRepository(session)
        self.audit = AuditLogRepository(session)
        self.webhook_endpoints = WebhookEndpointRepository(session)

    async def commit(self) -> None:
        await self.session.commit()

    async def rollback(self) -> None:
        await self.session.rollback()

    async def flush(self) -> None:
        await self.session.flush()
