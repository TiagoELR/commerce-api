"""Environment-driven feature flags for progressive rollout."""

from __future__ import annotations

import structlog

from app.core.config import get_settings

logger = structlog.get_logger(__name__)


def is_feature_enabled(name: str, *, default: bool = False) -> bool:
    enabled = get_settings().feature_flags.get(name, default)
    logger.debug("feature_flag_checked", flag=name, enabled=enabled)
    return enabled
