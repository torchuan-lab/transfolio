"""Tests for zero-dependency local MCP stdio server, installer MCP wiring, and fast-fail DNS diagnostics."""

from __future__ import annotations

import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import URLError

from knowledge_wiki.adapters.arxiv import ArxivAdapter
from knowledge_wiki.adapters.base import (
    _ValidatingRedirectHandler,
    is_network_restricted_error,
    validate_http_url,
)
from knowledge_wiki.adapters.rss_podcast import RssPodcastAdapter
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.feed_sync import inbox_updates_file
from knowledge_wiki.installer import (
    _render_shim,
    build_agent_launch_plan,
    install_cli_shims,
    register_mcp_servers,
    render_mcp_client_config,
    run_doctor,
    unregister_mcp_servers,
)
from knowledge_wiki.mcp_server import (
    KnowledgeWikiMcpServer,
    serve_stdio,
)
from knowledge_wiki.proposals import (
    create_revert_proposal,
    list_proposals,
    prepare_ingest,
    review_proposal,
    seal_proposal,
)
from knowledge_wiki.publish import publish_proposal
from knowledge_wiki.query import vault_status
from knowledge_wiki.vault import (
    init_vault,
    load_vault,
    resolve_vault_path,
    run_git,
)

PKG_ROOT = Path(__file__).resolve().parents[1]


