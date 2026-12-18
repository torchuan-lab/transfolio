"""Offline tests for the local Companion Web UI server, SSE jobs, and grounded Q&A."""

from __future__ import annotations

import base64
import http.client
import json
import re
import tempfile
import threading
import unittest
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from knowledge_wiki.adapters import CapturePayload
from knowledge_wiki.capture import capture_url, import_local_file
from knowledge_wiki.errors import WikiError
from knowledge_wiki.runtime import run_grounded_qa, run_topic_synthesis
from knowledge_wiki.vault import (
    init_vault,
    load_vault,
    read_vault_config,
    run_git,
    save_vault_config,
)
from knowledge_wiki.web_server import (
    TransFolioWebServer,
    start_companion_server,
    ui_assets_dir,
)

if __package__:
    from .test_privacy_gate import _minimal_pdf_bytes
else:
    from test_privacy_gate import _minimal_pdf_bytes


class _StubModelClient:
    """Deterministic fake client implementing the ModelClient.chat interface."""

    def __init__(self, responses: list[dict[str, Any]], *, model: str = "stub-model") -> None:
        self._responses = list(responses)
        self.model = model
        self.endpoint = "http://127.0.0.1:8001/v1"
        self.slot = "llm_local"
        self.provider = "openai_compatible"
        self.api_key_env = None
        self.disable_thinking = True
        self.calls: list[dict[str, Any]] = []

    def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"messages": messages, **kwargs})
        if not self._responses:
            raise AssertionError("StubModelClient ran out of scripted responses")
        return self._responses.pop(0)


def _setup_vault_with_topic(root: Path) -> tuple[Any, dict[str, Any], dict[str, Any]]:
    init_vault(root, preferred_language="zh-CN", autonomy_mode="autonomous")
    run_git(root, ["config", "user.name", "Test User"])
    run_git(root, ["config", "user.email", "test@example.com"])
    vault = load_vault(root)

    note = root / "sample-note.md"
    note.write_text(
        "# Local Inference Benchmark\n\n"
        "On Apple Silicon M4 Max, 4-bit MLX quantization delivers 72 tokens per second.\n"
        "Deterministic verbatim citation gating blocks numeric hallucinations before publish.\n",
        encoding="utf-8",
    )
    src = import_local_file(
        vault,
        note,
        kind="article",
        title="Local Inference Benchmark",
        public_safe=True,
    )
    sid = src["source_id"]
    ver = src["version"]

    candidate_md = (
        "---\n"
        "type: synthesis\n"
        "title: Local Inference Benchmarks\n"
        "summary: Apple Silicon MLX quantization throughput and citation safety.\n"
        "tags:\n"
        "  - mlx\n"
        "  - local-inference\n"
        "status: active\n"
        "timestamp: 2026-12-17\n"
        "---\n\n"
        "# Local Inference Benchmarks\n\n"
        "On M4 Max hardware, 4-bit MLX runs at 72 tok/s [S1].\n\n"
        "## Sources\n\n"
        f'- [S1] `{sid}` (`{ver}`): "4-bit MLX quantization delivers 72 tokens per second."\n'
    )
    client = _StubModelClient(
        [
            {
                "candidate_markdown": candidate_md,
                "summary_markdown": "- Added initial M4 Max MLX throughput figure.",
                "has_conflict": False,
                "conflict_reason": "",
            }
        ]
    )
    published = run_topic_synthesis(
        vault,
        "local-inference",
        [sid],
        title="Local Inference Benchmarks",
        client=client,
        auto_publish=True,
    )
    return vault, src, published


