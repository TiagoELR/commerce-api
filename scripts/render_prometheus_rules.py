"""Render native Prometheus rules from the PrometheusRule CRD for the local stack."""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "deploy" / "observability" / "prometheus-rules.yaml"
TARGET = ROOT / "deploy" / "observability" / "prometheus-rules-local.yaml"


def render() -> str:
    document = yaml.safe_load(SOURCE.read_text(encoding="utf-8"))
    groups = document["spec"]["groups"]
    header = (
        "# Native Prometheus rules derived from prometheus-rules.yaml for the\n"
        "# local platform stack (loaded directly by Prometheus).\n"
        "# Regenerate with: make observability-rules\n"
    )
    return header + yaml.safe_dump({"groups": groups}, sort_keys=False, allow_unicode=True)


def main() -> int:
    TARGET.write_text(render(), encoding="utf-8")
    print(f"wrote {TARGET}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
