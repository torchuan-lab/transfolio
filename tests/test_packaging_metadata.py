"""Offline consistency checks for PyPI and Official MCP Registry metadata."""
import json
import pathlib
import subprocess
import sys
import tomllib
import unittest

from knowledge_wiki import __version__

ROOT = pathlib.Path(__file__).resolve().parents[1]


class PackagingMetadataTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
