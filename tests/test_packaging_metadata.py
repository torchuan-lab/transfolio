"""Offline checks for package, MCP registry, and agent plugin metadata."""
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

from knowledge_wiki import __version__
from knowledge_wiki.hardware import load_model_presets

ROOT = pathlib.Path(__file__).resolve().parents[1]


class PackagingMetadataTests(unittest.TestCase):
    def test_model_presets_are_packaged(self):
        metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(metadata["tool"]["setuptools"]["package-data"]["knowledge_wiki"], ["data/*.json"])
        self.assertEqual(len(load_model_presets()["tiers"]), 6)
    @classmethod
    def setUpClass(cls):
        cls.project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
        cls.manifest = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
        cls.package = cls.manifest["packages"][0]
        cls.readme = (ROOT / "README.md").read_text(encoding="utf-8")

    def test_versions_match(self):
        self.assertEqual(self.project["version"], __version__)
        self.assertEqual(self.project["version"], self.manifest["version"])
        self.assertEqual(self.project["version"], self.package["version"])

    def test_registry_manifest_contract(self):
        self.assertEqual(self.manifest["$schema"], "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json")
        self.assertEqual(self.manifest["name"], "io.github.torchuan-lab/transfolio")
        self.assertGreater(len(self.manifest["description"]), 0)
        self.assertLessEqual(len(self.manifest["description"]), 100)
        self.assertEqual(self.manifest["repository"]["url"], "https://github.com/torchuan-lab/transfolio")
        self.assertEqual(self.package["registryType"], "pypi")
        # VS Code inserts --index-url before the package identifier, which must follow --from.
        self.assertNotIn("registryBaseUrl", self.package)
        self.assertEqual(self.package["identifier"], "transfolio")
        self.assertEqual(self.package["runtimeHint"], "uvx")
        self.assertEqual(self.package["transport"]["type"], "stdio")
        args = self.package["packageArguments"]
        runtime = [arg["value"] for arg in self.package["runtimeArguments"] if arg["type"] == "positional"]
        self.assertEqual(runtime, ["--from"])
        self.assertEqual([arg["value"] for arg in args if arg["type"] == "positional"], ["folio", "mcp"])
        self.assertEqual(self.project["scripts"], {"folio": "knowledge_wiki.cli:main"})
        self.assertTrue(any(arg.get("type") == "named" and arg.get("name") == "--profile" and arg.get("choices") == ["reader", "bridge", "full"] for arg in args))
        env = self.package["environmentVariables"]
        vault = next(item for item in env if item["name"] == "TRANSFOLIO_VAULT")
        self.assertFalse(vault["isSecret"])
        self.assertIn("mcp-name: io.github.torchuan-lab/transfolio", self.readme)

    def test_project_urls_present(self):
        urls = self.project["urls"]
        for key in ("Homepage", "Repository", "Issues", "Changelog"):
            self.assertIn(key, urls)

    def test_release_metadata_script(self):
        script = ROOT / "scripts" / "check_release_metadata.py"
        version = self.project["version"]
        is_prerelease = bool(re.search(r"(a|b|rc)[1-9][0-9]*$", version))
        required_tag = f"preview/v{version}" if is_prerelease else f"v{version}"
        commands = (
            [sys.executable, str(script)],
            [sys.executable, str(script), "--tag", required_tag],
        )
        for command in commands:
            with self.subTest(command=command):
                result = subprocess.run(
                    command, cwd=ROOT, capture_output=True, text=True, timeout=20
                )
                self.assertEqual(result.returncode, 0, result.stderr)

        result = subprocess.run(
            [sys.executable, str(script), "--tag", "v9.9.9"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertNotEqual(result.returncode, 0)

    def _run_metadata_check_for_version(self, version, tag=None):
        files = (
            "pyproject.toml",
            "server.json",
            "README.md",
            "src/knowledge_wiki/__init__.py",
            ".codex-plugin/plugin.json",
            ".agents/plugins/marketplace.json",
            ".claude-plugin/plugin.json",
            ".claude-plugin/marketplace.json",
        )
        with tempfile.TemporaryDirectory() as directory:
            repo = pathlib.Path(directory) / "repo"
            for filename in files:
                destination = repo / filename
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / filename, destination)
            shutil.copytree(ROOT / "skills", repo / "skills")

            pyproject = (repo / "pyproject.toml").read_text(encoding="utf-8")
            pyproject = re.sub(
                r'(?m)^(version\s*=\s*)"[^"]+"$',
                lambda match: f'{match.group(1)}"{version}"',
                pyproject,
                count=1,
            )
            (repo / "pyproject.toml").write_text(pyproject, encoding="utf-8")
            (repo / "src/knowledge_wiki/__init__.py").write_text(
                f'__version__ = "{version}"\n', encoding="utf-8"
            )
            manifest = json.loads((repo / "server.json").read_text(encoding="utf-8"))
            manifest["version"] = version
            manifest["packages"][0]["version"] = version
            (repo / "server.json").write_text(json.dumps(manifest), encoding="utf-8")
            for filename in (".codex-plugin/plugin.json", ".claude-plugin/plugin.json"):
                manifest = json.loads((repo / filename).read_text(encoding="utf-8"))
                manifest["version"] = version
                (repo / filename).write_text(json.dumps(manifest), encoding="utf-8")
            marketplace = repo / ".claude-plugin/marketplace.json"
            manifest = json.loads(marketplace.read_text(encoding="utf-8"))
            manifest["plugins"][0]["version"] = version
            marketplace.write_text(json.dumps(manifest), encoding="utf-8")

            command = [
                sys.executable,
                str(ROOT / "scripts/check_release_metadata.py"),
                "--repo-root",
                str(repo),
            ]
            if tag is not None:
                command.extend(("--tag", tag))
            return subprocess.run(
                command, cwd=ROOT, capture_output=True, text=True, timeout=20
            )

    def test_release_metadata_script_binds_tags_to_version_stage(self):
        cases = (
            ("0.1.0rc2", "preview/v0.1.0rc2", 0, None),
            ("0.1.0rc2", "v0.1.0rc2", 1, "tag mismatch: expected preview/v0.1.0rc2"),
            ("0.1.0", "v0.1.0", 0, None),
            ("0.1.0", "preview/v0.1.0", 1, "tag mismatch: expected v0.1.0"),
        )
        for version, tag, expected_returncode, expected_error in cases:
            with self.subTest(version=version, tag=tag):
                result = self._run_metadata_check_for_version(version, tag)
                self.assertEqual(result.returncode, expected_returncode, result.stderr)
                if expected_error is not None:
                    self.assertIn(expected_error, result.stderr)

    def test_release_metadata_script_rejects_noncanonical_versions(self):
        for version in ("0.1.0-rc2", "0.01.0", "0.1.0rc0"):
            with self.subTest(version=version):
                result = self._run_metadata_check_for_version(version)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("canonical PEP 440 format", result.stderr)

    def test_release_metadata_script_rejects_invalid_agent_metadata(self):
        codex_plugin = ".codex-plugin/plugin.json"
        codex_marketplace = ".agents/plugins/marketplace.json"
        claude_plugin = ".claude-plugin/plugin.json"
        claude_marketplace = ".claude-plugin/marketplace.json"
        cases = (
            (codex_plugin, {"name": "other"}, f"{codex_plugin}.name"),
            (codex_plugin, {"version": "0.0.0"}, f"{codex_plugin}.version"),
            (codex_plugin, {"skills": "./missing/"}, f"{codex_plugin}.skills"),
            (
                "skills/briefing/SKILL.md",
                None,
                f"{codex_plugin}.skills is missing a bundled briefing/SKILL.md",
            ),
            (
                "skills/digest/SKILL.md",
                None,
                f"{codex_plugin}.skills is missing a bundled digest/SKILL.md",
            ),
            (codex_marketplace, {"plugins": []}, f"{codex_marketplace}.plugins"),
            (
                codex_marketplace,
                {"plugins": [{"name": "other"}]},
                f"{codex_marketplace}.plugins[0].name",
            ),
            (
                codex_marketplace,
                {
                    "plugins": [
                        {"name": "transfolio", "source": {"source": "local", "path": "./../"}}
                    ]
                },
                f"{codex_marketplace}.plugins[0].source.path must be a relative directory",
            ),
            (
                codex_marketplace,
                {
                    "plugins": [
                        {"name": "transfolio", "source": {"source": "local", "path": "./skills/"}}
                    ]
                },
                f"{codex_marketplace}.plugins[0].source.path must point to the root containing",
            ),
            (claude_plugin, {"version": "0.0.0"}, f"{claude_plugin}.version"),
            (
                claude_marketplace,
                {"plugins": [{"name": "transfolio", "version": "0.0.0", "source": "./"}]},
                f"{claude_marketplace}.plugins[0].version",
            ),
            (
                claude_marketplace,
                {
                    "plugins": [
                        {"name": "transfolio", "version": self.project["version"], "source": "./skills/"}
                    ]
                },
                f"{claude_marketplace}.plugins[0].source",
            ),
        )
        files = (
            "pyproject.toml",
            "server.json",
            "README.md",
            "src/knowledge_wiki/__init__.py",
            codex_plugin,
            codex_marketplace,
            claude_plugin,
            claude_marketplace,
        )
        for filename, changes, diagnostic in cases:
            with self.subTest(diagnostic=diagnostic), tempfile.TemporaryDirectory() as directory:
                repo = pathlib.Path(directory) / "repo"
                for path in files:
                    destination = repo / path
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(ROOT / path, destination)
                shutil.copytree(ROOT / "skills", repo / "skills")
                target = repo / filename
                if changes is None:
                    target.unlink()
                else:
                    manifest = json.loads(target.read_text(encoding="utf-8"))
                    manifest.update(changes)
                    target.write_text(json.dumps(manifest), encoding="utf-8")
                result = subprocess.run(
                    [
                        sys.executable,
                        str(ROOT / "scripts" / "check_release_metadata.py"),
                        "--repo-root",
                        str(repo),
                    ],
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(diagnostic, result.stderr)


if __name__ == "__main__":
    unittest.main()
