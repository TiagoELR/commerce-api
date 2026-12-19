"""Prometheus business metrics and database pool gauges."""

from __future__ import annotations

from typing import Any

from prometheus_client import REGISTRY, Counter, Gauge, Histogram, Info
from prometheus_client.metrics_core import GaugeMetricFamily

API_INFO = Info("commerce_api", "API build information")

ORDERS_CREATED = Counter(
    "commerce_orders_created_total",
    "Orders created since process start",
    ["currency"],
)
ORDERS_PAID = Counter(
    "commerce_orders_paid_total",
    "Orders transitioned to paid",
    ["currency"],
)
CHECKOUT_ATTEMPTS = Counter(
    "commerce_checkout_attempts_total",
    "Checkout attempts by outcome",
    ["result"],
)
ORDER_VALUE = Histogram(
    "commerce_order_value",
    "Order total amount",
    ["currency"],
    buckets=(10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000),
)
PAYMENT_WEBHOOKS = Counter(
    "commerce_payment_webhooks_total",
    "Payment webhooks by provider and outcome",
    ["provider", "result"],
)
PAYMENT_REFUNDS = Counter(
    "commerce_payment_refunds_total",
    "Payment refund attempts by provider and outcome",
    ["provider", "result"],
)
AUTH_REQUESTS = Counter(
    "commerce_auth_requests_total",
    "Authentication requests by action and outcome",
    ["action", "result"],
)
OUTBOX_MESSAGES = Counter(
    "commerce_outbox_messages_total",
    "Outbox delivery outcomes",
    ["topic", "result"],
)
OUTBOX_BACKLOG = Gauge(
    "commerce_outbox_backlog",
    "Outbox messages by status after a dispatch cycle",
    ["status"],
)
WEBHOOK_DELIVERIES = Counter(
    "commerce_webhook_deliveries_total",
    "Outgoing webhook delivery attempts by event and outcome",
    ["event", "result"],
)
WEBHOOK_DELIVERY_DURATION = Histogram(
    "commerce_webhook_delivery_duration_seconds",
    "Outgoing webhook delivery attempt duration",
    ["event"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0),
)


class _DBPoolCollector:
    """Expose SQLAlchemy pool stats without pulling in a second exporter."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    def collect(self):
        gauge = GaugeMetricFamily(
            "commerce_db_pool_connections",
            "SQLAlchemy connection pool state",
            labels=["state"],
        )
        for state, value in (
            ("size", self._pool.size()),
            ("checked_out", self._pool.checkedout()),
            # SQLAlchemy reports negative overflow when the pool is underused.
            ("overflow", max(self._pool.overflow(), 0)),
        ):
            gauge.add_metric([state], float(value))
        yield gauge


def register_db_pool_metrics(pool: Any) -> None:
    try:
        REGISTRY.register(_DBPoolCollector(pool))
    except ValueError:  # already registered (e.g. app factory called twice)
        pass


def set_api_info(version: str, environment: str) -> None:
    API_INFO.info({"version": version, "environment": environment})
