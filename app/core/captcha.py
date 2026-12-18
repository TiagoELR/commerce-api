"""Optional bot protection for register/login (Turnstile or hCaptcha)."""

from __future__ import annotations

import asyncio
import json
import urllib.parse
import urllib.request

import structlog

from app.core.config import get_settings
from app.core.errors import AppError, ServiceUnavailableError

logger = structlog.get_logger(__name__)

_VERIFY_URLS = {
    "turnstile": "https://challenges.cloudflare.com/turnstile/v0/siteverify",
    "hcaptcha": "https://hcaptcha.com/siteverify",
}


def _post_form(url: str, payload: dict[str, str]) -> dict[str, object]:
    data = urllib.parse.urlencode(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST")  # noqa: S310 - fixed HTTPS URL
    with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310 - fixed HTTPS URL
        body = response.read().decode("utf-8")
    parsed = json.loads(body)
    return parsed if isinstance(parsed, dict) else {}


async def verify_captcha(token: str | None, *, remote_ip: str | None = None) -> None:
    """Validate a captcha token when CAPTCHA_PROVIDER is enabled."""
    settings = get_settings()
    if settings.captcha_provider == "none":
        return
    if not token:
        raise AppError("CAPTCHA_REQUIRED", "Captcha token is required", status_code=400)
    payload = {
        "secret": settings.captcha_secret.get_secret_value(),
        "response": token,
    }
    if remote_ip:
        payload["remoteip"] = remote_ip
    url = _VERIFY_URLS[settings.captcha_provider]
    try:
        result = await asyncio.to_thread(_post_form, url, payload)
    except Exception as exc:
        logger.warning(
            "captcha_verification_unavailable",
            provider=settings.captcha_provider,
            error=str(exc),
        )
        raise ServiceUnavailableError(
            "CAPTCHA_UNAVAILABLE", "Captcha verification is temporarily unavailable"
        ) from exc
    if not result.get("success"):
        logger.info("captcha_rejected", provider=settings.captcha_provider)
        raise AppError("CAPTCHA_FAILED", "Captcha verification failed", status_code=400)
