"""Transactional e-mail delivery (console for local, SMTP for deployed envs)."""

from __future__ import annotations

import asyncio
import smtplib
import ssl
from email.message import EmailMessage
from urllib.parse import quote

import structlog

from app.core.circuit_breaker import CircuitBreaker, CircuitOpenError
from app.core.config import Settings, get_settings

logger = structlog.get_logger(__name__)

_smtp_breaker: CircuitBreaker | None = None
_smtp_breaker_settings: tuple[int, float] | None = None


def get_smtp_breaker(settings: Settings) -> CircuitBreaker:
    global _smtp_breaker, _smtp_breaker_settings
    key = (settings.circuit_breaker_failure_threshold, settings.circuit_breaker_recovery_seconds)
    if _smtp_breaker is None or _smtp_breaker_settings != key:
        _smtp_breaker = CircuitBreaker(
            "smtp",
            failure_threshold=settings.circuit_breaker_failure_threshold,
            recovery_seconds=settings.circuit_breaker_recovery_seconds,
        )
        _smtp_breaker_settings = key
    return _smtp_breaker


def reset_smtp_breaker() -> None:
    global _smtp_breaker, _smtp_breaker_settings
    _smtp_breaker = None
    _smtp_breaker_settings = None


def _build_message(to: str, subject: str, body: str) -> EmailMessage:
    settings = get_settings()
    message = EmailMessage()
    message["From"] = settings.email_from
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)
    return message


def _send_smtp(message: EmailMessage) -> None:
    settings = get_settings()
    context = ssl.create_default_context()
    with smtplib.SMTP(
        settings.smtp_host, settings.smtp_port, timeout=settings.smtp_timeout_seconds
    ) as smtp:
        if settings.smtp_starttls:
            smtp.starttls(context=context)
        if settings.smtp_user:
            smtp.login(settings.smtp_user, settings.smtp_password.get_secret_value())
        smtp.send_message(message)


async def send_email(to: str, subject: str, body: str) -> None:
    settings = get_settings()
    if settings.email_backend == "console":
        # Never log the body: verification/reset e-mails contain bearer links.
        logger.info("email_console_backend", to=to, subject=subject, body_length=len(body))
        return
    breaker = get_smtp_breaker(settings)
    if not breaker.allow():
        logger.warning("email_circuit_open")
        raise CircuitOpenError("SMTP circuit breaker is open")
    message = _build_message(to, subject, body)
    try:
        await asyncio.to_thread(_send_smtp, message)
    except Exception:
        breaker.record_failure()
        raise
    else:
        breaker.record_success()


async def send_verification_email(to: str, token: str) -> None:
    link = f"{get_settings().frontend_url}/verify-email?token={quote(token, safe='')}"
    await send_email(
        to,
        "Confirme seu e-mail",
        f"Bem-vindo! Confirme seu e-mail acessando: {link}\n\nO link expira em 24 horas.",
    )


async def send_password_reset_email(to: str, token: str) -> None:
    link = f"{get_settings().frontend_url}/reset-password?token={quote(token, safe='')}"
    await send_email(
        to,
        "Recuperação de senha",
        f"Redefina sua senha acessando: {link}\n\nSe não foi você, ignore esta mensagem.",
    )
