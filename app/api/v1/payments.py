"""Payment provider discovery (capabilities only, never credentials)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.deps import require_scope
from app.core.rate_limit import api_key_limiter
from app.models.enums import ApiScope
from app.models.user import User
from app.payments.registry import configured_provider_name, list_providers
from app.schemas.payment import PaymentCapabilitiesRead, PaymentProviderRead

router = APIRouter(prefix="/payments", tags=["payments"], dependencies=[Depends(api_key_limiter)])


@router.get("/providers", response_model=list[PaymentProviderRead])
async def list_payment_providers(
    _user: Annotated[User, Depends(require_scope(ApiScope.PAYMENTS_READ))],
) -> list[PaymentProviderRead]:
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
