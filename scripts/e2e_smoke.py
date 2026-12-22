"""End-to-end smoke test against a running API container.

Drives the public HTTP contract with real Postgres/Redis dependencies: health
probes, catalog, admin product creation, customer cart + idempotent checkout,
signed payment webhook, full refund, refresh-token rotation/reuse detection and
Prometheus metrics. Accounts are created beforehand by ``scripts/seed_load.py``.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys
import uuid
from typing import Any

import httpx

API = "/api/v1"


def _expect(response: httpx.Response, status: int, context: str) -> Any:
    if response.status_code != status:
        raise RuntimeError(
            f"{context}: expected HTTP {status}, got {response.status_code}: {response.text}"
        )
    if "json" in response.headers.get("content-type", ""):
        return response.json()
    return response.text


def _login(client: httpx.Client, email: str, password: str) -> dict[str, Any]:
    response = client.post(
        f"{API}/auth/login",
        json={"email": email, "password": password},
    )
    return _expect(response, 200, f"login {email}")


def _auth(tokens: dict[str, Any]) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def _signed_webhook(secret: str, event: dict[str, Any]) -> tuple[bytes, dict[str, str]]:
    payload = json.dumps(event, separators=(",", ":")).encode()
    signature = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    return payload, {
        "X-Webhook-Signature": signature,
        "Content-Type": "application/json",
    }


def run(args: argparse.Namespace) -> None:
    suffix = uuid.uuid4().hex[:8]
    with httpx.Client(base_url=args.base_url, timeout=args.timeout) as client:
        live = _expect(client.get("/health/live"), 200, "health live")
        assert live["status"] == "ok", live

        ready = _expect(client.get("/health/ready"), 200, "health ready")
        assert ready["status"] == "ok", ready
        assert ready["checks"] == {"database": "ok", "redis": "ok"}, ready

        root = _expect(client.get("/"), 200, "root")
        assert root["health"] == "/health/ready", root

        catalog = _expect(client.get(f"{API}/products"), 200, "list products")
        assert "items" in catalog and "total" in catalog, catalog

        admin_tokens = _login(client, args.admin_email, args.password)
        customer_tokens = _login(client, args.customer_email, args.password)
        admin = _auth(admin_tokens)
        customer = _auth(customer_tokens)

        product = _expect(
            client.post(
                f"{API}/admin/products",
                headers=admin,
                json={
                    "name": f"E2E Widget {suffix}",
                    "sku": f"E2E-{suffix}",
                    "description": "Container E2E smoke product",
                    "price": "42.50",
                    "stock": 5,
                },
            ),
            201,
            "create product",
        )
        assert product["price"] == "42.50", product
        assert product["stock"] == 5, product

        detail = _expect(client.get(f"{API}/products/{product['slug']}"), 200, "catalog detail")
        assert detail["id"] == product["id"], detail

        cart = _expect(
            client.post(
                f"{API}/cart/items",
                headers=customer,
                json={"product_id": product["id"], "quantity": 2},
            ),
            201,
            "add to cart",
        )
        assert cart["subtotal"] == "85.00", cart
        assert cart["total_items"] == 2, cart

        order_payload = {
            "shipping_address": {
                "recipient": "E2E Customer",
                "line1": "Rua do Teste 1",
                "city": "Sao Paulo",
                "state": "SP",
                "postal_code": "01000-000",
                "country": "BR",
            }
        }
        idempotency_key = f"e2e-{suffix}"
        headers = {**customer, "Idempotency-Key": idempotency_key}
        order = _expect(
            client.post(f"{API}/orders", headers=headers, json=order_payload),
            201,
            "checkout",
        )
        assert order["status"] == "pending_payment", order
        assert order["total"] == "85.00", order
        assert order["payment_reference"], order
        assert order["payment_client_secret"], order

        replay = _expect(
            client.post(f"{API}/orders", headers=headers, json=order_payload),
            201,
            "idempotent checkout replay",
        )
        assert replay["id"] == order["id"], replay

        event = {
            "id": f"evt_e2e_{suffix}",
            "type": "payment.succeeded",
            "data": {"reference": order["payment_reference"], "amount": order["total"]},
        }
        payload, webhook_headers = _signed_webhook(args.webhook_secret, event)
        _expect(
            client.post(
                f"{API}/webhooks/payments/fake",
                content=payload,
                headers=webhook_headers,
            ),
            200,
            "payment webhook",
        )
        duplicate = _expect(
            client.post(
                f"{API}/webhooks/payments/fake",
                content=payload,
                headers=webhook_headers,
            ),
            200,
            "duplicate payment webhook",
        )
        assert "ignored" in duplicate["detail"], duplicate

        paid = _expect(
            client.get(f"{API}/orders/{order['id']}", headers=customer),
            200,
            "order after webhook",
        )
        assert paid["status"] == "paid", paid
        assert paid["paid_at"] is not None, paid

        refund = _expect(
            client.post(
                f"{API}/admin/orders/{order['id']}/refund",
                headers=admin,
                json={"reason": "e2e smoke"},
            ),
            201,
            "refund order",
        )
        assert refund["status"] == "succeeded", refund
        assert refund["amount"] == "85.00", refund

        refunded = _expect(
            client.get(f"{API}/orders/{order['id']}", headers=customer),
            200,
            "order after refund",
        )
        assert refunded["status"] == "refunded", refunded
        assert refunded["refunded_amount"] == "85.00", refunded
        assert refunded["refunded_at"] is not None, refunded

        refresh = _expect(
            client.post(
                f"{API}/auth/refresh",
                json={"refresh_token": customer_tokens["refresh_token"]},
            ),
            200,
            "refresh token",
        )
        me = _expect(
            client.get(f"{API}/users/me", headers=_auth(refresh)),
            200,
            "current user",
        )
        assert me["email"] == args.customer_email, me

        reuse = client.post(
            f"{API}/auth/refresh",
            json={"refresh_token": customer_tokens["refresh_token"]},
        )
        reuse_body = _expect(reuse, 401, "refresh token reuse")
        assert reuse_body["code"] == "REFRESH_TOKEN_REUSED", reuse_body

        metrics = _expect(client.get("/metrics"), 200, "metrics")
        assert "commerce_" in metrics, "missing commerce metrics"
        assert "http_requests_total" in metrics, "missing HTTP metrics"

        _expect(
            client.post(
                f"{API}/auth/logout",
                headers=_auth(refresh),
                json={"refresh_token": refresh["refresh_token"]},
            ),
            204,
            "logout",
        )

    print(
        f"e2e smoke passed: product={product['slug']} order={order['number']} "
        f"refund={refund['reference']}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the container E2E smoke test")
    parser.add_argument(
        "--base-url",
        default=os.environ.get("E2E_BASE_URL", "http://127.0.0.1:8000"),
    )
    parser.add_argument(
        "--customer-email",
        default=os.environ.get("E2E_CUSTOMER_EMAIL", "load-user-001@load.example.com"),
    )
    parser.add_argument(
        "--admin-email",
        default=os.environ.get("E2E_ADMIN_EMAIL", "load-admin@load.example.com"),
    )
    parser.add_argument(
        "--password",
        default=os.environ.get("E2E_PASSWORD", "Load-Test-Password-123"),
    )
    parser.add_argument(
        "--webhook-secret",
        default=os.environ.get("PAYMENT_WEBHOOK_SECRET"),
    )
    parser.add_argument("--timeout", type=float, default=15.0)
    args = parser.parse_args(argv)
    if not args.webhook_secret:
        print("PAYMENT_WEBHOOK_SECRET or --webhook-secret is required", file=sys.stderr)
        return 2
    try:
        run(args)
    except (AssertionError, RuntimeError, httpx.HTTPError) as exc:
        print(f"e2e smoke failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
