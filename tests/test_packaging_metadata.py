"""Offline checks for package, MCP registry, and agent plugin metadata."""
import json
import pathlib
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
        self.assertEqual(self.manifest["name"], "io.github.tonylt/transfolio")
        self.assertGreater(len(self.manifest["description"]), 0)
        self.assertLessEqual(len(self.manifest["description"]), 100)
        self.assertEqual(self.manifest["repository"]["url"], "https://github.com/tonylt/transfolio")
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
        self.assertIn("mcp-name: io.github.tonylt/transfolio", self.readme)

    def test_project_urls_present(self):
        urls = self.project["urls"]
        for key in ("Homepage", "Repository", "Issues", "Changelog"):
            self.assertIn(key, urls)

    def test_release_metadata_script(self):
        script = ROOT / "scripts" / "check_release_metadata.py"
        version = self.project["version"]
        commands = (
            [sys.executable, str(script)],
            [sys.executable, str(script), "--tag", f"v{version}"],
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
