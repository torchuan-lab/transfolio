#!/usr/bin/env python3
"""Validate package, MCP registry, agent plugin, and release tag metadata."""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path

CANONICAL_VERSION_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:(?P<pre>a|b|rc)[1-9][0-9]*)?$"
)


def _require_plugin_name(manifest: dict[str, object], field: str) -> None:
    if manifest.get("name") != "transfolio":
        raise ValueError(f'{field}.name must be "transfolio"')


def _read_plugin_manifest(repo_root: Path, filename: str) -> dict[str, object]:
    try:
        manifest = json.loads((repo_root / filename).read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{filename}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ValueError(f"{filename} must be a JSON object")
    _require_plugin_name(manifest, filename)
    return manifest


def _marketplace_plugin(repo_root: Path, filename: str) -> dict[str, object]:
    plugins = _read_plugin_manifest(repo_root, filename).get("plugins")
    if not isinstance(plugins, list) or not plugins or not isinstance(plugins[0], dict):
        raise ValueError(f"{filename}.plugins must start with a plugin object")
    _require_plugin_name(plugins[0], f"{filename}.plugins[0]")
    return plugins[0]


def _require_plugin_version(
    manifest: dict[str, object], field: str, version: str
) -> None:
    if manifest.get("version") != version:
        raise ValueError(f"{field}.version does not match pyproject.toml ({version})")


def _resolve_plugin_directory(repo_root: Path, value: object, field: str) -> Path:
    if (
        not isinstance(value, str)
        or not value.startswith("./")
        or ".." in Path(value).parts
    ):
        raise ValueError(f'{field} must be a relative directory starting with "./" without ".."')
    directory = (repo_root / value).resolve()
    if not directory.is_relative_to(repo_root) or not directory.is_dir():
        raise ValueError(f"{field} must point to an existing directory inside the repository")
    return directory


def _validate_agent_plugins(repo_root: Path, version: str) -> None:
    codex_manifest_path = ".codex-plugin/plugin.json"
    codex = _read_plugin_manifest(repo_root, codex_manifest_path)
    _require_plugin_version(codex, codex_manifest_path, version)
    skills_field = f"{codex_manifest_path}.skills"
    skills = _resolve_plugin_directory(repo_root, codex.get("skills"), skills_field)
    if skills != repo_root / "skills":
        raise ValueError(f"{skills_field} must point to the shared skills directory")
    for name in ("capture", "briefing", "digest", "llm-wiki"):
        relative_skill = f"{name}/SKILL.md"
        skill = (skills / relative_skill).resolve()
        if not skill.is_relative_to(skills) or not skill.is_file():
            raise ValueError(f"{skills_field} is missing a bundled {relative_skill}")

    codex_marketplace_path = ".agents/plugins/marketplace.json"
    codex_entry = _marketplace_plugin(repo_root, codex_marketplace_path)
    source = codex_entry.get("source")
    source_field = f"{codex_marketplace_path}.plugins[0].source"
    if not isinstance(source, dict) or source.get("source") != "local":
        raise ValueError(f'{source_field} must be an object with source "local"')
    plugin_root = _resolve_plugin_directory(repo_root, source.get("path"), f"{source_field}.path")
    if plugin_root != repo_root:
        raise ValueError(f"{source_field}.path must point to the root containing {codex_manifest_path}")

    claude_manifest_path = ".claude-plugin/plugin.json"
    claude = _read_plugin_manifest(repo_root, claude_manifest_path)
    _require_plugin_version(claude, claude_manifest_path, version)

    claude_marketplace_path = ".claude-plugin/marketplace.json"
    claude_entry = _marketplace_plugin(repo_root, claude_marketplace_path)
    entry_field = f"{claude_marketplace_path}.plugins[0]"
    _require_plugin_version(claude_entry, entry_field, version)
    if claude_entry.get("source") != "./":
        raise ValueError(f'{entry_field}.source must be "./"')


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
    version_match = CANONICAL_VERSION_RE.fullmatch(version)
    if version_match is None:
        raise ValueError(
            f"pyproject.toml project version {version!r} must use canonical PEP 440 format (X.Y.Z or X.Y.ZaN/X.Y.ZbN/X.Y.ZrcN)"
        )
    is_prerelease = bool(version_match.group("pre"))
    required_tag = f"preview/v{version}" if is_prerelease else f"v{version}"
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
    if manifest.get("name") != "io.github.torchuan-lab/transfolio":
        raise ValueError('server.json name must be "io.github.torchuan-lab/transfolio"')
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
    if "mcp-name: io.github.torchuan-lab/transfolio" not in readme:
        raise ValueError('README.md is missing "mcp-name: io.github.torchuan-lab/transfolio"')

    _validate_agent_plugins(repo_root, version)

    if expected_tag is not None and expected_tag != required_tag:
        raise ValueError(f"tag mismatch: expected {required_tag}, got {expected_tag}")

    return {
        "version": version,
        "description_length": len(description),
        "is_prerelease": is_prerelease,
    }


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
