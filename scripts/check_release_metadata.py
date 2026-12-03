#!/usr/bin/env python3
"""Validate metadata shared by package, MCP registry, and release tags."""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from pathlib import Path


def validate_release_metadata(
    repo_root: Path, *, expected_tag: str | None = None
) -> dict[str, object]:
    """Validate release metadata and return its normalized summary."""
    repo_root = Path(repo_root).resolve()
    sys.path.insert(0, str(repo_root / "src"))

    project = tomllib.loads(
        (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    ).get("project", {})
    if project.get("name") != "transfolio":
        raise ValueError('pyproject.toml project name must be "transfolio"')
    version = project.get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError("pyproject.toml project version must be non-empty")
    urls = project.get("urls", {})
    for key in ("Homepage", "Repository", "Issues", "Changelog"):
        if not urls.get(key):
            raise ValueError(f'pyproject.toml project.urls is missing "{key}"')

    from knowledge_wiki import __version__

    if __version__ != version:
        raise ValueError(
            f"package version mismatch: pyproject.toml={version}, __version__={__version__}"
        )

    manifest = json.loads((repo_root / "server.json").read_text(encoding="utf-8"))
    if manifest.get("name") != "io.github.tonylt/transfolio":
        raise ValueError('server.json name must be "io.github.tonylt/transfolio"')
    if manifest.get("version") != version:
        raise ValueError("server.json version does not match pyproject.toml")
    packages = manifest.get("packages")
    if not isinstance(packages, list) or not packages:
        raise ValueError("server.json packages must contain at least one package")
    if packages[0].get("version") != version:
        raise ValueError("server.json packages[0].version does not match pyproject.toml")
    description = manifest.get("description")
    if not isinstance(description, str) or not 1 <= len(description) <= 100:
        raise ValueError("server.json description must contain between 1 and 100 characters")

    readme = (repo_root / "README.md").read_text(encoding="utf-8")
    if "mcp-name: io.github.tonylt/transfolio" not in readme:
        raise ValueError('README.md is missing "mcp-name: io.github.tonylt/transfolio"')

    if expected_tag and expected_tag != f"v{version}":
        raise ValueError(f"tag mismatch: expected v{version}, got {expected_tag}")

    return {"version": version, "description_length": len(description)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root", type=Path, default=Path(__file__).resolve().parents[1]
    )
    parser.add_argument("--tag", default=None)
    args = parser.parse_args()
    try:
        result = validate_release_metadata(args.repo_root, expected_tag=args.tag)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError, tomllib.TOMLDecodeError) as exc:
        print(f"Metadata check failed: {exc}", file=sys.stderr)
        return 1
    print(
        "Metadata check passed: transfolio "
        f"{result['version']} (description={result['description_length']}/100 chars)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
