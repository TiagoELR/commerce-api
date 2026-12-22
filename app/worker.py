"""Outbox worker: delivers queued e-mails with retry and graceful shutdown."""

from __future__ import annotations

import argparse
import asyncio
import signal

import structlog
from prometheus_client import start_http_server

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.core.observability import (
    configure_observability,
    shutdown_observability,
    worker_service_name,
)
from app.db.session import dispose_engine
from app.services.outbox import dispatch_batch

logger = structlog.get_logger(__name__)


async def run(*, once: bool = False) -> None:
    configure_logging()
    settings = get_settings()
    configure_observability(service_name=worker_service_name(settings))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    if not once:
        try:
            start_http_server(settings.worker_metrics_port)
        except OSError:
            logger.warning("worker_metrics_unavailable", port=settings.worker_metrics_port)
        else:
            logger.info("worker_metrics_started", port=settings.worker_metrics_port)

    logger.info(
        "worker_started",
        poll_seconds=settings.outbox_poll_seconds,
        batch_size=settings.outbox_batch_size,
    )
    try:
        while not stop.is_set():
            try:
                processed = await dispatch_batch()
            except Exception:
                logger.exception("worker_batch_failed")
                if once:
                    raise
                processed = 0
            if once:
                break
            if processed == 0:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=settings.outbox_poll_seconds)
                except TimeoutError:
                    pass
    finally:
        try:
            shutdown_observability()
        except Exception:
            logger.exception("worker_observability_shutdown_failed")
        try:
            await dispose_engine()
        except Exception:
            logger.exception("worker_engine_dispose_failed")
        logger.info("worker_stopped")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.worker")
    parser.add_argument("--once", action="store_true", help="Drain one batch and exit (cron/debug)")
    args = parser.parse_args(argv)
    asyncio.run(run(once=args.once))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
