"""Payment provider abstraction."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal
from typing import Any


@dataclass(frozen=True, slots=True)
class PaymentIntent:
    reference: str
    client_secret: str
    status: str


@dataclass(frozen=True, slots=True)
class PaymentEventData:
    id: str
    type: str
    reference: str
    raw: dict[str, Any]


class PaymentProvider(ABC):
    name: str

    @abstractmethod
    async def create_payment(
        self,
        *,
        order_number: str,
        amount: Decimal,
        currency: str,
        customer_email: str,
    ) -> PaymentIntent: ...

    @abstractmethod
    def parse_webhook(self, payload: bytes, signature: str | None) -> PaymentEventData: ...
