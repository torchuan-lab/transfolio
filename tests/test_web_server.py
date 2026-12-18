"""Offline tests for the local Companion Web UI server, SSE jobs, and grounded Q&A."""

from __future__ import annotations

import base64
import contextlib
import http.client
import io
import json
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from knowledge_wiki.adapters import CapturePayload
from knowledge_wiki.capture import capture_url, import_local_file
from knowledge_wiki.cli import main as cli_main
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.human_format import render_human_response
from knowledge_wiki.runtime import (
    PiModelClient,
    resolve_runtime_client,
    run_dream_synthesis,
    run_grounded_qa,
    run_topic_synthesis,
)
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

    def test_grounded_qa_citation_uses_physical_lines_in_evidence_readers(self) -> None:
        from contextlib import redirect_stdout
        from io import StringIO

        from knowledge_wiki.cli import main
        from knowledge_wiki.mcp_server import KnowledgeWikiMcpServer

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_vault(root)
            vault = load_vault(root)
            doc = root / "calibration.md"
            quote = "The calibration measurement remained stable for nine cycles."
            lines = ["---", "operator: synthetic\u2028metadata", "---", quote, "Two\u2028annotations.", ""]
            doc.write_text("\n".join(lines) + "\n", encoding="utf-8")
            source = import_local_file(vault, doc, kind="article", title="Calibration", public_safe=True)
            sid, version = source["source_id"], source["version"]
            client = _StubModelClient([{
                "answer_markdown": "The calibration was stable [S1].",
                "citations": [{"id": "S1", "source_id": sid, "version": version, "quote": quote}],
            }])
            result = run_grounded_qa(vault, "calibration", include_sources=True, client=client)
            citation = result["citations"][0]
            self.assertTrue(citation["verified"])
            self.assertEqual(citation["version"], version)
            anchor = citation["line_start"]
            self.assertEqual((anchor, citation["line_end"]), (4, 4))

            doc.write_text("An updated calibration observation.\n", encoding="utf-8")
            current = import_local_file(vault, doc, kind="article", source_id=sid,
                                        title="Calibration", public_safe=True)
            self.assertNotEqual(current["version"], version)

            with redirect_stdout(StringIO()) as output:
                status = main(["--vault", str(root), "evidence", sid, "--version", version,
                               "--start-line", str(anchor), "--max-lines", "1"])
            self.assertEqual(status, 0, output.getvalue())
            cli = json.loads(output.getvalue())["data"]
            self.assertEqual((cli["version"], cli["content"], cli["numbered_content"]),
                             (version, quote, f"{anchor}: {quote}"))
            self.assertTrue(cli["has_more"])
            self.assertEqual(cli["next_start_line"], anchor + 1)

            with TransFolioWebServer(("127.0.0.1", 0), vault) as server:
                server.timeout = 3
                thread = threading.Thread(target=server.handle_request, daemon=True)
                thread.start()
                connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=3)
                try:
                    connection.request("GET", f"/api/sources/{sid}/evidence?version={version}&around_line={anchor}")
                    response = connection.getresponse()
                    self.assertEqual(response.status, 200)
                    web = json.loads(response.read())["data"]
                finally:
                    connection.close()
                    thread.join(timeout=3)
            self.assertEqual((web["version"], web["start_line"], web["end_line"], web["total_lines"]),
                             (version, 1, len(lines), len(lines)))
            self.assertEqual(web["content"].split("\n"), lines)
            self.assertEqual(web["content"].split("\n")[anchor - web["start_line"]], quote)

            mcp = KnowledgeWikiMcpServer(default_vault=root, profile="reader")
            response = mcp.call_tool("wiki_read_evidence", {"source_id": sid, "version": version})
            public = json.loads(response["content"][0]["text"])["data"]
            self.assertEqual(public["content"].split("\n"), [lines[0], "[redacted]", *lines[2:]])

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

    def test_grounded_qa_matches_english_words_adjacent_to_cjk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault, _, _ = _setup_vault_with_topic(root)
            doc = root / "sample.md"
            cases = (
                ("private-memo", "Quarterly report", "英伟达预计revenue guidance同比增长。", False),
                ("public-note", "Company comparison", "比较NVIDIA与Tesla过往十年。", True),
                ("public-title", "探讨TSMC和Samsung", "A second observation.", True),
            )
            sources = {}
            for sid, title, body, public_safe in cases:
                doc.write_text(body + "\n", encoding="utf-8")
                sources[sid] = import_local_file(
                    vault, doc, kind="article", source_id=sid, title=title, public_safe=public_safe,
                )

            for question, sid, scope in (
                ("revenue guidance", "private-memo", "local_only"),
                ("NVIDIA", "public-note", "public"),
                ("Tesla", "public-note", "public"),
                ("比较NVIDIA与Tesla", "public-note", "public"),
                ("TSMC", "public-title", "public"),
            ):
                with self.subTest(question=question):
                    client = _StubModelClient([{"answer_markdown": "", "citations": []}])
                    result = run_grounded_qa(vault, question, client=client)
                    self.assertEqual([item["source_id"] for item in result["grounded_sources"]], [sid])
                    self.assertEqual(client.calls[0]["privacy_scope"], scope)

            source = sources["public-note"]
            title = "比较NVIDIA与Tesla"
            quote = "比较NVIDIA与Tesla过往十年。"
            candidate = (
                f"---\ntitle: {title}\nsummary: Comparative research.\ntags: [research]\n---\n\n"
                f"Corporate comparison [S1].\n\n## Sources\n\n"
                f'- [S1] `public-note` (`{source["version"]}`): "{quote}"\n'
            )
            run_topic_synthesis(
                vault, "public-comparison", ["public-note"], title=title,
                client=_StubModelClient([{"candidate_markdown": candidate, "summary_markdown": "- Added study."}]),
                auto_publish=True,
            )
            client = _StubModelClient([{"answer_markdown": "", "citations": []}])
            result = run_grounded_qa(vault, "NVIDIA", include_sources=False, client=client)
            self.assertEqual([item["topic_id"] for item in result["grounded_topics"]], ["public-comparison"])
            self.assertEqual([item["source_id"] for item in result["grounded_sources"]], ["public-note"])

            with patch("knowledge_wiki.runtime.resolve_runtime_client") as route:
                result = run_grounded_qa(vault, "NVID", client=_StubModelClient([]))
            route.assert_not_called()
            self.assertEqual(result["grounded_sources"], [])

            remote = _StubModelClient([])
            remote.endpoint = "https://model.example.invalid/v1"
            with self.assertRaises(WikiError) as blocked:
                run_grounded_qa(vault, "revenue guidance", backend="api", client=remote)
            self.assertEqual(blocked.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
            self.assertEqual(remote.calls, [])

    def test_grounded_qa_skips_routing_without_relevant_readable_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault, _, _ = _setup_vault_with_topic(root)
            doc = root / "unrelated.md"
            doc.write_text("Both prerevenue guidance and revenue guidanceship are examples.\n", encoding="utf-8")
            src = import_local_file(vault, doc, kind="article", title="The art of draft terminology", public_safe=True)
            library = vault.library_dir / src["source_id"] / src["version"]
            library.mkdir(parents=True, exist_ok=True)
            (library / "digest.md").write_text("# Reading notes\n\nUnrelated summary.\n", encoding="utf-8")
            missing = import_local_file(vault, doc, kind="article", title="Missing octopus evidence",
                                        source_id="missing-octopus", public_safe=True)
            (root / missing["evidence_path"]).unlink()
            client = _StubModelClient([])

            for question, include_sources in (
                ("Draft terminology", False),
                ("revenue guidance", True),
                ("octopus", True),
                ("What is the difference between planets and asteroids?", True),
                ("How many planets are in our galaxy?", False),
            ):
                with self.subTest(question=question, include_sources=include_sources):
                    with patch("knowledge_wiki.runtime.resolve_runtime_client") as route:
                        result = run_grounded_qa(vault, question, include_sources=include_sources, client=client)
                    route.assert_not_called()
                    self.assertEqual(result["runtime"], {"status": "empty_vault"})
                    self.assertEqual(result["grounded_sources"], [])
                    self.assertEqual(result["citations"], [])
            self.assertEqual(client.calls, [])

    def test_grounded_qa_sends_bound_version_and_only_relevant_supplements(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault, bound, _ = _setup_vault_with_topic(root)
            doc = root / "more.md"
            doc.write_text("MLX replacement text for the current version only.\n", encoding="utf-8")
            current = import_local_file(vault, doc, kind="article", title="MLX Current",
                                        source_id=bound["source_id"], public_safe=True)
            self.assertNotEqual(bound["version"], current["version"])
            doc.write_text("MLX was the phrase in the supplemental study.\n", encoding="utf-8")
            supplemental = import_local_file(vault, doc, kind="article", title="Second study",
                                             source_id="zzz-second-study", public_safe=True)
            doc.write_text("Completely unrelated evidence.\n", encoding="utf-8")
            unrelated = import_local_file(vault, doc, kind="article", title="Unrelated",
                                          source_id="aaa-unrelated", public_safe=True)
            library = vault.library_dir / unrelated["source_id"] / unrelated["version"]
            library.mkdir(parents=True, exist_ok=True)
            (library / "digest.md").write_text("# Reading notes\n", encoding="utf-8")

            for include_sources, expected in ((False, [bound]), (True, [bound, supplemental])):
                with self.subTest(include_sources=include_sources):
                    client = _StubModelClient([{"answer_markdown": "", "citations": []}])
                    result = run_grounded_qa(vault, "MLX", include_sources=include_sources, client=client)
                    prompt = client.calls[0]["messages"][1]["content"]
                    expected_keys = [(item["source_id"], item["version"]) for item in expected]
                    self.assertEqual(
                        [(item["source_id"], item["version"]) for item in result["grounded_sources"]],
                        expected_keys,
                    )
                    for sid, ver in expected_keys:
                        self.assertIn(f"Source: `{sid}` (version: `{ver}`", prompt)
                    self.assertIn("4-bit MLX quantization delivers 72 tokens per second.", prompt)
                    self.assertNotIn(current["version"], prompt)
                    self.assertNotIn(unrelated["source_id"], prompt)
                    if include_sources:
                        self.assertIn("not yet bound to a matched topic", prompt)

            metadata = (root / supplemental["evidence_path"]).with_name("metadata.json")
            metadata.write_text("{", encoding="utf-8")
            remote = _StubModelClient([])
            remote.endpoint = "https://model.example.invalid/v1"
            with self.assertRaises(WikiError) as blocked:
                run_grounded_qa(vault, "MLX", backend="api", client=remote)
            self.assertEqual(blocked.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
            self.assertEqual(remote.calls, [])

    def test_grounded_qa_checks_only_the_evidence_snapshot_sent_to_the_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_vault(root)
            vault = load_vault(root)
            doc = root / "long.md"
            visible = "Visible passage with the required evidence."
            hidden = "Hidden passage with separate evidence."
            lines = ["Repeated padding line with no unique information." for _ in range(3200)]
            lines[:3] = ["---", "title: Calibration study", "---"]
            lines[10], lines[880] = visible, hidden
            doc.write_text("\n".join(lines) + "\n", encoding="utf-8")
            src = import_local_file(vault, doc, kind="article", title="Calibration study", public_safe=True)
            evidence = root / src["evidence_path"]
            doc.write_text("Independent passage unavailable to the model.\nCalibration control.\n", encoding="utf-8")
            other = import_local_file(vault, doc, kind="article", title="Control study",
                                      source_id="control-study", public_safe=True)
            doc.write_text("Short source evidence.\n", encoding="utf-8")
            import_local_file(vault, doc, kind="article", title="Unrelated study",
                              source_id="unrelated-study", public_safe=True)
            for i in range(4):
                import_local_file(vault, doc, kind="article", title=f"Calibration supplement {i}",
                                  source_id=f"calibration-supplement-{i}", public_safe=True)
            client = _StubModelClient([{
                "answer_markdown": "A visible observation [S1] and three other claims [S2] [S3] [S4].",
                "citations": [
                    {"id": "S1", "source_id": src["source_id"], "version": src["version"], "quote": visible},
                    {"id": "S2", "source_id": src["source_id"], "version": src["version"], "quote": hidden},
                    {"id": "S3", "source_id": other["source_id"], "version": other["version"],
                     "quote": "Independent passage unavailable to the model."},
                    {"id": "S4", "source_id": src["source_id"], "version": src["version"],
                     "quote": "Visible passage without any evidence."},
                ],
            }])
            original_read = Path.read_text

            def guarded_read(path: Path, *args: Any, **kwargs: Any) -> str:
                if client.calls and path.name == "evidence.md":
                    self.fail(f"Evidence was read again after sending the prompt: {path.name}")
                return original_read(path, *args, **kwargs)

            def snapshot():
                return vault.git_head(), {
                    relative: sha256(path.read_bytes()).hexdigest()
                    for path in root.rglob("*") if path.is_file()
                    if ".git" not in (relative := path.relative_to(root)).parts
                }

            before = snapshot()
            with patch.object(Path, "read_text", guarded_read):
                result = run_grounded_qa(vault, "calibration", client=client)
            self.assertEqual(snapshot(), before)
            visible_line = evidence.read_text(encoding="utf-8").split("\n").index(visible) + 1
            prompt = client.calls[0]["messages"][1]["content"]
            self.assertEqual(visible_line, 11)
            self.assertEqual(len(result["grounded_sources"]), 5)
            self.assertIn(f"L{visible_line}: {visible}", prompt)
            self.assertNotIn(hidden, prompt)
            self.assertNotIn("Independent passage unavailable", prompt)
            self.assertEqual([item["verified"] for item in result["citations"]], [True, False, False, False])
            self.assertEqual(result["citations"][0]["line_start"], visible_line)

    def test_grounded_qa_rejects_duplicate_unreferenced_wrong_version_and_split_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_vault(root)
            vault = load_vault(root)
            doc = root / "calibration.md"
            visible, following = "A visible measurement supports the claim.", "A continuous statement follows."
            lines = [f"Padding at unique position {i:04d} with no related observation." for i in range(3200)]
            lines[:3] = ["---", "title: Calibration study", "---"]
            lines[10:12] = [visible, following]
            doc.write_text("\n".join(lines) + "\n", encoding="utf-8")
            old = import_local_file(vault, doc, kind="article", title="Calibration study", public_safe=True)
            sid = old["source_id"]
            doc.write_text("\n".join(lines) + "\nExtra observation in the latest version.\n", encoding="utf-8")
            current = import_local_file(vault, doc, kind="article", source_id=sid,
                                        title="Calibration study", public_safe=True)
            ver = current["version"]
            self.assertNotEqual(old["version"], ver)
            client = _StubModelClient([])
            complete_quote = f"{visible} {following}"
            evidence_link = f"sources/{sid}/{ver}/evidence.md"

            def respond(messages, **kwargs):
                prompt = messages[1]["content"]
                self.assertNotIn(old["version"], prompt)
                head, middle, _ = prompt.split("\n\n... [omitted evidence] ...\n\n")
                end = re.findall(r"^L\d+: (\S.*)$", head, re.MULTILINE)[-1]
                start = re.findall(r"^L\d+: (\S.*)$", middle, re.MULTILINE)[0]
                quote_rows = [
                    ("S1", ver, complete_quote),
                    ("S2", ver, complete_quote),
                    ("S2", ver, "Unmatched citation text."),
                    ("S3", old["version"], complete_quote),
                    ("S4", ver, "visible"),
                    ("S6", ver, complete_quote),
                    ("S7", ver, f"{end} {start}"),
                    ("S8", ver, complete_quote),
                    ("S9", ver, complete_quote),
                    (" S10 ", ver, complete_quote),
                    ("BAD", ver, complete_quote),
                    (None, ver, complete_quote),
                ]
                return {
                    "answer_markdown": (
                        "Measurement [S1] with disputed references [S2] [S3] [S4] [S5] [S7] [S10] [BAD]. "
                        f"[S8]({evidence_link}) [[{evidence_link}|S9]]"
                    ),
                    "citations": [
                        {"source_id": sid, "version": version, "quote": quote, **({"id": cid} if cid else {})}
                        for cid, version, quote in quote_rows
                    ],
                }

            with patch.object(client, "chat", side_effect=respond):
                result = run_grounded_qa(vault, "calibration", client=client)
            matched, *unmatched = result["citations"]
            self.assertEqual((matched["id"], matched["version"], matched["line_start"], matched["line_end"]),
                             ("S1", ver, 11, 12))
            self.assertTrue(matched["verified"])
            self.assertEqual([c["id"] for c in unmatched],
                             ["S2", "S2", "S3", "S4", "S6", "S7", "S8", "S9", " S10 ", "BAD", ""])
            self.assertTrue(all(not c["verified"] and c["line_start"] is None and c["line_end"] is None for c in unmatched))

            human = render_human_response("ask", result, vault_path=root)
            self.assertIn("Verbatim Matches (1)", human)
            self.assertIn("Unverified (11)", human)
            self.assertIn(f"evidence {sid} --version {ver} --start-line 11 --max-lines 2 --human", human)
            self.assertEqual(human.count("--start-line"), 1)

    def test_grounded_qa_sends_a_deep_body_match_with_physical_line_numbers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            init_vault(root)
            vault = load_vault(root)
            doc = root / "long.md"
            marker = "AI calibration phrase near a deeply buried observation."
            metadata_only = "Private metadata sentinel for the old source."
            lines = ["", "---", f"private_notes: {metadata_only}", "---", ""]
            lines.extend(["Padding with no semantic overlap." for _ in range(3200)])
            lines[880] = marker
            doc.write_text("\n".join(lines) + "\n", encoding="utf-8")
            src = import_local_file(vault, doc, kind="article", title="Independent study", public_safe=True)
            evidence = root / src["evidence_path"]
            evidence.write_bytes(b"\xef\xbb\xbf" + evidence.read_bytes())
            client = _StubModelClient([{
                "answer_markdown": "Deep observation [S1] and metadata claim [S2].",
                "citations": [
                    {"id": "S1", "source_id": src["source_id"], "version": src["version"], "quote": marker},
                    {"id": "S2", "source_id": src["source_id"], "version": src["version"], "quote": metadata_only},
                ],
            }])
            result = run_grounded_qa(vault, "AI", client=client)
            prompt = client.calls[0]["messages"][1]["content"]
            self.assertIn(f"L881: {marker}", prompt)
            self.assertNotIn(metadata_only, prompt)
            self.assertNotIn("file://", prompt)
            self.assertEqual([item["verified"] for item in result["citations"]], [True, False])
            self.assertEqual(result["citations"][0]["line_start"], 881)

    def test_grounded_qa_local_backend_rejects_non_loopback_clients(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault, _, _ = _setup_vault_with_topic(Path(tmp))
            remote = _StubModelClient([{"answer_markdown": "Public summary.", "citations": []}])
            remote.endpoint = "https://model.example.invalid/v1"
            question = "MLX"

            with self.assertRaises(WikiError) as explicit_local:
                run_grounded_qa(vault, question, backend="local", client=remote)
            self.assertEqual(explicit_local.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
            self.assertEqual(remote.calls, [])

            with patch.object(PiModelClient, "chat") as pi_chat:
                with self.assertRaises(WikiError) as pi_for_local:
                    run_grounded_qa(vault, question, backend="local", client=PiModelClient(model="fake/model"))
            self.assertEqual(pi_for_local.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
            pi_chat.assert_not_called()

            config = read_vault_config(vault)
            config["runtime"] = {"backend": "local"}
            config.setdefault("models", {})["llm_local"] = {"endpoint": remote.endpoint, "model": "fake"}
            save_vault_config(vault, config)
            for client in (remote, None):
                with self.subTest(client=client):
                    with patch("knowledge_wiki.runtime.ModelClient") as model_client:
                        with self.assertRaises(WikiError) as configured_local:
                            run_grounded_qa(vault, question, client=client)
                    self.assertEqual(configured_local.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
                    model_client.assert_not_called()
            self.assertEqual(remote.calls, [])

            result = run_grounded_qa(vault, question, backend="api", client=remote)
            self.assertEqual(result["privacy_scope"], "public")
            self.assertEqual(remote.calls[0]["privacy_scope"], "public")

    def test_grounded_qa_keeps_private_topic_local_with_only_public_sources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault, source, _ = _setup_vault_with_topic(Path(tmp))
            title = "Restricted chronology case"
            candidate = (vault.wiki_dir / "local-inference.md").read_text(encoding="utf-8")
            candidate = candidate.replace("Local Inference Benchmarks", title)
            run_topic_synthesis(
                vault, "restricted-chronology", [source["source_id"]], title=title, promote_topic_local_only=True,
                auto_publish=True,
                client=_StubModelClient([{"candidate_markdown": candidate, "summary_markdown": "- Added case."}]),
            )

            remote = _StubModelClient([{"answer_markdown": "", "citations": []}])
            remote.endpoint = "https://model.example.invalid/v1"
            with self.assertRaises(WikiError) as blocked:
                run_grounded_qa(vault, title, include_sources=False, backend="api", client=remote)
            self.assertEqual(blocked.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
            self.assertEqual(remote.calls, [])

            local = _StubModelClient([{"answer_markdown": "", "citations": []}])
            result = run_grounded_qa(vault, title, include_sources=False, client=local)
            self.assertEqual(result["privacy_scope"], "local_only")
            self.assertEqual(local.calls[0]["privacy_scope"], "local_only")
            self.assertEqual(result["grounded_sources"][0]["version"], source["version"])

    def test_grounded_qa_protects_legacy_and_corrupt_bound_version_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vault, bound, _ = _setup_vault_with_topic(root)
            update = root / "updated-note.md"
            update.write_text("New public sample for MLX.\n", encoding="utf-8")
            current = import_local_file(vault, update, kind="article", title="MLX Public",
                                        source_id=bound["source_id"], public_safe=True)
            self.assertNotEqual(bound["version"], current["version"])
            metadata = (root / bound["evidence_path"]).with_name("metadata.json")
            original = metadata.read_text(encoding="utf-8")
            legacy = json.loads(original)
            legacy.pop("privacy_scope")
            legacy.update(public_safe=False, original_url=update.as_uri(), canonical_url=update.as_uri())
            remote = _StubModelClient([{"answer_markdown": "", "citations": []}])
            remote.endpoint = "https://model.example.invalid/v1"

            for record in (json.dumps(legacy), "{"):
                with self.subTest(record=record):
                    metadata.write_text(record, encoding="utf-8")
                    with self.assertRaises(WikiError) as blocked:
                        run_grounded_qa(vault, "MLX", include_sources=False, backend="api", client=remote)
                    self.assertEqual(blocked.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
                    self.assertEqual(remote.calls, [])

            metadata.write_text(original, encoding="utf-8")
            result = run_grounded_qa(vault, "MLX", include_sources=False, backend="api", client=remote)
            self.assertEqual(result["privacy_scope"], "public")
            self.assertEqual(result["grounded_sources"][0]["version"], bound["version"])

    def test_synthesis_preserves_explicit_api_backend_with_local_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault, src, _ = _setup_vault_with_topic(Path(tmp))
            config = read_vault_config(vault)
            config["runtime"] = {"backend": "local"}
            save_vault_config(vault, config)
            candidate = (vault.wiki_dir / "local-inference.md").read_text(encoding="utf-8")
            response = {"candidate_markdown": candidate, "summary_markdown": "- Reviewed public evidence."}
            for synthesis in ("topic", "dream"):
                with self.subTest(synthesis=synthesis):
                    remote = _StubModelClient([response])
                    remote.endpoint = "https://model.example.invalid/v1"
                    if synthesis == "topic":
                        run_topic_synthesis(
                            vault, "alternate", [src["source_id"]], title="Alternate",
                            backend="api", client=remote, auto_publish=False,
                        )
                    else:
                        run_dream_synthesis(
                            vault, "local-inference", reason="Refresh evidence",
                            backend="api", client=remote, auto_publish=False,
                        )
                    self.assertEqual(len(remote.calls), 1)
                    self.assertEqual(remote.calls[0]["privacy_scope"], "public")


class CompanionUIRaceTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node is needed for the optional UI replay.")
    def test_delayed_responses_keep_the_current_preview_and_evidence(self) -> None:
        script = r"""
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { runInNewContext } = require("node:vm");
const app = readFileSync(process.argv[2], "utf8").replace(/^import .*;$/m, "").replace(/main\(\);\s*$/, "");
const nodes = {};
const element = (id) => nodes[id] ??= { querySelector: () => null };
const document = { querySelector: () => null, getElementById: element };
const requests = [];
const defer = (path, body) => new Promise((resolve, reject) => requests.push({path, body, resolve, reject}));
const take = (path) => {
  assert.ok(requests.length, path);
  const next = requests.shift();
  assert.match(next.path, path);
  return next;
};
const tick = () => new Promise(setImmediate);
const ui = runInNewContext(app + `
  apiGet = apiPost = defer;
  showToast = refreshBootstrap = loadWikiView = renderCurrentView = () => {};
  ({ openModal, closeModal, startSafeRevertFlow, openProposalReviewModal,
     openEvidenceDrawer, closeEvidenceDrawer, loadDrawerWindow, state });
`, { document, defer, URLSearchParams, renderMarkdown: String, escapeHtml: String });

(async () => {
  const alpha = ui.startSafeRevertFlow("alpha", "Alpha");
  take(/api\/revert/).resolve({proposal_id: "alpha", revision: 1, seal_sha256: "a", parent_commit: "parent-a"});
  await tick();
  const late = take(/alpha\/1\/review/);
  ui.closeModal();
  const bravo = ui.startSafeRevertFlow("bravo", "Bravo");
  take(/api\/revert/).resolve({proposal_id: "bravo", revision: 1, seal_sha256: "b", parent_commit: "parent-b"});
  await tick();
  take(/bravo\/1\/review/).resolve({review_markdown: "Bravo preview"});
  await bravo;
  late.resolve({review_markdown: "Alpha preview"});
  await alpha;
  assert.match(element("modal-body").innerHTML, /parent-b.*Bravo preview/s);

  const confirm = element("btn-revert-confirm").onclick;
  const approved = confirm();
  await confirm();
  const reversal = take(/api\/revert/);
  assert.equal(reversal.body.proposal_id, "bravo");
  assert.equal(reversal.body.seal_sha256, "b");
  const review = ui.openProposalReviewModal("charlie", 1);
  take(/charlie\/1\/review/).resolve({review_markdown: "Charlie preview"});
  await review;
  reversal.resolve({published_commit: "new-head"});
  await approved;
  assert.equal(element("modal-backdrop").hidden, false);
  assert.match(element("modal-body").innerHTML, /Charlie preview/);

  const decision = element("btn-prop-publish").onclick();
  const publication = take(/api\/proposals\/decision/);
  assert.equal(publication.body.proposal_id, "charlie");
  const obsoleteReview = ui.openProposalReviewModal("delta", 1);
  const staleError = take(/delta\/1\/review/);
  ui.openModal({title: "Current modal", bodyHtml: "Current contents"});
  staleError.reject(new Error("old review error"));
  publication.resolve({});
  await obsoleteReview;
  await decision;
  assert.equal(element("modal-backdrop").hidden, false);
  assert.equal(element("modal-body").innerHTML, "Current contents");

  const evidence = (id, version, line) => ({
    source_id: id, version, start_line: line, end_line: line, total_lines: line, content: id + " evidence",
  });
  const oldDrawer = ui.openEvidenceDrawer({sourceId: "alpha", version: "v1", aroundLine: 11, citationId: "S1"});
  const oldEvidence = take(/alpha\/evidence\?version=v1&around_line=11/);
  ui.closeEvidenceDrawer();
  const drawer = ui.openEvidenceDrawer({sourceId: "bravo", version: "v2", aroundLine: 22, citationId: "S2"});
  take(/bravo\/evidence\?version=v2&around_line=22/).resolve(evidence("bravo", "v2", 22));
  await drawer;
  oldEvidence.resolve(evidence("alpha", "v1", 11));
  await oldDrawer;
  assert.equal(ui.state.drawer.version, "v2");
  assert.match(element("drawer-body").innerHTML, /highlight.*bravo evidence/);

  const previous = ui.loadDrawerWindow({start_line: 1});
  const oldWindow = take(/bravo\/evidence\?version=v2&start_line=1/);
  const latest = ui.loadDrawerWindow({start_line: 20});
  take(/bravo\/evidence\?version=v2&start_line=20/).resolve(evidence("bravo", "v2", 20));
  await latest;
  oldWindow.reject(new Error("old evidence error"));
  await previous;
  assert.equal(ui.state.drawer.startLine, 20);
  assert.match(element("drawer-body").innerHTML, /bravo evidence/);
  assert.equal(requests.length, 0);
})().catch((err) => { console.error(err); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-", str(ui_assets_dir() / "app.js")],
            input=script, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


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
        with (
            patch("knowledge_wiki.web_server.get_model_status", return_value={"slots": {}}),
            patch("knowledge_wiki.web_server.asr_status", return_value={}),
        ):
            status, _, raw = self._request("GET", "/api/bootstrap")
        self.assertEqual(status, 200)
        boot = json.loads(raw)["data"]
        self.assertEqual(boot["status"]["topics_count"], 1)
        self.assertEqual(boot["config"]["autonomy_mode"], "autonomous")

        # Explicitly build the issue before inspecting published updates.
        status, _, raw = self._request(
            "POST", "/api/briefing/build",
            body={"period": "daily"},
            headers={"X-TransFolio-Token": self.server.auth_token},
        )
        self.assertEqual(status, 200, raw)
        status, _, raw = self._request("GET", "/api/briefing?period=daily")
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

    def test_briefing_gets_are_read_only_and_explicit_build_reuses_issue(self) -> None:
        root = Path(self._tmp.name) / "empty-vault"
        init_vault(root, attachments_dir=root / "attachments", preferred_language="en")
        vault = self.server.vault = load_vault(root)

        def snapshot():
            return {
                path.relative_to(root).as_posix(): path.read_bytes()
                for path in root.rglob("*") if path.is_file()
            }

        head, before = vault.git_head(), snapshot()
        daily = "/api/briefing?period=daily&date=2026-01-02"
        legacy = daily + "&auto_build=1&include_captured=1"
        paths = (daily, legacy, "/api/briefing?period=weekly&week=2026-W01", daily)
        with patch("knowledge_wiki.briefing._local_client") as model:
            with (
                patch("knowledge_wiki.briefing.build_briefing") as core_build,
                patch("knowledge_wiki.web_server.build_briefing") as web_build,
                patch("knowledge_wiki.web_server.get_model_status", return_value={"slots": {}}),
                patch("knowledge_wiki.web_server.asr_status", return_value={}),
            ):
                for path in ("/", "/api/bootstrap", "/api/sources", "/"):
                    status, _, raw = self._request("GET", path)
                    self.assertEqual(status, 200, raw)
                for path in paths:
                    status, _, raw = self._request("GET", path)
                    self.assertEqual(status, 200, raw)
                    data = json.loads(raw)["data"]
                    self.assertFalse(data["exists"])
                    self.assertEqual(data["markdown"], "")
                    self.assertTrue(data["command_hint"])
                core_build.assert_not_called()
                web_build.assert_not_called()
            self.assertEqual(before, snapshot())
            self.assertEqual(head, vault.git_head())

            body = {"period": "daily", "date": "2026-01-02"}
            headers = {"X-TransFolio-Token": self.server.auth_token}
            status, _, raw = self._request("POST", "/api/briefing/build", body=body, headers=headers)
            self.assertEqual(status, 200, raw)
            self.assertEqual(json.loads(raw)["data"]["key"], "2026-01-02")
            built = snapshot()
            self.assertEqual(
                {path for path in built if built[path] != before.get(path)},
                {
                    vault.relpath(vault.lock_path),
                    "briefings/daily/2026-01-02.md",
                    "briefings/_index.md",
                    ".knowledge-wiki/briefings/daily/2026-01-02.json",
                    "START_HERE.md",
                },
            )
            status, _, raw = self._request("GET", legacy)
            self.assertEqual(status, 200, raw)
            self.assertIn("2026-01-02", json.loads(raw)["data"]["markdown"])
            self.assertEqual(built, snapshot())
            for options in ({}, {"force": "false"}):
                status, _, raw = self._request("POST", "/api/briefing/build", body={**body, **options}, headers=headers)
                self.assertEqual(status, 200, raw)
                self.assertTrue(json.loads(raw)["data"]["reused"])
                self.assertEqual(built, snapshot())
            status, _, raw = self._request("POST", "/api/briefing/build", body={**body, "force": True}, headers=headers)
            self.assertEqual(status, 200, raw)
            self.assertFalse(json.loads(raw)["data"].get("reused"))
            model.assert_not_called()
            self.assertEqual(head, vault.git_head())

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

    def test_ask_entry_points_expand_scope_only_for_one_request(self) -> None:
        quote = "Crystal lattice calibration was measured on the MLX platform."
        unrelated = "Dahlias grew taller in the north garden."
        for source_id, text in (("calibration", quote), ("garden", unrelated)):
            note = self.vault.root / f"{source_id}.md"
            note.write_text(text + "\n", encoding="utf-8")
            import_local_file(self.vault, note, kind="article", source_id=source_id, public_safe=True)

        def ask_cli(question: str, include: bool | None) -> dict[str, Any]:
            out = io.StringIO()
            args = ["--vault", str(self.vault.root), "ask", question, "--backend", "api"]
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = cli_main(args + (["--include-sources"] if include else []))
            self.assertEqual(code, 0, out.getvalue())
            return json.loads(out.getvalue())["data"]

        def ask_web(question: str, include: bool | None) -> dict[str, Any]:
            options = {"include_sources": include} if include is not None else {}
            return self._completed_source_job("/api/ask", {"question": question, "backend": "api", **options})

        def resolve(client, *args, **kwargs):
            kwargs["client_override"] = client
            return resolve_runtime_client(*args, **kwargs)

        bound_id = self.src["source_id"]
        for ask in (ask_cli, ask_web):
            for question, include, expected in (
                ("crystal lattice calibration", None, []),
                ("crystal lattice calibration", True, ["calibration"]),
                ("crystal lattice calibration", None, []),
                ("crystal lattice calibration", False, []),
                ("MLX", None, [bound_id]),
                ("MLX", True, [bound_id, "calibration"]),
            ):
                with self.subTest(entry=ask.__name__, question=question, include_sources=include):
                    client = _StubModelClient([{"answer_markdown": "", "citations": []}])
                    client.endpoint = "https://model.example.invalid/v1"
                    with patch("knowledge_wiki.runtime.resolve_runtime_client", side_effect=partial(resolve, client)) as route:
                        result = ask(question, include)
                    self.assertEqual([source["source_id"] for source in result["grounded_sources"]], expected)
                    if expected:
                        route.assert_called_once()
                        self.assertEqual(len(client.calls), 1)
                        prompt = client.calls[0]["messages"][1]["content"]
                        self.assertEqual(quote in prompt, include is True)
                        self.assertNotIn(unrelated, prompt)
                    else:
                        route.assert_not_called()
                        self.assertEqual(client.calls, [])

    def test_ask_web_rejects_non_boolean_scope_before_starting_a_job(self) -> None:
        headers = {"X-TransFolio-Token": self.server.auth_token}
        with patch.object(self.server.jobs, "start", return_value={}) as start:
            for value in ("true", 1, None):
                with self.subTest(value=value):
                    status, _, raw = self._request(
                        "POST", "/api/ask", body={"question": "MLX", "include_sources": value}, headers=headers,
                    )
                    self.assertEqual(status, 400, raw)
                    self.assertEqual(json.loads(raw)["error_code"], "INVALID_INPUT")
            start.assert_not_called()

    def test_dream_web_previews_require_boolean_opt_in_and_do_not_write(self) -> None:
        def snapshot():
            return self.vault.git_head(), {
                path.relative_to(self.vault.root): path.read_bytes()
                for path in self.vault.root.rglob("*") if path.is_file() and ".git" not in path.parts
            }

        before = snapshot()
        with (
            patch("knowledge_wiki.auto_dream._ai_route_candidates", return_value=([], [], {"status": "ok"})) as router,
            patch("knowledge_wiki.auto_dream.run_dream_synthesis") as synth,
        ):
            status, _, raw = self._request("GET", "/api/dream/scan?ai_router=1&force=1")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw)["data"]["ai_router"]["status"], "disabled")
            for options in ({}, {"ai_router": "false"}):
                data = self._completed_source_job("/api/dream/scan", options)
                self.assertEqual(data["ai_router"]["status"], "disabled")
            preview = self._completed_source_job("/api/dream/run", {"dry_run": True})
            self.assertEqual(preview["scanned"]["ai_router"]["status"], "disabled")
            router.assert_not_called()
            semantic = self._completed_source_job("/api/dream/scan", {"ai_router": True, "backend": "local"})
            self.assertEqual(semantic["ai_router"]["status"], "ok")
            router.assert_called_once()
            self.assertEqual(router.call_args.kwargs["backend"], "local")
            synth.assert_not_called()
        self.assertEqual(snapshot(), before)

    def test_dream_web_write_options_require_separate_boolean_authorizations(self) -> None:
        with patch("knowledge_wiki.web_server.run_auto_dream", return_value={}) as run:
            for body, expected in (
                ({}, (False, False)),
                ({"publish": True, "build_briefing": "false"}, (True, False)),
                ({"publish": "true", "build_briefing": True}, (False, True)),
            ):
                with self.subTest(body=body):
                    self._completed_source_job("/api/dream/run", body)
                    args = run.call_args.kwargs
                    self.assertEqual((args["auto_publish"], args["build_briefing_after"]), expected)

    def test_dream_web_execution_respects_vault_caps_and_rechecks_selected_rule_candidate(self) -> None:
        for index in range(3):
            note = self.vault.root / f"crystal-{index}.md"
            note.write_text(f"Crystal measurements in lattice {index}.\n", encoding="utf-8")
            import_local_file(self.vault, note, kind="article", title="Crystal Lattice Measurements", public_safe=True)
        config = read_vault_config(self.vault)
        config["dream"] = {"enabled": True, "max_topics_per_run": 0}
        save_vault_config(self.vault, config)
        with (
            patch("knowledge_wiki.auto_dream._ai_route_candidates") as router,
            patch("knowledge_wiki.auto_dream.run_topic_synthesis", return_value={"status": "pending"}) as synth,
        ):
            blocked = self._completed_source_job("/api/dream/run", {"max_topics": 3, "ai_router": True, "force": True})
            self.assertEqual(blocked["skipped_reason"], "budget_exhausted")
            router.assert_not_called()
            synth.assert_not_called()

            config["dream"]["max_topics_per_run"] = 3
            save_vault_config(self.vault, config)
            status, _, raw = self._request("GET", "/api/dream/scan")
            self.assertEqual(status, 200)
            candidate = json.loads(raw)["data"]["candidates"][0]
            self.assertEqual(candidate["operation"], "synthesize")
            unavailable = self._completed_source_job("/api/dream/run", {"topic_id": "missing-topic"})
            self.assertEqual(unavailable["skipped_reason"], "candidate_unavailable")
            synth.assert_not_called()
            executed = self._completed_source_job("/api/dream/run", {
                "topic_id": candidate["topic_id"], "source_ids": ["untrusted-input"],
            })
            self.assertEqual([row["topic_id"] for row in executed["executed"]], [candidate["topic_id"]])
            synth.assert_called_once()
            self.assertEqual(synth.call_args.args[2], candidate["add_source_ids"])
            self.assertIs(synth.call_args.kwargs["auto_publish"], False)
            cooled = self._completed_source_job("/api/dream/run", {"topic_id": candidate["topic_id"], "force": True})
            self.assertEqual(cooled["skipped_reason"], "cooldown")
            synth.assert_called_once()
            router.assert_not_called()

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

    def test_web_synthesis_requires_boolean_local_write_approval(self) -> None:
        original = (self.vault.wiki_dir / "local-inference.md").read_text(encoding="utf-8")
        title = "Follow-up"
        candidate = original.replace("Local Inference Benchmarks", title).replace("status: active", "status: needs_review")
        response = {"candidate_markdown": candidate, "summary_markdown": "- Added a follow-up."}
        client = _StubModelClient([response, response, response])
        request = {"title": title, "source_ids": [self.src["source_id"]], "backend": "local"}
        head = self.vault.git_head()
        with patch("knowledge_wiki.web_server.run_topic_synthesis", partial(run_topic_synthesis, client=client)):
            for topic, opt_in in (
                ("no-write-approval", {}),
                ("invalid-write-approval", {"publish": "true"}),
            ):
                with self.subTest(opt_in=opt_in):
                    pending = self._completed_source_job("/api/synthesize", {**request, "topic_id": topic, **opt_in})
                    self.assertEqual(pending["status"], "pending")
                    self.assertFalse((self.vault.wiki_dir / f"{topic}.md").exists())
                    self.assertEqual(self.vault.git_head(), head)

            published = self._completed_source_job("/api/synthesize", {
                **request, "topic_id": "approved-write", "publish": True,
            })
        self.assertEqual(published["status"], "published")
        self.assertTrue(published["needs_review"])
        self.assertEqual(published["published_commit"], self.vault.git_head())
        self.assertEqual(published["revert_command"], f"folio revert {self.vault.git_head()}")
        self.assertEqual(run_git(self.vault.root, ["rev-parse", "HEAD^"]).stdout.strip(), head)
        self.assertEqual(len(client.calls), 3)

    def test_two_step_revert(self) -> None:
        auth = {"X-TransFolio-Token": self.server.auth_token}
        commit = self.published["published_commit"]
        page = self.vault.wiki_dir / "local-inference.md"
        before = page.read_bytes()

        def prepare():
            status, _, raw = self._request("POST", "/api/revert", body={"commit": commit}, headers=auth)
            self.assertEqual(status, 200, raw)
            proposal = json.loads(raw)["data"]
            self.assertEqual(proposal["status"], "pending")
            self.assertEqual(proposal["parent_commit"], run_git(self.vault.root, ["rev-parse", "HEAD^"]).stdout.strip())
            self.assertEqual(self.vault.git_head(), commit)
            self.assertEqual(page.read_bytes(), before)
            return {key: proposal[key] for key in ("proposal_id", "revision", "seal_sha256")}

        cancelled = prepare()
        status, _, raw = self._request("POST", "/api/revert", body={**cancelled, "cancel": True}, headers=auth)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)["data"]["status"], "rejected")
        status, _, _ = self._request("POST", "/api/revert", body={**cancelled, "confirm": True}, headers=auth)
        self.assertEqual(status, 400)
        self.assertEqual(self.vault.git_head(), commit)
        self.assertEqual(page.read_bytes(), before)

        confirm = {**prepare(), "confirm": True}
        status, _, raw = self._request("POST", "/api/revert", body=confirm, headers=auth)
        self.assertEqual(status, 200, raw)
        result = json.loads(raw)["data"]
        self.assertEqual(result["status"], "published")
        self.assertFalse(page.exists())
        self.assertEqual(run_git(self.vault.root, ["rev-parse", "HEAD^"]).stdout.strip(), commit)

        status, _, raw = self._request("POST", "/api/revert", body=confirm, headers=auth)
        self.assertEqual(status, 200, raw)
        self.assertEqual(json.loads(raw)["data"]["published_commit"], result["published_commit"])
        self.assertEqual(self.vault.git_head(), result["published_commit"])


if __name__ == "__main__":
    unittest.main()
