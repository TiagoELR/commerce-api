"""Write a deterministic OpenAPI snapshot (used by CI's breaking-change gate)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.main import app  # noqa: E402

DEFAULT_TARGET = ROOT / "docs" / "openapi.json"


def render() -> str:
    schema = app.openapi()
    return json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] == "--check":
        target = Path(args[1]) if len(args) > 1 else DEFAULT_TARGET
        if not target.exists() or target.read_text(encoding="utf-8") != render():
            print(f"{target} is out of date; run `make openapi`", file=sys.stderr)
            return 1
        return 0
    target = Path(args[0]) if args else DEFAULT_TARGET
    target.write_text(render(), encoding="utf-8")
    print(f"wrote {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
