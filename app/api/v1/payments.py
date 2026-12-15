"""Payment provider discovery (capabilities only, never credentials)."""

from __future__ import annotations

from fastapi import APIRouter

from app.api.deps import CurrentUser
from app.payments.registry import configured_provider_name, list_providers
from app.schemas.payment import PaymentCapabilitiesRead, PaymentProviderRead

router = APIRouter(prefix="/payments", tags=["payments"])


@router.get("/providers", response_model=list[PaymentProviderRead])
async def list_payment_providers(_user: CurrentUser) -> list[PaymentProviderRead]:
    """List registered providers so clients can adapt checkout (Pix, redirect...)."""
    default = configured_provider_name()
    return [
        PaymentProviderRead(
            name=spec.name,
            configured=spec.name == default,
            capabilities=PaymentCapabilitiesRead(
                supports_refund=spec.capabilities.supports_refund,
                supports_partial_refund=spec.capabilities.supports_partial_refund,
                supports_pix=spec.capabilities.supports_pix,
                webhook_signature_header=spec.capabilities.webhook_signature_header,
            ),
        )
        for spec in list_providers()
    ]
