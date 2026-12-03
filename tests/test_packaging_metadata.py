"""Offline consistency checks for PyPI and Official MCP Registry metadata."""
import json
import pathlib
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
        self.assertEqual(self.manifest["repository"]["url"], "https://github.com/tonylt/transfolio")
        self.assertEqual(self.package["registryType"], "pypi")
        self.assertEqual(self.package["identifier"], "transfolio")
        self.assertEqual(self.package["runtimeHint"], "uvx")
        self.assertEqual(self.package["transport"]["type"], "stdio")
        args = self.package["packageArguments"]
        self.assertTrue(any(arg.get("type") == "positional" and arg.get("value") == "mcp" for arg in args))
        self.assertTrue(any(arg.get("type") == "named" and arg.get("name") == "--profile" and arg.get("choices") == ["reader", "bridge", "full"] for arg in args))
        env = self.package["environmentVariables"]
        vault = next(item for item in env if item["name"] == "TRANSFOLIO_VAULT")
        self.assertFalse(vault["isSecret"])
        self.assertIn("mcp-name: io.github.tonylt/transfolio", self.readme)

    def test_project_urls_present(self):
        urls = self.project["urls"]
        for key in ("Homepage", "Repository", "Issues", "Changelog"):
            self.assertIn(key, urls)


if __name__ == "__main__":
    unittest.main()