class TestMcpProfilesAndExtensions(unittest.TestCase):
    def test_safe_http_url_rejects_local_and_non_http_targets(self):
        for url in (
            "file:///etc/hosts", "ftp://example.test/file", "http://127.0.0.1:8000/",
            "http://localhost/", "http://169.254.169.254/latest/meta-data/", "http://224.0.0.1/",
            "http://198.18.0.1/", "http://[2001::1]/", "http://nas.local/", "http://db.internal/",
        ):
            with self.subTest(url=url), self.assertRaises(URLError):
                validate_http_url(url)
        self.assertEqual(validate_http_url("http://127.0.0.1/", allow_private=True), "http://127.0.0.1/")

        # Public domains resolving via Clash/Surge TUN Fake-IP (198.18.0.0/15) or Teredo/dummy AAAA (2001::1)
        # alongside a public IPv4 must be allowed, while DNS rebinding to loopback/RFC1918 stays blocked.
        def _fake_addrinfo(ips):
            return [(2, 1, 6, "", (ip, 443)) for ip in ips]

        with mock.patch("knowledge_wiki.adapters.base.socket.getaddrinfo", return_value=_fake_addrinfo(["185.45.5.35", "2001::1"])):
            self.assertEqual(validate_http_url("https://www.youtube.com/api/timedtext"), "https://www.youtube.com/api/timedtext")
        with mock.patch("knowledge_wiki.adapters.base.socket.getaddrinfo", return_value=_fake_addrinfo(["198.18.0.42"])):
            self.assertEqual(validate_http_url("https://www.youtube.com/api/timedtext"), "https://www.youtube.com/api/timedtext")
        for bad_ips in (["185.45.5.35", "127.0.0.1"], ["192.168.1.10"], ["10.0.0.5"], ["169.254.169.254"]):
            with (
                self.subTest(bad_ips=bad_ips),
                mock.patch("knowledge_wiki.adapters.base.socket.getaddrinfo", return_value=_fake_addrinfo(bad_ips)),
                self.assertRaises(URLError),
            ):
                validate_http_url("https://rebind.example.com/")

    def test_redirect_handler_blocks_file_and_private_redirects(self):
        from urllib.request import Request

        handler = _ValidatingRedirectHandler()
        request = Request("https://example.test/start")
        for target in ("file:///etc/hosts", "http://127.0.0.1/private"):
            with self.subTest(target=target), self.assertRaises(URLError):
                handler.redirect_request(request, None, 302, "Found", {}, target)

    def test_legacy_mcp_feed_sync_preserves_report_and_clipping_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "vault"
            init_vault(root)
            vault = load_vault(root)
            notes = vault.notes_dir / "clippings"
            notes.mkdir(parents=True)
            clip = notes / "private-marker.md"
            clip.write_text("Local clipping receipt.")
            server = KnowledgeWikiMcpServer(default_vault=root, profile="bridge")
            response = server.call_tool("wiki_feed_sync", {})
            result = json.loads(response["content"][0]["text"])
            self.assertTrue(result["ok"])
            self.assertEqual(result["data"]["inbox_report_path"], str(inbox_updates_file(vault)))
            self.assertNotIn("private-marker", json.dumps(result))
            self.assertFalse(list(vault.source_registry_dir.glob("*.json")))
            self.assertEqual(clip.read_text(), "Local clipping receipt.")

    def test_mcp_profiles_refuse_digest_command_backend(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "vault"
            init_vault(root)
            config = load_vault(root).config_path
            raw = json.loads(config.read_text(encoding="utf-8"))
            raw["auto_digest"] = {"enabled": True, "backend": "command", "command_template": "echo ok"}
            config.write_text(json.dumps(raw), encoding="utf-8")
            bridge = KnowledgeWikiMcpServer(default_vault=root, profile="bridge")
            result = bridge.call_tool("wiki_feed_sync", {"with_digest": True})
            self.assertTrue(result["isError"])
            self.assertEqual(json.loads(result["content"][0]["text"])["error_code"], ErrorCode.SCOPE_VIOLATION)
            full = KnowledgeWikiMcpServer(default_vault=root, profile="full")
            for tool, args in (
                ("wiki_feed_sync", {"digest_backend": "command"}),
                ("wiki_feed_sync", {"with_digest": True}),
                ("wiki_feed_digest_config", {"backend": "command", "command_env_vars": ["OPENAI_API_KEY"]}),
                ("wiki_feed_digest_config", {"command_env_vars": []}),
                ("wiki_feed_digest_config", {"backend": "command"}),
                ("wiki_feed_digest_config", {"command_template": "echo secret"}),
                ("wiki_feed_schedule", {"digest_backend": "command"}),
                ("wiki_feed_schedule", {"action": "install", "every": "6h", "with_digest": True}),
            ):
                with self.subTest(tool=tool, args=args):
                    result = full.call_tool(tool, args)
                    self.assertTrue(result["isError"])
                    self.assertEqual(json.loads(result["content"][0]["text"])["error_code"], ErrorCode.SCOPE_VIOLATION)
            for tool, args in (
                ("wiki_feed_sync", {"with_digest": True, "digest_backend": "auto"}),
                ("wiki_feed_schedule", {"action": "install", "every": "6h", "with_digest": True, "digest_backend": "auto", "load": False}),
            ):
                with self.subTest(tool=tool, args=args):
                    if tool == "wiki_feed_schedule":
                        with mock.patch(
                            "knowledge_wiki.mcp_server.install_feed_schedule",
                            return_value={"installed": True},
                        ):
                            result = full.call_tool(tool, args)
                    else:
                        result = full.call_tool(tool, args)
                    self.assertFalse(result["isError"])

    def test_vault_env_precedence_and_client_config_hints(self):
        old_transfolio = os.environ.pop("TRANSFOLIO_VAULT", None)
        old_kw = os.environ.pop("KW_VAULT", None)
        try:
            os.environ["TRANSFOLIO_VAULT"] = "/tmp/transfolio-vault"
            os.environ["KW_VAULT"] = "/tmp/kw-vault"
            self.assertEqual(resolve_vault_path(), Path("/tmp/transfolio-vault"))
            os.environ.pop("TRANSFOLIO_VAULT")
            self.assertEqual(resolve_vault_path(), Path("/tmp/kw-vault"))
        finally:
            os.environ.pop("TRANSFOLIO_VAULT", None)
            os.environ.pop("KW_VAULT", None)
            if old_transfolio is not None:
                os.environ["TRANSFOLIO_VAULT"] = old_transfolio
            if old_kw is not None:
                os.environ["KW_VAULT"] = old_kw
        desktop = render_mcp_client_config("claude-desktop")["config_path_hint"]
        cursor = render_mcp_client_config("cursor")["config_path_hint"]
        self.assertNotEqual(desktop, cursor)

    def test_read_only_resources_and_prompts_with_published_index(self):
        from knowledge_wiki.demo import create_demo_vault

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "demo"
            create_demo_vault(root)
            server = KnowledgeWikiMcpServer(default_vault=root, profile="reader")
            head_before = run_git(root, ["rev-parse", "HEAD"]).stdout.strip()
            state_before = run_git(root, ["status", "--porcelain", "--untracked-files=all"]).stdout
            index = server.handle_message({"id": 1, "method": "resources/read", "params": {"uri": "transfolio://index"}})
            self.assertIn("Local Inference Quantization", index["result"]["contents"][0]["text"])
            prompt = server.handle_message({"id": 2, "method": "prompts/get", "params": {"name": "transfolio_qa", "arguments": {"question": "What was measured?"}}})
            self.assertIn("What was measured?", prompt["result"]["messages"][0]["content"]["text"])
            self.assertEqual(run_git(root, ["rev-parse", "HEAD"]).stdout.strip(), head_before)
            self.assertEqual(run_git(root, ["status", "--porcelain", "--untracked-files=all"]).stdout, state_before)

    def test_prompts_get_rejects_blank_required_arguments(self):
        server = KnowledgeWikiMcpServer()
        for value in ("", "   ", "\t\n"):
            response = server.handle_message({"id": 1, "method": "prompts/get", "params": {"name": "transfolio_qa", "arguments": {"question": value}}})
            self.assertEqual(response["error"]["code"], -32602)

    def test_profiles_capabilities_resources_and_prompts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "vault"
            expected = {"bridge": 7, "reader": 9, "full": 27}
            schemas = {}
            for profile, count in expected.items():
                server = KnowledgeWikiMcpServer(default_vault=root, profile=profile)
                listed = server.handle_message({"id": 1, "method": "tools/list"})["result"]["tools"]
                self.assertEqual(len(listed), count)
                schemas[profile] = len(json.dumps(listed))
            self.assertLess(schemas["bridge"], schemas["full"] / 2)
            self.assertLess(schemas["reader"], schemas["full"] / 2)
            server = KnowledgeWikiMcpServer(default_vault=root, profile="reader")
            error = server.call_tool("wiki_prepare", {})
            payload = json.loads(error["content"][0]["text"])
            self.assertTrue(error["isError"])
            self.assertEqual(payload["error_code"], ErrorCode.INVALID_INPUT)
            self.assertEqual(payload["repair_hints"]["cli_alternative"], "folio prepare")
            for tool, arguments, command in (
                ("wiki_list_episodes", {}, "folio episodes"),
                ("wiki_feed_digest_config", {}, "folio feed digest-config"),
                ("wiki_feed_schedule", {}, "folio feed schedule status"),
                ("wiki_feed_schedule", {"action": "install"}, "folio feed schedule install"),
            ):
                with self.subTest(tool=tool, arguments=arguments):
                    error = server.call_tool(tool, arguments)
                    payload = json.loads(error["content"][0]["text"])
                    self.assertTrue(error["isError"])
                    self.assertEqual(payload["repair_hints"]["cli_alternative"], command)
            bridge = KnowledgeWikiMcpServer(default_vault=root, profile="bridge")
            error = bridge.call_tool("wiki_read_evidence", {})
            payload = json.loads(error["content"][0]["text"])
            self.assertTrue(error["isError"])
            self.assertEqual(payload["repair_hints"]["cli_alternative"], "folio evidence")
            caps = server.handle_message({"id": 2, "method": "initialize", "params": {}})["result"]["capabilities"]
            self.assertEqual(set(caps), {"tools", "resources", "prompts"})
            resources = server.handle_message({"id": 3, "method": "resources/list"})["result"]["resources"]
            self.assertEqual(len(resources), 2)
            self.assertEqual(server.handle_message({"id": 4, "method": "resources/read", "params": {"uri": "transfolio://status"}})["result"]["contents"][0]["mimeType"], "application/json")
            self.assertEqual(server.handle_message({"id": 5, "method": "resources/read", "params": {"uri": "bad"}})["error"]["code"], -32602)
            prompts = server.handle_message({"id": 6, "method": "prompts/list"})["result"]["prompts"]
            self.assertEqual({p["name"] for p in prompts}, {"transfolio_qa", "transfolio_capture", "transfolio_dream_check"})
            self.assertIn("published", server.handle_message({"id": 7, "method": "prompts/get", "params": {"name": "transfolio_qa", "arguments": {"question": "q"}}})["result"]["messages"][0]["content"]["text"])
            self.assertEqual(server.handle_message({"id": 8, "method": "prompts/get", "params": {"name": "transfolio_qa"}})["error"]["code"], -32602)

    def test_print_config_cli_profiles(self):
        for client, expected in (("claude-desktop", "reader"), ("codex", "bridge")):
            proc = subprocess.run([sys.executable, "-m", "knowledge_wiki", "mcp", "--print-config", client, *( ["--uvx"] if client == "claude-desktop" else [])], cwd=PKG_ROOT, env={**os.environ, "PYTHONPATH": str(PKG_ROOT / "src")}, capture_output=True, text=True, timeout=20)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            data = json.loads(proc.stdout)["data"]
            self.assertEqual(data["profile"], expected)
            if client == "claude-desktop":
                self.assertEqual(data["command"], "uvx")
                self.assertEqual(data["args"], ["--from", "transfolio", "folio", "mcp", "--profile", "reader"])

    def test_local_mcp_config_uses_folio_or_module_with_a_legacy_invocation(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve()
            bin_dir = home / "bin"
            bin_dir.mkdir()
            legacy = bin_dir / "wiki"
            legacy.write_text(_render_shim(sys.executable, PKG_ROOT / "src"), encoding="utf-8")
            legacy.chmod(0o755)

            with mock.patch.dict(os.environ, {"KW_WIKI_BIN": str(legacy)}):
                config = render_mcp_client_config("codex", home_dir=home, bin_dir=bin_dir, argv0=str(legacy))
                self.assertEqual(config["command"], sys.executable)
                self.assertEqual(config["args"], ["-m", "knowledge_wiki", "mcp", "--profile", "bridge"])
                self.assertEqual(config["env"], {"PYTHONPATH": str(PKG_ROOT / "src")})

                shim = install_cli_shims(bin_dir=bin_dir)
                config = render_mcp_client_config("codex", home_dir=home, bin_dir=bin_dir, argv0=str(legacy))
                self.assertEqual(config["command"], shim["path"])
                self.assertEqual(config["args"], ["mcp", "--profile", "bridge"])

    def test_installer_rejects_invalid_mcp_profile(self):
        with self.assertRaises(WikiError) as register_error:
            register_mcp_servers([], mcp_profile="invalid")
        self.assertEqual(register_error.exception.error_code, ErrorCode.INVALID_INPUT)
        with tempfile.TemporaryDirectory() as td:
            vault = Path(td) / "vault"
            vault.mkdir()
            (vault / ".knowledge-wiki").mkdir()
            (vault / ".knowledge-wiki" / "config.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(WikiError) as launch_error:
                build_agent_launch_plan(vault_path=vault, mcp_profile="invalid")
            self.assertEqual(launch_error.exception.error_code, ErrorCode.INVALID_INPUT)
SAMPLE_ABS_HTML = """<!doctype html>
<html><head>
<meta name="citation_title" content="Local MCP Capture Paper" />
<meta name="citation_author" content="Ada Lovelace" />
<meta name="citation_date" content="2026/01/15" />
<meta name="citation_online_date" content="2026/01/16" />
<meta name="citation_arxiv_id" content="2601.12345" />
<meta name="citation_pdf_url" content="https://arxiv.org/pdf/2601.12345.pdf" />
<meta name="citation_abstract" content="A paper proving local MCP capture eliminates offline sandbox failures." />
</head><body>(cs.AI)</body></html>
"""


class TestMcpAndNetworkDiagnostics(unittest.TestCase):
    def _git_env(self, home: Path) -> dict[str, str]:
        home.mkdir(parents=True, exist_ok=True)
        cfg = home / ".gitconfig"
        cfg.write_text("[user]\n\tname = MCP Tester\n\temail = mcp@example.test\n", encoding="utf-8")
        env = dict(os.environ)
        env["HOME"] = str(home)
        env["CODEX_HOME"] = str(home / ".codex")
        env["GIT_CONFIG_GLOBAL"] = str(cfg)
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["PYTHONPATH"] = str(PKG_ROOT / "src")
        env.pop("KW_VAULT", None)
        return env

    def _init_temp_vault(self, root: Path) -> Path:
        home = root / "home"
        env = self._git_env(home)
        vault_dir = root / "vault"
        old_env = dict(os.environ)
        try:
            os.environ.update(env)
            init_vault(vault_dir, attachments_dir=root / "attachments")
        finally:
            os.environ.clear()
            os.environ.update(old_env)
        return vault_dir

    def test_network_restricted_detection_on_arxiv_and_rss(self) -> None:
        dns_err = URLError(socket.gaierror(8, "nodename nor servname provided, or not known"))
        self.assertTrue(is_network_restricted_error(dns_err))
        self.assertFalse(is_network_restricted_error(RuntimeError("HTTP 404 Not Found")))

        def offline_fetcher(_url: str, _timeout: int) -> bytes:
            raise URLError(socket.gaierror(8, "nodename nor servname provided, or not known"))

        with tempfile.TemporaryDirectory() as tmp:
            attach = Path(tmp) / "attachments"
            with self.assertRaises(WikiError) as ctx_arxiv:
                ArxivAdapter().capture(
                    "https://arxiv.org/abs/2505.17612",
                    attachments_dir=attach,
                    fetcher=offline_fetcher,
                )
            self.assertEqual(ctx_arxiv.exception.error_code, ErrorCode.FETCH_FAILED)
            self.assertTrue(ctx_arxiv.exception.repair_hints.get("network_restricted"))
            self.assertTrue(ctx_arxiv.exception.repair_hints.get("recommended_actions"))

            with self.assertRaises(WikiError) as ctx_rss:
                RssPodcastAdapter().capture(
                    "https://example.com/podcast/rss.xml",
                    attachments_dir=attach,
                    fetcher=offline_fetcher,
                )
            self.assertEqual(ctx_rss.exception.error_code, ErrorCode.FETCH_FAILED)
            self.assertTrue(ctx_rss.exception.repair_hints.get("network_restricted"))

    def test_mcp_stdio_ndjson_and_lsp_framing_with_capture_and_query(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault_dir = self._init_temp_vault(root)

            def fake_fetcher(url: str, _timeout: int) -> bytes:
                if "export.arxiv.org" in url:
                    raise RuntimeError("HTTP 403 Forbidden")
                if "/abs/" in url:
                    return SAMPLE_ABS_HTML.encode("utf-8")
                raise RuntimeError("HTML not available")

            # 1) Newline-delimited JSON (standard MCP stdio framing)
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "ping"},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "wiki_capture",
                        "arguments": {
                            "url": "https://arxiv.org/abs/2601.12345",
                            "vault": str(vault_dir),
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "wiki_sources", "arguments": {"vault": str(vault_dir)}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {
                        "name": "wiki_read_evidence",
                        "arguments": {
                            "source_id": "arxiv-2601.12345",
                            "start_line": 1,
                            "max_lines": 5,
                            "vault": str(vault_dir),
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": "wiki_show", "arguments": {"topic": "missing-topic", "vault": str(vault_dir)}},
                },
            ]
            in_buf = io.BytesIO(("\n".join(json.dumps(r) for r in requests) + "\n").encode("utf-8"))
            out_buf = io.BytesIO()
            rc = serve_stdio(default_vault=vault_dir, in_stream=in_buf, out_stream=out_buf, fetcher=fake_fetcher)
            self.assertEqual(rc, 0)

            responses = [json.loads(line) for line in out_buf.getvalue().decode("utf-8").splitlines() if line.strip()]
            self.assertEqual([r["id"] for r in responses], [1, 2, 3, 4, 5, 6, 7])
            self.assertEqual(responses[0]["result"]["protocolVersion"], "2025-03-26")
            self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "knowledge-wiki")
            tool_names = {t["name"] for t in responses[2]["result"]["tools"]}
            self.assertIn("wiki_capture", tool_names)
            self.assertIn("wiki_read_evidence", tool_names)
            self.assertIn("wiki_validate_digest", tool_names)

            cap_res = responses[3]["result"]
            self.assertFalse(cap_res["isError"])
            cap_payload = json.loads(cap_res["content"][0]["text"])
            self.assertTrue(cap_payload["ok"])
            self.assertEqual(cap_payload["data"]["source_id"], "arxiv-2601.12345")

            src_payload = json.loads(responses[4]["result"]["content"][0]["text"])
            self.assertEqual(src_payload["data"]["count"], 1)

            ev_res = responses[5]["result"]
            self.assertFalse(ev_res["isError"])
            ev_payload = json.loads(ev_res["content"][0]["text"])
            self.assertTrue(ev_payload["ok"])
            self.assertEqual(ev_payload["data"]["start_line"], 1)
            self.assertEqual(ev_payload["data"]["end_line"], 5)
            self.assertTrue(ev_payload["data"]["has_more"])
            self.assertEqual(ev_payload["data"]["next_start_line"], 6)
            self.assertIn("1: ---", ev_payload["data"]["numbered_content"])

            err_res = responses[6]["result"]
            self.assertTrue(err_res["isError"])
            err_payload = json.loads(err_res["content"][0]["text"])
            self.assertFalse(err_payload["ok"])

            # Verify CLI `folio evidence` pagination too.
            env = self._git_env(root / "home")
            cli_ev = subprocess.run(
                [sys.executable, "-m", "knowledge_wiki", "--vault", str(vault_dir), "evidence", "arxiv-2601.12345", "--start-line", "6", "--max-lines", "50"],
                capture_output=True,
                text=True,
                env=env,
                timeout=20,
            )
            self.assertEqual(cli_ev.returncode, 0, cli_ev.stderr)
            cli_ev_data = json.loads(cli_ev.stdout)["data"]
            self.assertEqual(cli_ev_data["start_line"], 6)
            self.assertIn("Local MCP Capture Paper", cli_ev_data["content"])

            # 2) Content-Length framing compatibility
            msg = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "wiki_topics", "arguments": {}}}).encode("utf-8")
            lsp_in = io.BytesIO(f"Content-Length: {len(msg)}\r\n\r\n".encode("ascii") + msg)
            lsp_out = io.BytesIO()
            rc2 = serve_stdio(default_vault=vault_dir, in_stream=lsp_in, out_stream=lsp_out)
            self.assertEqual(rc2, 0)
            raw_lsp = lsp_out.getvalue().decode("utf-8")
            self.assertTrue(raw_lsp.startswith("Content-Length:"))
            body = json.loads(raw_lsp.split("\r\n\r\n", 1)[1])
            self.assertEqual(body["id"], 9)
            self.assertEqual(json.loads(body["result"]["content"][0]["text"])["data"]["count"], 0)

    def test_wiki_mcp_cli_subprocess_handshake(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault_dir = self._init_temp_vault(root)
            env = self._git_env(root / "home")
            stdin_data = (
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
                + "\n"
                + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "wiki_topics", "arguments": {"vault": str(vault_dir)}}})
                + "\n"
            )
            proc = subprocess.run(
                [sys.executable, "-m", "knowledge_wiki", "mcp"],
                input=stdin_data,
                capture_output=True,
                text=True,
                env=env,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = [json.loads(l) for l in proc.stdout.splitlines() if l.strip()]
            self.assertEqual(len(lines), 2)
            self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "knowledge-wiki")
            self.assertEqual(json.loads(lines[1]["result"]["content"][0]["text"])["data"]["count"], 0)

    def test_mcp_registration_and_clean_uninstall_in_isolated_home(self) -> None:
        if not shutil.which("codex"):
            self.skipTest("codex CLI not installed in this environment")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()
            bin_dir = fake_home / ".local" / "bin"
            shim = install_cli_shims(bin_dir=bin_dir)

            reg = register_mcp_servers(["codex"], home_dir=fake_home, folio_bin=Path(shim["path"]))
            self.assertEqual(reg["registered"], ["codex"])
            self.assertEqual(reg["errors"], [])

            doc = run_doctor(home_dir=fake_home, bin_dir=bin_dir)
            codex_info = next(c for c in doc["mcp_clients"] if c["id"] == "codex")
            self.assertTrue(codex_info["registered"])
            self.assertTrue(codex_info["managed"])

            rem = unregister_mcp_servers(home_dir=fake_home)
            self.assertEqual(rem["removed_mcp"], ["codex"])

            # Registration replaces a retired launcher reference and binds the specified Vault.
            config_path = fake_home / ".codex" / "config.toml"
            config_path.write_text(
                '[mcp_servers.knowledge-wiki]\n'
                f'command = {json.dumps(str(bin_dir / "wiki"))}\n'
                'args = ["mcp"]\n',
                encoding="utf-8",
            )
            vault_dir = self._init_temp_vault(root / "bound")
            reg_bound = register_mcp_servers(
                ["codex"],
                home_dir=fake_home,
                folio_bin=Path(shim["path"]),
                vault_path=vault_dir,
            )
            self.assertEqual(reg_bound["registered"], ["codex"])
            self.assertEqual(reg_bound["vault_path"], str(vault_dir.resolve()))
            cfg_data = tomllib.loads(config_path.read_text(encoding="utf-8"))
            entry = cfg_data["mcp_servers"]["knowledge-wiki"]
            self.assertEqual(entry["command"], shim["path"])
            self.assertIn("--vault", entry["args"])
            self.assertIn(str(vault_dir.resolve()), entry["args"])
            self.assertLess(entry["args"].index("--vault"), entry["args"].index("mcp"))

            doc_bound = run_doctor(home_dir=fake_home, bin_dir=bin_dir)
            codex_bound = next(c for c in doc_bound["mcp_clients"] if c["id"] == "codex")
            self.assertTrue(codex_bound["registered"])
            self.assertTrue(codex_bound["managed"])

            rem_bound = unregister_mcp_servers(home_dir=fake_home)
            self.assertEqual(rem_bound["removed_mcp"], ["codex"])

            # Non-managed user MCP entry named knowledge-wiki must be preserved.
            foreign_folio = root / "other-bin" / "folio"
            foreign_folio.parent.mkdir()
            foreign_folio.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            foreign_folio.chmod(0o755)
            (fake_home / ".codex" / "config.toml").write_text(
                f'[mcp_servers.knowledge-wiki]\ncommand = "{foreign_folio}"\nargs = ["mcp"]\n',
                encoding="utf-8",
            )
            reg2 = register_mcp_servers(["codex"], home_dir=fake_home, folio_bin=Path(shim["path"]))
            self.assertEqual(reg2["registered"], [])
            self.assertEqual(len(reg2["skipped"]), 1)
            rem2 = unregister_mcp_servers(home_dir=fake_home)
            self.assertEqual(rem2["removed_mcp"], [])
            self.assertEqual(rem2["preserved_mcp"], ["codex"])

    def test_mcp_registration_recognizes_packaged_folio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            console = home / "tool-env" / "bin" / "folio"
            console.parent.mkdir(parents=True)
            launcher = f"#!{sys.executable}\nfrom knowledge_wiki.cli import main\n"
            console.write_text(launcher, encoding="utf-8")
            console.chmod(0o755)
            shim = home / ".local" / "bin" / "folio"
            shim.parent.mkdir(parents=True)
            shim.symlink_to(console)
            codex_config = home / ".codex" / "config.toml"
            codex_config.parent.mkdir()
            codex_config.write_text(
                '[mcp_servers.knowledge-wiki]\n'
                f'command = {json.dumps(str(shim))}\n'
                'args = ["mcp"]\n',
                encoding="utf-8",
            )
            codex = str(home / "codex")
            report = run_doctor(home_dir=home)
            entry = next(client for client in report["mcp_clients"] if client["id"] == "codex")
            self.assertTrue(entry["registered"])
            self.assertTrue(entry["managed"])

            completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
            with (
                mock.patch("knowledge_wiki.installer.shutil.which", return_value=codex),
                mock.patch("knowledge_wiki.installer.subprocess.run", return_value=completed) as run,
            ):
                vault = home / "vault"
                registered = register_mcp_servers(
                    ["codex"], home_dir=home, folio_bin=shim, vault_path=vault, mcp_profile="reader",
                )
                self.assertEqual(registered["registered"], ["codex"])
                self.assertEqual(
                    [call.args[0] for call in run.call_args_list],
                    [
                        [codex, "mcp", "remove", "knowledge-wiki"],
                        [
                            codex, "mcp", "add", "knowledge-wiki", "--", str(console),
                            "--vault", str(vault), "mcp", "--profile", "reader",
                        ],
                    ],
                )
                self.assertEqual(unregister_mcp_servers(home_dir=home)["removed_mcp"], ["codex"])
                self.assertEqual(run.call_args.args[0], [codex, "mcp", "remove", "knowledge-wiki"])

                # A namesake script with a comment about TransFolio is still unmanaged.
                console.write_text("#!/bin/sh\n# from knowledge_wiki.cli import main\n", encoding="utf-8")
                run.reset_mock()
                self.assertEqual(unregister_mcp_servers(home_dir=home)["preserved_mcp"], ["codex"])
                run.assert_not_called()

    def test_proposals_status_review_card_and_agent_launcher(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault_dir = self._init_temp_vault(root)
            env = self._git_env(root / "home")
            old_env = dict(os.environ)
            try:
                os.environ.update(env)
                vault = load_vault(vault_dir)

                # Import a local note and seal a proposal to inspect review_card, proposals, and status.
                src_file = root / "paper.md"
                src_file.write_text(
                    "Distilling agent trajectories into a 7B model improves retrieval accuracy by 9.4 percentage points.\n",
                    encoding="utf-8",
                )
                imp = subprocess.run(
                    [sys.executable, "-m", "knowledge_wiki", "--vault", str(vault_dir), "import", str(src_file), "--kind", "paper", "--source-id", "paper-a", "--public-safe"],
                    capture_output=True, text=True, env=env, timeout=20,
                )
                self.assertEqual(imp.returncode, 0, imp.stderr)
                ver = json.loads(imp.stdout)["data"]["version"]

                prep = prepare_ingest(vault, "agent-distill", ["paper-a"], title="Agent 蒸馏")
                cand = vault_dir / "library" / "cand.md"
                summ = vault_dir / "library" / "summ.md"
                cand.parent.mkdir(parents=True, exist_ok=True)
                cand.write_text(
                    "---\ntitle: Agent 蒸馏\nsummary: 小模型蒸馏提升检索准确率\ntags: [agent]\n---\n\n"
                    "轨迹蒸馏使 7B 模型检索准确率提升 9.4 个百分点 [S1]。\n\n"
                    "## 来源与引文\n\n"
                    f'- [S1] `paper-a` (`{ver}`): "Distilling agent trajectories into a 7B model improves retrieval accuracy by 9.4 percentage points."\n',
                    encoding="utf-8",
                )
                summ.write_text("首次入库 Agent 蒸馏主题，包含 7B 模型检索提升结论。\n", encoding="utf-8")

                sealed = seal_proposal(vault, prep["run_id"], cand, summ)
                card = sealed["review_card"]
                self.assertEqual(card["title"], "Agent 蒸馏")
                self.assertEqual(card["operation"], "ingest")
                self.assertTrue(card["is_new_topic"])
                self.assertEqual(card["citation_count"], 1)
                self.assertEqual([a["action"] for a in card["actions"]], ["approve", "amend", "reject"])

                # Pending list and vault status via both Python API and MCP server.
                pending = list_proposals(vault, status="pending")
                self.assertEqual(len(pending), 1)
                self.assertEqual(pending[0]["proposal_id"], sealed["proposal_id"])

                st = vault_status(vault)
                self.assertEqual(st["sources_count"], 1)
                self.assertEqual(st["topics_count"], 0)
                self.assertEqual(st["pending_proposals_count"], 1)

                mcp = KnowledgeWikiMcpServer(default_vault=vault_dir)
                mcp_props = json.loads(mcp.call_tool("wiki_proposals", {"status": "pending"})["content"][0]["text"])
                self.assertEqual(mcp_props["data"]["count"], 1)
                mcp_st = json.loads(mcp.call_tool("wiki_status", {})["content"][0]["text"])
                self.assertEqual(mcp_st["data"]["pending_proposals_count"], 1)

                # Publish then create revert proposal and verify high-risk delete_page card.
                pub = publish_proposal(vault, sealed["proposal_id"], 1, sealed["seal_sha256"])
                rev = create_revert_proposal(vault, pub["git_head"], reason="Verify revert card")
                rev_card = rev["review_card"]
                self.assertEqual(rev_card["operation"], "revert")
                self.assertEqual(rev_card["revert_action"], "delete_page")
                self.assertTrue(any("删除" in w for w in rev_card["warnings"]))
                self.assertEqual([a["action"] for a in rev_card["actions"]], ["approve", "reject"])

                rev_check = review_proposal(vault, rev["proposal_id"], revision=1)
                self.assertEqual(rev_check["review_card"]["proposal_id"], rev["proposal_id"])

                # Verify `folio agent` launch plan for both Codex and Claude Code.
                bin_dir = root / "bin"
                shim = install_cli_shims(bin_dir=bin_dir)
                codex_plan = build_agent_launch_plan(
                    vault_path=vault_dir,
                    tool="codex",
                    home_dir=root / "home",
                    bin_dir=bin_dir,
                    which_fn=lambda name: f"/usr/local/bin/{name}",
                )
                self.assertEqual(codex_plan["tool"], "codex")
                self.assertEqual(codex_plan["cwd"], str(vault_dir.resolve()))
                self.assertIn("-s", codex_plan["argv"])
                self.assertEqual(codex_plan["argv"][codex_plan["argv"].index("-s") + 1], "workspace-write")
                self.assertIn("sandbox_workspace_write.network_access=true", codex_plan["argv"])
                self.assertIn("--add-dir", codex_plan["argv"])
                self.assertEqual(codex_plan["argv"][codex_plan["argv"].index("--add-dir") + 1], str(vault_dir.resolve()))
                self.assertEqual(codex_plan["mcp_command"][0], str(Path(shim["path"]).resolve()))
                self.assertIn("--vault", codex_plan["mcp_command"])
                self.assertIn("--profile", codex_plan["mcp_command"])
                self.assertIn("bridge", codex_plan["mcp_command"])
                self.assertIn("TRANSFOLIO_VAULT", codex_plan["env_overrides"])
                self.assertIn("KW_VAULT", codex_plan["env_overrides"])
                self.assertIn("mcp", codex_plan["mcp_command"])
                self.assertEqual(codex_plan["env_overrides"]["KW_VAULT"], str(vault_dir.resolve()))

                # Respect explicit user sandbox and network_access overrides when supplied in extra_args.
                codex_ro = build_agent_launch_plan(
                    vault_path=vault_dir,
                    tool="codex",
                    extra_args=["-s", "read-only"],
                    home_dir=root / "home",
                    bin_dir=bin_dir,
                    which_fn=lambda name: f"/usr/local/bin/{name}",
                )
                self.assertEqual(codex_ro["argv"].count("-s"), 1)
                self.assertEqual(codex_ro["argv"][codex_ro["argv"].index("-s") + 1], "read-only")
                self.assertNotIn("sandbox_workspace_write.network_access=true", codex_ro["argv"])

                codex_offline = build_agent_launch_plan(
                    vault_path=vault_dir,
                    tool="codex",
                    extra_args=["-c", "sandbox_workspace_write.network_access=false"],
                    home_dir=root / "home",
                    bin_dir=bin_dir,
                    which_fn=lambda name: f"/usr/local/bin/{name}",
                )
                self.assertNotIn("sandbox_workspace_write.network_access=true", codex_offline["argv"])
                self.assertIn("sandbox_workspace_write.network_access=false", codex_offline["argv"])

                claude_plan = build_agent_launch_plan(
                    vault_path=vault_dir,
                    tool="claude",
                    home_dir=root / "home",
                    bin_dir=bin_dir,
                    which_fn=lambda name: f"/usr/local/bin/{name}",
                )
                self.assertEqual(claude_plan["tool"], "claude")
                self.assertIn("--add-dir", claude_plan["argv"])
                self.assertEqual(claude_plan["argv"][claude_plan["argv"].index("--add-dir") + 1], str(vault_dir.resolve()))
                self.assertIn("--mcp-config", claude_plan["argv"])
                cfg_json = json.loads(claude_plan["argv"][claude_plan["argv"].index("--mcp-config") + 1])
                self.assertIn("knowledge-wiki", cfg_json["mcpServers"])

                # Verify CLI `folio agent --dry-run` via shim sets KW_WIKI_BIN cleanly.
                dry = subprocess.run(
                    [str(shim["path"]), "--vault", str(vault_dir), "agent", "--tool", "codex", "--dry-run"],
                    capture_output=True, text=True, env=env, timeout=20,
                )
                if shutil.which("codex"):
                    self.assertEqual(dry.returncode, 0, dry.stderr)
                    dry_data = json.loads(dry.stdout)["data"]
                    self.assertEqual(dry_data["mcp_command"][0], str(Path(shim["path"]).resolve()))
            finally:
                os.environ.clear()
                os.environ.update(old_env)


if __name__ == "__main__":
    unittest.main()
