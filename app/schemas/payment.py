"""Payment provider discovery schemas."""

from __future__ import annotations

from pydantic import BaseModel


class PaymentCapabilitiesRead(BaseModel):
    supports_refund: bool
    supports_partial_refund: bool
    supports_pix: bool
    webhook_signature_header: str


class PaymentProviderRead(BaseModel):
    name: str
    configured: bool
    capabilities: PaymentCapabilitiesRead
