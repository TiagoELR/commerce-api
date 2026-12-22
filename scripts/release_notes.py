"""Validate a release tag and render release notes from CHANGELOG.md.

Used by the ``release`` job in CI. The tag must match ``project.version`` in
``pyproject.toml`` and the changelog must contain a non-empty section for that
version, preventing accidental releases without notes.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _project_version(pyproject: Path) -> str:
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    version = data.get("project", {}).get("version")
    if not isinstance(version, str) or not version:
        raise ValueError(f"project.version not found in {pyproject}")
    return version


def _changelog_section(changelog: Path, version: str) -> str:
    text = changelog.read_text(encoding="utf-8")
    heading = re.search(rf"^## \[{re.escape(version)}\].*$", text, flags=re.MULTILINE)
    if heading is None:
        raise ValueError(f"section '## [{version}]' not found in {changelog}")
    rest = text[heading.end() :]
    next_heading = re.search(r"^## \[", rest, flags=re.MULTILINE)
    body = rest[: next_heading.start()] if next_heading else rest
    body = body.strip()
    if not body:
        raise ValueError(f"changelog section '## [{version}]' is empty")
    return body


def render(tag: str, version: str, body: str, image_ref: str | None) -> str:
    lines = [f"# Commerce API {tag}", ""]
    if image_ref:
        lines.extend([f"Imagem: `{image_ref}`", ""])
    lines.extend([body, ""])
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True, help="Release tag, e.g. v0.1.0")
    parser.add_argument("--pyproject", type=Path, default=ROOT / "pyproject.toml")
    parser.add_argument("--changelog", type=Path, default=ROOT / "CHANGELOG.md")
    parser.add_argument("--image-ref", help="Optional immutable image reference")
    parser.add_argument("--output", type=Path, help="Write notes to file instead of stdout")
    args = parser.parse_args(argv)

    try:
        version = _project_version(args.pyproject)
        expected_tag = f"v{version}"
        if args.tag != expected_tag:
            raise ValueError(
                f"tag {args.tag!r} does not match pyproject version {version!r} "
                f"(expected {expected_tag!r})"
            )
        body = _changelog_section(args.changelog, version)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    notes = render(args.tag, version, body, args.image_ref)
    if args.output:
        args.output.write_text(notes, encoding="utf-8")
    else:
        print(notes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
