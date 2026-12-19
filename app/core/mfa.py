"""TOTP (RFC 6238) helpers implemented with the standard library."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

DEFAULT_PERIOD = 30
DEFAULT_DIGITS = 6


def generate_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _decode_secret(secret: str) -> bytes:
    normalized = secret.strip().replace(" ", "").upper()
    padding = "=" * ((8 - len(normalized) % 8) % 8)
    try:
        return base64.b32decode(normalized + padding)
    except (ValueError, TypeError) as exc:
        raise ValueError("invalid TOTP secret") from exc


def totp_code(
    secret: str,
    *,
    timestamp: int | None = None,
    period: int = DEFAULT_PERIOD,
    digits: int = DEFAULT_DIGITS,
) -> str:
    moment = int(time.time() if timestamp is None else timestamp)
    counter = moment // period
    digest = hmac.new(_decode_secret(secret), struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{binary % (10**digits):0{digits}d}"


def verify_totp_step(
    secret: str | None,
    code: str | None,
    *,
    timestamp: int | None = None,
    period: int = DEFAULT_PERIOD,
    digits: int = DEFAULT_DIGITS,
    valid_window: int = 1,
) -> int | None:
    """Return the matched TOTP time-step counter, or ``None`` when invalid."""
    if not secret or not code:
        return None
    cleaned = code.strip().replace(" ", "")
    if len(cleaned) != digits or not cleaned.isdigit():
        return None
    moment = int(time.time() if timestamp is None else timestamp)
    try:
        for offset in range(-valid_window, valid_window + 1):
            candidate_timestamp = moment + offset * period
            candidate = totp_code(
                secret,
                timestamp=candidate_timestamp,
                period=period,
                digits=digits,
            )
            if hmac.compare_digest(candidate, cleaned):
                return candidate_timestamp // period
    except ValueError:
        return None
    return None


def verify_totp(
    secret: str | None,
    code: str | None,
    *,
    timestamp: int | None = None,
    period: int = DEFAULT_PERIOD,
    digits: int = DEFAULT_DIGITS,
    valid_window: int = 1,
) -> bool:
    return (
        verify_totp_step(
            secret,
            code,
            timestamp=timestamp,
            period=period,
            digits=digits,
            valid_window=valid_window,
        )
        is not None
    )


def provisioning_uri(secret: str, email: str, *, issuer: str = "commerce-api") -> str:
    label = quote(f"{issuer}:{email}", safe="")
    return (
        f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}"
        f"&algorithm=SHA1&digits={DEFAULT_DIGITS}&period={DEFAULT_PERIOD}"
    )