class GroundedQATests(unittest.TestCase):
    def test_grounded_qa_verifies_quotes_and_flags_unmatched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault, src, _ = _setup_vault_with_topic(Path(tmp))
            sid, ver = src["source_id"], src["version"]

            qa_client = _StubModelClient(
                [
                    {
                        "answer_markdown": "M4 Max 4-bit MLX reaches 72 tok/s [S1], while hallucinated claims are caught [S2].",
                        "citations": [
                            {
                                "id": "S1",
                                "source_id": sid,
                                "version": ver,
                                "quote": "4-bit MLX quantization delivers 72 tokens per second.",
                                "topic_id": "local-inference",
                            },
                            {
                                "id": "S2",
                                "source_id": sid,
                                "version": ver,
                                "quote": "totally fabricated quote not in evidence",
                            },
                        ],
                    }
                ]
            )
            res = run_grounded_qa(
                vault,
                "What throughput does 4-bit MLX achieve?",
                mode="x_thread",
                client=qa_client,
            )
            self.assertEqual(res["mode"], "x_thread")
            self.assertEqual(res["privacy_scope"], "public")
            self.assertEqual(len(res["citations"]), 2)
            c1, c2 = res["citations"]
            self.assertTrue(c1["verified"])
            self.assertIsInstance(c1["line_start"], int)
            self.assertFalse(c2["verified"])
            self.assertIsNone(c2["line_start"])

    def test_grounded_qa_enforces_local_only_privacy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_vault(root, preferred_language="zh-CN")
            vault = load_vault(root)
            secret_doc = root / "board-memo.md"
            secret_doc.write_text(
                "Confidential Q4 revenue guidance reached 18.4 million dollars.\n",
                encoding="utf-8",
            )
            src = import_local_file(
                vault,
                secret_doc,
                kind="article",
                title="Confidential Board Memo",
                public_safe=False,
                local_only=True,
            )
            qa_client = _StubModelClient(
                [
                    {
                        "answer_markdown": "Q4 revenue guidance is 18.4M [S1].",
                        "citations": [
                            {
                                "id": "S1",
                                "source_id": src["source_id"],
                                "version": src["version"],
                                "quote": "Q4 revenue guidance reached 18.4 million dollars.",
                            }
                        ],
                    }
                ]
            )
            res = run_grounded_qa(vault, "revenue guidance", mode="memo", client=qa_client)
            self.assertEqual(res["privacy_scope"], "local_only")
            self.assertEqual(qa_client.calls[0]["privacy_scope"], "local_only")
            self.assertTrue(res["citations"][0]["verified"])


class CompanionWebServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.vault, self.src, self.published = _setup_vault_with_topic(Path(self._tmp.name))
        self.server = TransFolioWebServer(("127.0.0.1", 0), self.vault)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self._tmp.cleanup()

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            req_headers = dict(headers or {})
            payload = None
            if body is not None:
                payload = json.dumps(body).encode("utf-8")
                req_headers.setdefault("Content-Type", "application/json")
            conn.request(method, path, body=payload, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, raw
        finally:
            conn.close()

    def test_ui_bundle_assets_exist_and_index_injects_token(self) -> None:
        assets = ui_assets_dir()
        for name in ("index.html", "styles.css", "app.js", "markdown.js", "logo.svg"):
            self.assertTrue((assets / name).is_file(), f"Missing UI asset: {name}")

        status, headers, raw = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("x-frame-options"), "DENY")
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        html = raw.decode("utf-8")
        m = re.search(r'<meta name="transfolio-token" content="([^"]+)"', html)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), self.server.auth_token)

    def test_security_guards_block_non_loopback_host_and_csrf(self) -> None:
        with self.assertRaises(WikiError):
            start_companion_server(self.vault, host="0.0.0.0", port=0, open_browser=False)

        # Forged Host header rejected
        status, _, raw = self._request("GET", "/api/health", headers={"Host": "evil.example:9999"})
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(raw)["error_code"], "FORBIDDEN_HOST")

        # POST without X-TransFolio-Token rejected
        status, _, raw = self._request("POST", "/api/config", body={"preferred_language": "en"})
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(raw)["error_code"], "FORBIDDEN")

        # POST with token but foreign Origin rejected
        status, _, _ = self._request(
            "POST",
            "/api/config",
            body={"preferred_language": "en"},
            headers={
                "X-TransFolio-Token": self.server.auth_token,
                "Origin": "https://evil.example",
            },
        )
        self.assertEqual(status, 403)

        # Static path traversal blocked
        status, _, _ = self._request("GET", "/../web_server.py")
        self.assertIn(status, (403, 404))

    def test_read_endpoints_and_config_update(self) -> None:
        status, _, raw = self._request("GET", "/api/bootstrap")
        self.assertEqual(status, 200)
        boot = json.loads(raw)["data"]
        self.assertEqual(boot["status"]["topics_count"], 1)
        self.assertEqual(boot["config"]["autonomy_mode"], "autonomous")

        # Briefing auto-build + auto_published_updates + review-file
        status, _, raw = self._request("GET", "/api/briefing?period=daily&auto_build=1&include_captured=1")
        self.assertEqual(status, 200)
        brief = json.loads(raw)["data"]
        self.assertTrue(brief["exists"])
        updates = brief["memory_health"]["auto_published_updates"]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0]["topic_id"], "local-inference")
        review_path = updates[0]["review_path"]
        self.assertTrue(review_path)

        status, _, raw = self._request("GET", f"/api/review-file?path={review_path}")
        self.assertEqual(status, 200)
        self.assertIn("review_markdown", json.loads(raw)["data"])

        # Topic detail & citation line window
        status, _, raw = self._request("GET", "/api/topics/local-inference")
        self.assertEqual(status, 200)
        topic = json.loads(raw)["data"]
        self.assertEqual(len(topic["verified_citations"]), 1)
        self.assertTrue(topic["history"])
        cite = topic["verified_citations"][0]

        status, _, raw = self._request(
            "GET",
            f"/api/sources/{cite['source_id']}/evidence?version={cite['version']}&around_line={cite['line_start']}",
        )
        self.assertEqual(status, 200)
        ev = json.loads(raw)["data"]
        self.assertIn("72 tokens per second", ev["content"])

        # Dream scan (Stage 1 0-token)
        status, _, raw = self._request("GET", "/api/dream/scan?ai_router=0")
        self.assertEqual(status, 200)
        self.assertIn("candidates", json.loads(raw)["data"])

        # Authorized POST /api/config
        status, _, raw = self._request(
            "POST",
            "/api/config",
            body={"preferred_language": "en", "autonomy_mode": "supervised"},
            headers={
                "X-TransFolio-Token": self.server.auth_token,
                "Origin": f"http://127.0.0.1:{self.port}",
            },
        )
        self.assertEqual(status, 200)
        updated = json.loads(raw)["data"]
        self.assertEqual(updated["preferred_language"], "en")
        self.assertEqual(updated["autonomy_mode"], "supervised")

        # Verify subscription policy modes in UI match backend VALID_SUBSCRIPTION_MODES
        app_js = (ui_assets_dir() / "app.js").read_text(encoding="utf-8")
        for mode in ("notify", "capture", "skim", "digest"):
            self.assertIn(f'"{mode}"', app_js)
        self.assertNotIn('["notify", "capture", "auto"]', app_js)

    def _completed_source_job(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        status, _, raw = self._request(
            "POST", path, body=body, headers={"X-TransFolio-Token": self.server.auth_token},
        )
        self.assertEqual(status, 200, raw)
        job_id = json.loads(raw)["data"]["job_id"]
        status, headers, raw_sse = self._request("GET", f"/api/jobs/{job_id}/stream")
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", headers.get("content-type", ""))
        done = re.search(r"^event: done\ndata: (.+)$", raw_sse.decode("utf-8"), re.MULTILINE)
        self.assertIsNotNone(done, raw_sse)
        return json.loads(done.group(1))["result"]

    def _import_file(self, filename: str, data: bytes, **privacy: object) -> dict[str, Any]:
        return self._completed_source_job("/api/import", {
            "filename": filename,
            "content_base64": base64.b64encode(data).decode("ascii"),
            **privacy,
        })

    def _assert_import_scope(
        self, result: dict[str, Any], scope: str, *, public_safe: bool,
    ) -> None:
        metadata = self.vault.root / result["metadata_path"]
        registry = self.vault.source_registry_dir / f"{result['source_id']}.json"
        stored = [json.loads(path.read_text(encoding="utf-8")) for path in (metadata, registry)]
        for record in (result, *stored):
            self.assertEqual(record["privacy_scope"], scope)
            self.assertIs(record["public_safe"], public_safe)

    def test_file_import_requires_explicit_public_permission_per_file(self) -> None:
        cases = (
            ("default", {}, "local_only"),
            ("legacy", {"local_only": False}, "local_only"),
            ("private", {"local_only": True}, "local_only"),
            ("deny", {"public_safe": False}, "local_only"),
            ("allow", {"public_safe": True}, "public"),
            ("allow-legacy-false", {"local_only": False, "public_safe": True}, "public"),
            ("next-default", {}, "local_only"),
        )
        for extension, data in (
            ("md", b"# Uploaded Note\n\nA synthetic research observation.\n"),
            ("pdf", _minimal_pdf_bytes("A synthetic research observation.")),
        ):
            for name, flags, scope in cases:
                with self.subTest(extension=extension, name=name):
                    result = self._import_file(f"{name}-{extension}.{extension}", data, **flags)
                    self.assertEqual(result["kind"], "paper" if extension == "pdf" else "article")
                    self.assertIn("synthetic research observation", (self.vault.root / result["evidence_path"]).read_text(encoding="utf-8"))
                    self._assert_import_scope(result, scope, public_safe=scope == "public")

    def test_file_import_rejects_invalid_privacy_flags_before_starting_a_job(self) -> None:
        cases = [
            {field: value}
            for field in ("local_only", "public_safe")
            for value in ("true", 1, 0, None, {}, [])
        ] + [{"local_only": True, "public_safe": True}]

        def snapshot() -> dict[Path, bytes]:
            return {path.relative_to(self.vault.root): path.read_bytes() for path in self.vault.root.rglob("*") if path.is_file()}

        before = snapshot()
        with patch.object(self.server.jobs, "start") as start:
            start.return_value = {}
            for flags in cases:
                with self.subTest(flags=flags):
                    status, _, raw = self._request(
                        "POST", "/api/import",
                        body={"filename": "invalid.md", "content_base64": "dGVzdA==", **flags},
                        headers={"X-TransFolio-Token": self.server.auth_token},
                    )
                    self.assertEqual(status, 400)
                    self.assertEqual(json.loads(raw)["error_code"], "INVALID_INPUT")
            start.assert_not_called()
        self.assertEqual(snapshot(), before)

    def test_file_import_cannot_relax_private_reimports_or_vault_policy(self) -> None:
        path = self.vault.root / "review.md"
        original = b"---\ntitle: Review\n---\n\nPrivate annotated copy.\n"
        path.write_bytes(original)
        existing = import_local_file(
            self.vault, path, kind="article", local_only=True, original_url="https://example.org/research",
        )
        metadata = json.loads((self.vault.root / existing["metadata_path"]).read_text(encoding="utf-8"))
        self.assertEqual(metadata["original_url"], "https://example.org/research")
        reused = self._import_file(path.name, original, public_safe=True)
        self.assertEqual(reused["source_id"], existing["source_id"])
        self.assertEqual(reused["version"], existing["version"])
        self.assertTrue(reused["reused"])
        self._assert_import_scope(reused, "local_only", public_safe=False)
        revised = self._import_file(path.name, original + b"New private notes.\n", public_safe=True)
        self.assertNotEqual(revised["version"], existing["version"])
        self._assert_import_scope(revised, "local_only", public_safe=False)

        pdf_data = _minimal_pdf_bytes("Private PDF evidence.")
        private_pdf = self._import_file("private-reimport.pdf", pdf_data)
        opted_in_pdf = self._import_file("private-reimport.pdf", pdf_data, public_safe=True)
        self.assertEqual(opted_in_pdf["source_id"], private_pdf["source_id"])
        self._assert_import_scope(opted_in_pdf, "local_only", public_safe=False)

        formerly_public = self._import_file("previously-public.md", original, public_safe=True)
        tightened = self._import_file("previously-public.md", original)
        self.assertTrue(tightened["reused"])
        self.assertEqual(tightened["version"], formerly_public["version"])
        self._assert_import_scope(tightened, "local_only", public_safe=False)

        cfg = read_vault_config(self.vault)
        cfg["privacy"] = {"vault_local_only": True}
        save_vault_config(self.vault, cfg)
        for extension, data in (("md", original), ("pdf", _minimal_pdf_bytes("Vault-only evidence."))):
            with self.subTest(extension=extension):
                result = self._import_file(f"vault-protected-{extension}.{extension}", data, public_safe=True)
                self._assert_import_scope(result, "local_only", public_safe=False)

    def test_non_ascii_file_imports_keep_separate_source_ids(self) -> None:
        for first, second in (("第一份笔记", "第二篇文章"), ("AI 2 笔记", "AI 2 文章")):
            with self.subTest(first=first, second=second):
                private = self._import_file(f"{first}.md", b"Private first document.")
                public = self._import_file(f"{second}.md", b"Public second document.", public_safe=True)
                self.assertRegex(private["source_id"], r"^import-[a-z0-9-]+-[0-9a-f]{12}$")
                self.assertNotEqual(private["source_id"], public["source_id"])
                self._assert_import_scope(private, "local_only", public_safe=False)
                self._assert_import_scope(public, "public", public_safe=True)

                revised = self._import_file(f"{first}.md", b"New private version.", public_safe=True)
                self.assertEqual(revised["source_id"], private["source_id"])
                self.assertNotEqual(revised["version"], private["version"])
                self._assert_import_scope(revised, "local_only", public_safe=False)

    def test_web_import_distinguishes_named_legacy_sources_and_preserves_bom_frontmatter(self) -> None:
        original = b"---\ntitle: Stored private note\n---\n\nA private document.\n"
        private = import_local_file(
            self.vault, self.vault.root / "第一份旧笔记.md", kind="article",
            source_id="import-source", _snapshot=original,
        )
        unrelated = b"---\ntitle: Uploaded article\n---\n\nIndependent public evidence.\n"
        public = self._import_file("第二篇新文章.md", b"\xef\xbb\xbf" + unrelated, public_safe=True)
        self.assertNotEqual(public["source_id"], private["source_id"])
        self._assert_import_scope(public, "public", public_safe=True)
        self.assertEqual((self.vault.root / public["evidence_path"]).read_bytes(), unrelated)

        same = self._import_file("第一份旧笔记.md", b"\xef\xbb\xbf" + original, public_safe=True)
        self.assertEqual(same["source_id"], private["source_id"])
        self.assertEqual(same["version"], private["version"])
        self._assert_import_scope(same, "local_only", public_safe=False)

    def test_url_capture_keeps_its_independent_privacy_rules(self) -> None:
        url = "https://example.org/public"
        for local_only, scope in ((False, "public"), (True, "local_only")):
            with self.subTest(local_only=local_only):
                adapter = Mock()
                adapter.name = "offline-control"
                adapter.capture.return_value = CapturePayload(
                    source_id=f"url-control-{scope}", kind="article", title="URL control",
                    original_url=url, canonical_url=url, evidence_md="# Public research evidence\n",
                    public_safe=local_only,
                )
                with patch("knowledge_wiki.web_server.capture_url", partial(capture_url, adapters=(adapter,))):
                    result = self._completed_source_job(
                        "/api/capture", {"url": url, "local_only": True, "public_safe": True} if local_only else {"url": url},
                    )
                self._assert_import_scope(result, scope, public_safe=local_only)

    def test_two_step_revert(self) -> None:
        auth = {"X-TransFolio-Token": self.server.auth_token}
        commit = self.published["published_commit"]
        status, _, raw = self._request("POST", "/api/revert", body={"commit": commit}, headers=auth)
        self.assertEqual(status, 200)
        prop = json.loads(raw)["data"]
        self.assertEqual(prop["status"], "pending")

        status, _, raw = self._request(
            "POST",
            "/api/revert",
            body={
                "confirm": True,
                "proposal_id": prop["proposal_id"],
                "revision": prop["revision"],
                "seal_sha256": prop["seal_sha256"],
            },
            headers=auth,
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["data"]["status"], "published")
        self.assertFalse((self.vault.wiki_dir / "local-inference.md").exists())


if __name__ == "__main__":
    unittest.main()
