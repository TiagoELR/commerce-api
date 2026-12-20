"""Validate rendered overlay ConfigMaps against the application's settings guardrails.

The Kubernetes manifests are only as safe as the runtime configuration they
render to. This script builds each application overlay with kustomize, extracts
``commerce-api-config`` and feeds it to :class:`app.core.config.Settings`
together with synthetic secret values (never real credentials). It fails if an
overlay would make the API refuse to start (for example a wildcard
``ALLOWED_HOSTS`` in a hardened environment or ``PAYMENT_PROVIDER=fake`` in
production).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

from app.core.config import Settings

ROOT = Path(__file__).resolve().parents[1]
OVERLAYS = ("local", "staging", "production")
JSON_FIELDS = {
    "allowed_hosts",
    "cors_origins",
    "jwt_keys",
    "feature_flags",
    "payment_provider_options",
}
# Synthetic values used only to satisfy the fail-closed secret checks. These are
# not credentials and must never be deployed.
SYNTHETIC_SECRETS = {
    "secret_key": "manifest-check-secret-key-not-a-real-credential",
    "payment_webhook_secret": "manifest-check-webhook-secret-not-real",
    "jwt_keys": json.dumps({"v1": "manifest-check-jwt-key-not-a-real-credential"}),
    "payment_provider_options": json.dumps(
        {
            "api_key": "snd_test_manifest_check_placeholder",
            "api_base": "https://hyperswitch.example.com",
        }
    ),
}


def _kustomize() -> str:
    candidate = os.environ.get("KUSTOMIZE", "kustomize")
    resolved = shutil.which(candidate)
    if resolved is None:
        raise RuntimeError(
            f"{candidate!r} not found in PATH; install kustomize or set "
            "KUSTOMIZE=/path/to/kustomize"
        )
    return resolved


def _render_config(environment: str) -> dict[str, Any]:
    manifest = subprocess.run(  # noqa: S603 - resolved binary, fixed arguments
        [_kustomize(), "build", str(ROOT / "deploy" / "k8s" / "overlays" / environment)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    documents = [doc for doc in yaml.safe_load_all(manifest) if doc]
    for document in documents:
        if (
            document.get("kind") == "ConfigMap"
            and document.get("metadata", {}).get("name") == "commerce-api-config"
        ):
            return dict(document.get("data", {}))
    raise RuntimeError(f"commerce-api-config ConfigMap not found in overlay {environment}")


def _settings_kwargs(environment: str) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    for key, value in _render_config(environment).items():
        field = key.lower()
        if field in JSON_FIELDS and isinstance(value, str):
            kwargs[field] = json.loads(value)
        else:
            kwargs[field] = value
    for key, value in SYNTHETIC_SECRETS.items():
        if key in JSON_FIELDS and isinstance(value, str):
            kwargs[key] = json.loads(value)
        else:
            kwargs[key] = value
    return kwargs


def main() -> int:
    failures: list[str] = []
    for environment in OVERLAYS:
        try:
            settings = Settings(_env_file=None, **_settings_kwargs(environment))
        except Exception as exc:  # noqa: BLE001 - report every overlay, not only the first
            failures.append(f"{environment}: {exc}")
            print(f"FAIL {environment}: {exc}", file=sys.stderr)
        else:
            print(
                f"ok   {environment}: env={settings.environment} "
                f"hosts={settings.allowed_hosts} provider={settings.payment_provider}"
            )
    if failures:
        print(f"{len(failures)} overlay(s) would fail startup.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
