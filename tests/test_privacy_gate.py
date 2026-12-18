"""Comprehensive offline tests for PrivacyGate, topic taint guard, and MCP redaction."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from knowledge_wiki.auto_digest import (
    ClaudeDigestRunner,
    CodexDigestRunner,
    CustomCommandDigestRunner,
    run_auto_digest,
)
from knowledge_wiki.capture import (
    capture_url,
    import_local_file,
    read_source_evidence,
)
from knowledge_wiki.cli import build_parser
from knowledge_wiki.clippings import scan_clippings
from knowledge_wiki.dream import prepare_dream
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.local_ops import (
    run_digest,
    run_local_digest,
    run_skim,
    run_translate,
)
from knowledge_wiki.mcp_server import KnowledgeWikiMcpServer
from knowledge_wiki.model_client import ModelClient
from knowledge_wiki.privacy import (
    assert_endpoint_allowed,
    effective_source_privacy,
    effective_source_privacy_by_id,
    infer_source_privacy_scope,
)
from knowledge_wiki.proposals import (
    amend_proposal,
    prepare_ingest,
    seal_proposal,
)
from knowledge_wiki.publish import publish_proposal
from knowledge_wiki.runtime import run_grounded_qa, run_topic_synthesis
from knowledge_wiki.vault import (
    atomic_write_json,
    init_vault,
    load_vault,
    read_vault_config,
    save_vault_config,
)


def _minimal_pdf_bytes(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    return (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        + f"4 0 obj << /Length {len(stream)} >>\nstream\n".encode("ascii")
        + stream
        + b"\nendstream\nendobj\n%%EOF\n"
    )


class TestPrivacyGate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "vault"
        init_vault(self.root)
        self.vault = load_vault(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_candidate(self, name: str, *, title: str, quote_source_id: str, quote: str, extra_quotes: list[tuple[str, str]] | None = None, privacy_scope: str | None = None) -> tuple[Path, Path]:
        drafts = self.root / "library"
        drafts.mkdir(parents=True, exist_ok=True)
        cand = drafts / f"{name}.md"
        summ = drafts / f"{name}-summary.md"
        fm_extra = f"privacy_scope: {privacy_scope}\n" if privacy_scope else ""
        refs = [f'- [S1] `{quote_source_id}`: "{quote}"']
        body_cites = "[S1]"
        for idx, (sid, q) in enumerate(extra_quotes or [], start=2):
            refs.append(f'- [S{idx}] `{sid}`: "{q}"')
            body_cites += f" [S{idx}]"
        cand.write_text(
            f"---\ntitle: {title}\nsummary: Summary for {title}\ntags: [privacy]\n{fm_extra}---\n\n"
            f"Key verified finding for {title} {body_cites}.\n\n## Sources\n" + "\n".join(refs) + "\n",
            encoding="utf-8",
        )
        summ.write_text(f"Update {title}.\n", encoding="utf-8")
        return cand, summ

    def test_classification_defaults_pdf_and_flag_tightening(self) -> None:
        self.assertEqual(infer_source_privacy_scope(), "local_only")
        self.assertEqual(infer_source_privacy_scope(canonical_url="https://example.com"), "public")
        self.assertEqual(infer_source_privacy_scope(public_safe=True), "public")
        self.assertEqual(infer_source_privacy_scope(canonical_url="https://example.com", explicit_local_only=True), "local_only")
        self.assertEqual(effective_source_privacy(self.vault, {}), "public")

        pdf_path = Path(self.tmp.name) / "board-memo.pdf"
        pdf_path.write_bytes(_minimal_pdf_bytes("Confidential quarterly memo with private numbers 42."))
        cap = capture_url(self.vault, str(pdf_path))
        self.assertEqual(cap["privacy_scope"], "local_only")
        self.assertEqual(effective_source_privacy_by_id(self.vault, cap["source_id"]), "local_only")

        note_path = Path(self.tmp.name) / "public-note.md"
        note_path.write_text("Public article sentence verified cleanly.\n", encoding="utf-8")
        pub = import_local_file(
            self.vault, note_path, kind="article", source_id="pub-note",
            original_url="https://example.org/post", public_safe=True,
        )
        self.assertEqual(pub["privacy_scope"], "public")

        tightened = import_local_file(self.vault, note_path, kind="article", source_id="pub-note", original_url="https://example.org/post", local_only=True)
        self.assertEqual(tightened["privacy_scope"], "local_only")
        self.assertEqual(effective_source_privacy_by_id(self.vault, "pub-note"), "local_only")

    def test_import_source_id_preserves_existing_history(self) -> None:
        data = b"Existing private evidence."
        legacy = import_local_file(
            self.vault, self.root / "旧笔记.md", kind="article", source_id="import-source",
            _snapshot=data,
        )
        self.assertEqual(legacy["source_id"], "import-source")
        another_version = import_local_file(
            self.vault, self.root / "后来归到旧组.md", kind="article", source_id="import-source",
            _snapshot=b"A second registered version from a different local filename.",
        )
        registry_path = self.vault.source_registry_dir / "import-source.json"
        before_unrelated = registry_path.read_bytes()
        unrelated = import_local_file(
            self.vault, self.root / "其他笔记.md", kind="article", public_safe=True, _snapshot=data,
        )
        self.assertRegex(unrelated["source_id"], r"^import-source-[0-9a-f]{12}$")
        self.assertEqual(unrelated["privacy_scope"], "public")
        self.assertEqual(registry_path.read_bytes(), before_unrelated)

        for filename, flags in (("旧笔记.md", {}), ("ordinary.md", {"source_id": "import-source"})):
            with self.subTest(filename=filename):
                imported = import_local_file(
                    self.vault, self.root / filename, kind="article", public_safe=True,
                    _snapshot=data, **flags,
                )
                self.assertEqual(imported["source_id"], legacy["source_id"])
                self.assertEqual(imported["privacy_scope"], "local_only")

        metadata = self.root / another_version["metadata_path"]
        record = json.loads(metadata.read_text(encoding="utf-8"))
        del record["details"]["imported_filename"]
        metadata.write_text(json.dumps(record), encoding="utf-8")
        uncertain = import_local_file(
            self.vault, self.root / "历史名称未知.md", kind="article", public_safe=True,
            _snapshot=b"Different file with ambiguous legacy provenance.",
        )
        self.assertEqual(uncertain["source_id"], legacy["source_id"])
        self.assertEqual(uncertain["privacy_scope"], "local_only")

        migrated_name = import_local_file(self.vault, self.root / "Café 报告.md", kind="article", _snapshot=data)
        self.assertRegex(migrated_name["source_id"], r"^import-caf-[0-9a-f]{12}$")
        ascii_source = import_local_file(self.vault, self.root / "Caf.md", kind="article", public_safe=True, _snapshot=data)
        self.assertEqual(ascii_source["source_id"], "import-caf")
        reimported = import_local_file(
            self.vault, self.root / "Cafe\u0301 报告.md", kind="article", public_safe=True,
            _snapshot=b"New private material.",
        )
        self.assertEqual(reimported["source_id"], migrated_name["source_id"])
        self.assertEqual(reimported["privacy_scope"], "local_only")

        for stem, source_id, public_safe in (
            ("Résumé 报告", "import-r-sum", True),
            ("Re\u0301sume\u0301 报告", "import-re-sume", False),
        ):
            old = import_local_file(
                self.vault, self.root / f"{stem}.md", kind="article", source_id=source_id,
                public_safe=public_safe, _snapshot=data,
            )
            self.assertEqual(old["privacy_scope"], "public" if public_safe else "local_only")
        for stem in ("Résumé 报告", "Re\u0301sume\u0301 报告"):
            with self.subTest(stem=stem):
                saved = import_local_file(
                    self.vault, self.root / f"{stem}.md", kind="article", public_safe=True, _snapshot=data,
                )
                self.assertEqual(saved["source_id"], "import-re-sume")
                self.assertEqual(saved["privacy_scope"], "local_only")

    def test_cli_import_preserves_frontmatter_in_bom_markdown(self) -> None:
        note = Path(self.tmp.name) / "bom-note.md"
        document = b"---\ntitle: Original title\n---\n\nOriginal evidence.\n"
        content = b"\xef\xbb\xbf" + document
        note.write_bytes(content)
        proc = subprocess.run(
            [sys.executable, "-m", "knowledge_wiki", "--vault", str(self.root), "import", str(note), "--kind", "article", "--public-safe"],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)["data"]
        self.assertEqual(result["privacy_scope"], "public")
        self.assertIs(result["public_safe"], True)
        self.assertEqual((self.root / result["evidence_path"]).read_bytes(), document)
        self.assertEqual(note.read_bytes(), content)

    def _assert_reader_import_access(self, source_id: str, marker: str, *, public: bool) -> None:
        reader = KnowledgeWikiMcpServer(default_vault=self.root, profile="reader")
        with patch("knowledge_wiki.mcp_server.read_source_evidence", wraps=read_source_evidence) as read_evidence:
            response = reader.call_tool("wiki_read_evidence", {"source_id": source_id})
        self.assertEqual(read_evidence.call_count, int(public))
        payload = json.loads(response["content"][0]["text"])
        self.assertIs(response["isError"], not public)
        if public:
            self.assertIn(marker, payload["data"]["content"])
        else:
            self.assertEqual(payload["error_code"], ErrorCode.PRIVACY_BLOCKED)
            self.assertNotIn(marker, json.dumps(payload))

    def test_cli_import_provenance_requires_current_public_permission(self) -> None:
        note = Path(self.tmp.name) / "cli-origin.md"
        marker = "Synthetic CLI evidence marker."
        note.write_text(marker, encoding="utf-8")
        url = "https://example.invalid/cli-origin"

        def run_import(source_id: str, *flags: str) -> tuple[int, dict]:
            proc = subprocess.run(
                [sys.executable, "-m", "knowledge_wiki", "--vault", str(self.root), "import",
                 str(note), "--kind", "article", "--source-id", source_id, "--url", url, *flags],
                capture_output=True, text=True, timeout=20,
            )
            return proc.returncode, json.loads(proc.stdout)

        for source_id, flags, public in (
            ("cli-default", (), False),
            ("cli-approved", ("--public-safe",), True),
            ("cli-default", ("--public-safe",), False),
            ("cli-approved", (), False),
        ):
            with self.subTest(source_id=source_id, flags=flags):
                code, payload = run_import(source_id, *flags)
                self.assertEqual(code, 0, payload)
                self.assertEqual(payload["data"]["privacy_scope"], "public" if public else "local_only")
                self.assertIs(payload["data"]["public_safe"], public)
                metadata = json.loads((self.root / payload["data"]["metadata_path"]).read_text(encoding="utf-8"))
                self.assertEqual(metadata["original_url"], url)
                self.assertEqual(metadata["canonical_url"], url)
                self._assert_reader_import_access(source_id, marker, public=public)

        code, payload = run_import("cli-conflict", "--local-only", "--public-safe")
        self.assertEqual(code, WikiError(ErrorCode.INVALID_INPUT, "").exit_code)
        self.assertEqual(payload["error_code"], ErrorCode.INVALID_INPUT)
        self.assertFalse((self.vault.source_registry_dir / "cli-conflict.json").exists())

    def test_mcp_import_provenance_requires_boolean_public_permission(self) -> None:
        note = Path(self.tmp.name) / "mcp-origin.md"
        marker = "Synthetic MCP evidence marker."
        note.write_text(marker, encoding="utf-8")
        url = "https://example.invalid/mcp-origin"
        writer = KnowledgeWikiMcpServer(default_vault=self.root, profile="full")

        for source_id, options, public in (
            ("mcp-default", {}, False),
            ("mcp-denied", {"public_safe": False}, False),
            ("mcp-approved", {"public_safe": True}, True),
            ("mcp-denied", {"public_safe": True}, False),
            ("mcp-approved", {"public_safe": False}, False),
        ):
            with self.subTest(source_id=source_id, options=options):
                result = writer.call_tool("wiki_import", {
                    "path": str(note), "kind": "article", "source_id": source_id, "url": url, **options,
                })
                self.assertFalse(result["isError"], result)
                data = json.loads(result["content"][0]["text"])["data"]
                self.assertEqual(data["privacy_scope"], "public" if public else "local_only")
                self.assertIs(data["public_safe"], public)
                metadata = json.loads((self.root / data["metadata_path"]).read_text(encoding="utf-8"))
                self.assertEqual(metadata["original_url"], url)
                self._assert_reader_import_access(source_id, marker, public=public)

        opened_paths = []
        open_path = Path.open

        def record_open(path, *args, **kwargs):
            opened_paths.append(path)
            return open_path(path, *args, **kwargs)

        for options in (
            {"public_safe": "false"}, {"public_safe": 1}, {"public_safe": None},
            {"public_safe": True, "local_only": True}, {"public_safe": True, "local_only": "false"},
        ):
            with self.subTest(options=options), patch.object(Path, "open", record_open):
                opened_paths.clear()
                rejected = writer.call_tool("wiki_import", {
                    "path": str(note), "kind": "article", "source_id": "mcp-rejected", "url": url, **options,
                })
                self.assertNotIn(note.resolve(), opened_paths)
                self.assertTrue(rejected["isError"], rejected)
                payload = json.loads(rejected["content"][0]["text"])
                self.assertEqual(payload["error_code"], ErrorCode.INVALID_INPUT)
                self.assertFalse((self.vault.source_registry_dir / "mcp-rejected.json").exists())

    def test_reimport_preserves_privacy_from_an_older_version(self) -> None:
        url = "https://example.org/versioned-original"
        cases = (
            ("explicit-private", {"privacy_scope": "local_only"}, "local_only"),
            ("legacy-local-file", {"public_safe": False, "original_url": "file:///local.md"}, "local_only"),
            ("legacy-public-url", {"public_safe": False, "original_url": url}, "public"),
            ("missing", None, "local_only"),
            ("invalid-json", "invalid JSON", "local_only"),
            ("invalid-document", [], "local_only"),
            ("no-privacy-data", {}, "local_only"),
            ("invalid-scope", {"privacy_scope": "unknown", "original_url": url}, "local_only"),
            ("invalid-public-safe", {"public_safe": "true", "original_url": url}, "local_only"),
            ("out-of-bounds", {"privacy_scope": "public"}, "local_only"),
        )
        for name, metadata, expected in cases:
            with self.subTest(name=name):
                note = Path(self.tmp.name) / f"{name}.md"
                note.write_text("Historical evidence without later local annotations.\n", encoding="utf-8")
                historical = import_local_file(self.vault, note, kind="article", original_url=url, public_safe=True)
                note.write_text("Current separate evidence.\n", encoding="utf-8")
                current = import_local_file(self.vault, note, kind="article", original_url=url, public_safe=True)
                self.assertEqual(current["privacy_scope"], "public")

                path = self.root / historical["metadata_path"]
                if metadata is None:
                    path.unlink()
                elif name == "invalid-json":
                    path.write_text(metadata, encoding="utf-8")
                elif name == "out-of-bounds":
                    registry_path = self.vault.source_registry_dir / f"{historical['source_id']}.json"
                    registry = json.loads(registry_path.read_text(encoding="utf-8"))
                    registry["versions"][0]["version"] = "../outside"
                    registry_path.write_text(json.dumps(registry), encoding="utf-8")
                else:
                    path.write_text(json.dumps(metadata), encoding="utf-8")

                note.write_text("Updated copy of the same research material.\n", encoding="utf-8")
                new = import_local_file(self.vault, note, kind="article", original_url=url, public_safe=True)
                self.assertEqual(new["privacy_scope"], expected)
                self.assertEqual(effective_source_privacy_by_id(self.vault, new["source_id"]), expected)
                self.assertIs(new["public_safe"], expected == "public")

    def test_reused_import_rejects_unreadable_version_metadata(self) -> None:
        note = Path(self.tmp.name) / "broken-metadata.md"
        note.write_text("Read-only synthetic evidence.\n", encoding="utf-8")
        imported = import_local_file(self.vault, note, kind="article", public_safe=True)
        path = self.root / imported["metadata_path"]
        path.write_text("null", encoding="utf-8")
        registry = self.vault.source_registry_dir / f"{imported['source_id']}.json"
        before = registry.read_bytes()

        with self.assertRaises(WikiError) as caught:
            import_local_file(self.vault, note, kind="article", public_safe=True)
        self.assertEqual(caught.exception.error_code, ErrorCode.INVALID_INPUT)
        self.assertEqual(registry.read_bytes(), before)
        self.assertEqual(path.read_text(encoding="utf-8"), "null")

    def test_model_client_blocks_non_loopback_with_zero_http_and_allows_loopback(self) -> None:
        client = ModelClient("https://api.example.com/v1", "cloud-model")
        with patch.object(client, "_post_chat") as post:
            with self.assertRaises(WikiError) as caught:
                client.chat([{"role": "user", "content": "secret"}], privacy_scope="local_only")
            self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
            self.assertEqual(caught.exception.repair_hints["reason"], "non_loopback_endpoint")
            post.assert_not_called()
        assert_endpoint_allowed("http://127.0.0.1:8001/v1", privacy_scope="local_only", target="llm_local")
        assert_endpoint_allowed("http://localhost:11434/v1", privacy_scope="local_only", target="llm_local")

    def test_auto_digest_blocks_external_cli_even_without_installed_cli(self) -> None:
        note = Path(self.tmp.name) / "private.md"
        note.write_text("Private note content for local processing only.\n", encoding="utf-8")
        imp = import_local_file(self.vault, note, kind="article", source_id="priv-doc")
        self.assertEqual(imp["privacy_scope"], "local_only")

        with patch("knowledge_wiki.auto_digest.shutil.which", return_value=None), patch(
            "knowledge_wiki.auto_digest._run_in_digest_workspace"
        ) as run_ws:
            for backend in ("auto", "pi", "codex", "claude", "command"):
                with self.assertRaises(WikiError) as caught:
                    run_auto_digest(self.vault, "priv-doc", backend=backend)
                self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
            for runner in (CodexDigestRunner(), ClaudeDigestRunner(), CustomCommandDigestRunner("echo {vault}")):
                with self.assertRaises(WikiError) as caught:
                    run_auto_digest(self.vault, "priv-doc", runner=runner)
                self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
            run_ws.assert_not_called()

    def test_private_reading_rejects_external_and_unverifiable_transports(self) -> None:
        note = Path(self.tmp.name) / "private.md"
        note.write_text("Private document with a unique evidence marker.\n")
        source = import_local_file(self.vault, note, kind="article")
        source_id, version = source["source_id"], source["version"]
        config = read_vault_config(self.vault)
        config["models"] = {"llm_local": {"model": "local", "endpoint": "http://127.0.0.1:8001/v1"}}
        save_vault_config(self.vault, config)
        evidence = self.root / source["evidence_path"]
        out = self.vault.library_dir / source_id / version
        out.mkdir(parents=True)
        existing = {out / name: name.encode() for name in ("digest.md", "skim.md", "translation.md")}
        for path, content in existing.items():
            path.write_bytes(content)
        original = {evidence: evidence.read_bytes(), **existing}
        chat = Mock(side_effect=AssertionError("private data reached unsafe client"))
        with patch("knowledge_wiki.auto_digest.resolve_digest_runner") as external:
            for operation in (run_digest, run_skim, run_translate):
                for backend in ("pi", "codex", "claude", "command", "unknown"):
                    with self.subTest(operation=operation.__name__, backend=backend):
                        with self.assertRaises(WikiError) as caught:
                            operation(self.vault, source_id, backend=backend, force=True)
                        self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
            for operation in (run_skim, run_translate, run_local_digest):
                for endpoint in (None, "https://model.example/v1", "pi://localhost", "http://[invalid"):
                    with self.subTest(operation=operation.__name__, endpoint=endpoint):
                        client = SimpleNamespace(endpoint=endpoint, model="untrusted", chat=chat)
                        with self.assertRaises(WikiError) as caught:
                            operation(self.vault, source_id, client=client, force=True)
                        self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
            external.assert_not_called()
        chat.assert_not_called()
        self.assertEqual({path: path.read_bytes() for path in original}, original)

    def test_explicit_local_reading_rejects_remote_route_for_public_sources(self) -> None:
        note = Path(self.tmp.name) / "public.md"
        note.write_text("Public evidence approved for external processing.\n")
        source = import_local_file(self.vault, note, kind="article", public_safe=True)
        source_id = source["source_id"]
        endpoint = "https://model.example/v1"
        config = read_vault_config(self.vault)
        config["models"] = {"llm_local": {"model": "remote", "endpoint": endpoint}}
        save_vault_config(self.vault, config)
        chat = Mock(side_effect=AssertionError("explicit local operation reached remote client"))
        remote = SimpleNamespace(endpoint=endpoint, model="remote", chat=chat)
        operations = (
            (run_skim, {"local": True}),
            (run_translate, {"backend": "local"}),
            (run_digest, {"backend": "local"}),
            (run_digest, {"local": True}),
            (run_local_digest, {}),
        )
        with patch.object(ModelClient, "_post_chat") as post:
            for operation, options in operations:
                for client in (remote, None):
                    with self.subTest(operation=operation.__name__, options=options, override=bool(client)):
                        with self.assertRaises(WikiError) as caught:
                            operation(self.vault, source_id, client=client, force=True, **options)
                        self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
            post.assert_not_called()
        chat.assert_not_called()
        self.assertEqual(effective_source_privacy_by_id(self.vault, source_id), "public")

    def test_digest_auto_uses_local_for_an_unclassified_pinned_version(self) -> None:
        note = Path(self.tmp.name) / "versioned.md"
        note.write_text("Old version imported before this authorization was known.\n")
        old = import_local_file(self.vault, note, kind="article", source_id="versioned", public_safe=True)
        note.write_text("New version with its own explicit publication authorization.\n")
        import_local_file(self.vault, note, kind="article", source_id="versioned", public_safe=True)
        path = self.root / old["metadata_path"]
        path.unlink()
        with patch("knowledge_wiki.local_ops.run_local_digest", return_value={"ok": True}) as local, patch(
            "knowledge_wiki.auto_digest.resolve_digest_runner", side_effect=AssertionError("picked external runner")
        ) as external:
            for metadata in (None, "{", "null"):
                with self.subTest(metadata=metadata):
                    if metadata is not None:
                        path.write_text(metadata)
                    self.assertTrue(run_digest(self.vault, "versioned", version=old["version"])["ok"])
                    self.assertEqual(local.call_args.kwargs["version"], old["version"])
            external.assert_not_called()

    def test_private_digest_auto_and_explicit_local_use_loopback_model(self) -> None:
        note = Path(self.tmp.name) / "private.md"
        marker = "Quantized KV caching lowered peak memory by 42 percent in the device benchmark."
        note.write_text(marker + "\n")
        source = import_local_file(self.vault, note, kind="paper", source_id="private")
        public = import_local_file(self.vault, note, kind="paper", source_id="public", public_safe=True)
        config = read_vault_config(self.vault)
        config["preferred_language"] = "en"
        config["models"] = {
            "llm_local": {"model": "loopback-fixture", "endpoint": "http://127.0.0.1:8001/v1"},
            "llm_strong": {"model": "cloud-fixture", "endpoint": "https://model.example/v1"},
        }
        save_vault_config(self.vault, config)
        response = {"choices": [{"message": {"content": json.dumps({
            "description": "Quantized KV caching offsets peak memory pressure on a test device.",
            "five_cs": "The study examines the memory requirements of local model inference.",
            "method": "The authors measured peak unified memory in a device benchmark.",
            "results": "Quantizing the KV cache lowered peak memory by 42 percent in the benchmark.",
            "limitations": "The experiment covers one device and one performance workload.",
        })}}]}
        head = self.vault.git_head()
        evidence = self.root / source["evidence_path"]
        original = evidence.read_bytes()
        with patch("knowledge_wiki.local_ops.acquire_compute_lock"), patch(
            "knowledge_wiki.auto_digest.resolve_digest_runner"
        ) as external, patch.object(ModelClient, "_post_chat", return_value=response) as post:
            for backend in ("auto", "local"):
                with self.subTest(backend=backend):
                    result = run_digest(self.vault, source["source_id"], backend=backend, force=True)
                    self.assertTrue(result["validation"]["valid"], result)
                    self.assertEqual(result["privacy_scope"], "local_only")
            public_digest = run_digest(self.vault, public["source_id"], backend="local")
            self.assertTrue(public_digest["validation"]["valid"], public_digest)
            self.assertEqual(public_digest["privacy_scope"], "public")
            self.assertEqual(post.call_count, 3)
            for call in post.call_args_list:
                payload = call.args[0]
                self.assertEqual(payload["model"], "loopback-fixture")
                self.assertIn(marker, payload["messages"][1]["content"])
            external.assert_not_called()
        self.assertEqual(evidence.read_bytes(), original)
        self.assertEqual(self.vault.git_head(), head)

    def test_unavailable_local_digest_preserves_original_and_does_not_fall_back(self) -> None:
        note = Path(self.tmp.name) / "private.md"
        note.write_text("Private research note.\n")
        source = import_local_file(self.vault, note, kind="article")
        source_id, version = source["source_id"], source["version"]
        config = read_vault_config(self.vault)
        config["models"] = {"llm_strong": {"model": "cloud", "endpoint": "https://model.example/v1"}}
        save_vault_config(self.vault, config)
        evidence = self.root / source["evidence_path"]
        digest = self.vault.library_dir / source_id / version / "digest.md"
        digest.parent.mkdir(parents=True)
        digest.write_bytes(b"previous reading")
        before = evidence.read_bytes(), digest.read_bytes()
        with patch("knowledge_wiki.auto_digest.resolve_digest_runner") as external, patch(
            "knowledge_wiki.model_client.ModelClient._post_chat"
        ) as model, self.assertRaises(WikiError) as caught:
            run_digest(self.vault, source_id, force=True)
        self.assertEqual(caught.exception.error_code, ErrorCode.MODEL_UNAVAILABLE)
        self.assertEqual(caught.exception.repair_hints["setup_command"], "folio model detect --apply")
        self.assertIn("evidence", caught.exception.repair_hints["suggested_actions"][1])
        self.assertEqual((evidence.read_bytes(), digest.read_bytes()), before)
        external.assert_not_called()
        model.assert_not_called()

    def test_topic_taint_guard_promotion_amend_and_dream(self) -> None:
        pub_file = Path(self.tmp.name) / "pub.md"
        pub_quote = "Public benchmark quote about inference throughput."
        pub_file.write_text(pub_quote + "\n", encoding="utf-8")
        import_local_file(self.vault, pub_file, kind="paper", source_id="pub-paper", public_safe=True)

        priv_file = Path(self.tmp.name) / "priv.md"
        priv_quote = "Confidential internal benchmark latency result."
        priv_file.write_text(priv_quote + "\n", encoding="utf-8")
        import_local_file(self.vault, priv_file, kind="paper", source_id="priv-paper", local_only=True)

        snap = prepare_ingest(self.vault, "shared-topic", ["pub-paper"], title="Shared Topic")
        self.assertEqual(snap["privacy_scope"], "public")
        cand, summ = self._write_candidate("c1", title="Shared Topic", quote_source_id="pub-paper", quote=pub_quote)
        sealed = seal_proposal(self.vault, snap["run_id"], cand, summ)
        publish_proposal(self.vault, sealed["proposal_id"], 1, sealed["seal_sha256"])

        with self.assertRaises(WikiError) as caught:
            prepare_ingest(self.vault, "shared-topic", ["priv-paper"])
        self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
        self.assertEqual(caught.exception.repair_hints["reason"], "local_only_in_public_topic")

        with self.assertRaises(WikiError) as dream_caught:
            prepare_dream(self.vault, "shared-topic", add_source_ids=["priv-paper"])
        self.assertEqual(dream_caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)

        promoted = prepare_ingest(self.vault, "shared-topic", ["priv-paper"], promote_topic_local_only=True)
        self.assertEqual(promoted["privacy_scope"], "local_only")
        self.assertTrue(promoted["promoted_to_local_only"])
        cand2, summ2 = self._write_candidate(
            "c2", title="Shared Topic", quote_source_id="pub-paper", quote=pub_quote, extra_quotes=[("priv-paper", priv_quote)]
        )
        r1 = seal_proposal(self.vault, promoted["run_id"], cand2, summ2)
        self.assertEqual(r1["privacy_scope"], "local_only")
        r2 = amend_proposal(self.vault, r1["proposal_id"], 1, cand2, summ2)
        self.assertEqual(r2["privacy_scope"], "local_only")
        publish_proposal(self.vault, r2["proposal_id"], 2, r2["seal_sha256"])

        relation = json.loads((self.vault.topic_relations_dir / "shared-topic.json").read_text(encoding="utf-8"))
        self.assertEqual(relation["privacy_scope"], "local_only")

    def test_frozen_mcp_redaction_blocking_resources_and_opt_in(self) -> None:
        pub_file = Path(self.tmp.name) / "open.md"
        pub_quote = "Openly published memory bandwidth observation."
        pub_file.write_text(pub_quote + "\n", encoding="utf-8")
        import_local_file(self.vault, pub_file, kind="paper", source_id="open-src", public_safe=True)

        priv_file = Path(self.tmp.name) / "secret.md"
        priv_quote = "TopSecretProjectAlpha unreleased revenue projection."
        priv_file.write_text(priv_quote + "\n", encoding="utf-8")
        import_local_file(self.vault, priv_file, kind="paper", source_id="secret-src", local_only=True)

        # Publish one public topic and one local_only topic.
        s_pub = prepare_ingest(self.vault, "open-topic", ["open-src"], title="Open Topic")
        c_pub, m_pub = self._write_candidate("open", title="Open Topic", quote_source_id="open-src", quote=pub_quote)
        c_pub.write_text(c_pub.read_text().replace("tags: [privacy]", "tags: [privacy]\nstale_after: 2000-01-01"))
        p_pub = seal_proposal(self.vault, s_pub["run_id"], c_pub, m_pub)
        publish_proposal(self.vault, p_pub["proposal_id"], 1, p_pub["seal_sha256"])

        s_priv = prepare_ingest(self.vault, "secret-topic", ["secret-src"], title="TopSecretProjectAlpha")
        c_priv, m_priv = self._write_candidate("secret", title="TopSecretProjectAlpha", quote_source_id="secret-src", quote=priv_quote)
        c_priv.write_text(c_priv.read_text().replace("tags: [privacy]", "tags: [privacy]\nstale_after: 2000-01-01"))
        p_priv = seal_proposal(self.vault, s_priv["run_id"], c_priv, m_priv)
        publish_proposal(self.vault, p_priv["proposal_id"], 1, p_priv["seal_sha256"])

        mcp = KnowledgeWikiMcpServer(default_vault=self.root, profile="full")

        def call(tool: str, args: dict | None = None) -> tuple[bool, dict]:
            res = mcp.call_tool(tool, args or {})
            return res["isError"], json.loads(res["content"][0]["text"])

        # Single-item reads block local_only with PRIVACY_BLOCKED, allow public.
        is_err, payload = call("wiki_read_evidence", {"source_id": "secret-src"})
        self.assertTrue(is_err)
        self.assertEqual(payload["error_code"], ErrorCode.PRIVACY_BLOCKED)
        is_err, payload = call("wiki_read_evidence", {"source_id": "open-src"})
        self.assertFalse(is_err)
        self.assertIn(pub_quote, payload["data"]["content"])

        is_err, payload = call("wiki_show", {"topic": "secret-topic"})
        self.assertTrue(is_err)
        self.assertEqual(payload["error_code"], ErrorCode.PRIVACY_BLOCKED)
        is_err, payload = call("wiki_show", {"topic": "open-topic"})
        self.assertFalse(is_err)
        self.assertEqual(payload["data"]["topic_id"], "open-topic")

        # List/search/status redact local_only without failing.
        _, sources = call("wiki_sources")
        self.assertEqual([s["source_id"] for s in sources["data"]["sources"]], ["open-src"])
        self.assertEqual(sources["data"]["redacted_local_only_count"], 1)

        _, topics = call("wiki_topics")
        self.assertEqual([t["topic_id"] for t in topics["data"]["topics"]], ["open-topic"])
        self.assertEqual(topics["data"]["redacted_local_only_count"], 1)

        _, search = call("wiki_search", {"query": "Key verified finding", "limit": 1})
        self.assertEqual([h["topic_id"] for h in search["data"]["hits"]], ["open-topic"])
        self.assertEqual(search["data"]["redacted_local_only_count"], 1)

        _, status = call("wiki_status")
        self.assertEqual(status["data"]["sources_count"], 1)
        self.assertEqual(status["data"]["topics_count"], 1)
        self.assertEqual(status["data"]["redacted_local_only_sources_count"], 1)
        self.assertEqual(status["data"]["redacted_local_only_topics_count"], 1)
        self.assertEqual(status["data"]["redacted_local_only_count"], 2)

        _, lint = call("wiki_lint")
        self.assertEqual(lint["data"]["topic_count"], 1)
        self.assertEqual(lint["data"]["diagnostic_count"], len(lint["data"]["diagnostics"]))
        self.assertEqual(
            [item["topic_id"] for item in lint["data"]["diagnostics"] if item["code"] == "STALE_PAGE"], ["open-topic"],
        )
        self.assertNotIn("secret-topic", json.dumps(lint))

        # Resources do not leak local_only topic titles or summaries.
        idx_resp = mcp.handle_message({"jsonrpc": "2.0", "id": 10, "method": "resources/read", "params": {"uri": "transfolio://index"}})
        idx_text = idx_resp["result"]["contents"][0]["text"]
        self.assertIn("Open Topic", idx_text)
        self.assertNotIn("TopSecretProjectAlpha", idx_text)
        self.assertNotIn("secret-topic", idx_text)

        st_resp = mcp.handle_message({"jsonrpc": "2.0", "id": 11, "method": "resources/read", "params": {"uri": "transfolio://status"}})
        st_json = json.loads(st_resp["result"]["contents"][0]["text"])
        self.assertEqual(st_json["redacted_local_only_count"], 2)

        # Opting in exposes local_only entries again.
        cfg = read_vault_config(self.vault)
        cfg["privacy"] = {"mcp_expose_local_only": True}
        save_vault_config(self.vault, cfg)
        is_err, payload = call("wiki_read_evidence", {"source_id": "secret-src"})
        self.assertFalse(is_err)
        self.assertIn(priv_quote, payload["data"]["content"])
        is_err, payload = call("wiki_show", {"topic": "secret-topic"})
        self.assertFalse(is_err)
        self.assertEqual(payload["data"]["topic_id"], "secret-topic")
        _, lint = call("wiki_lint")
        self.assertEqual(lint["data"]["topic_count"], 2)
        self.assertEqual(lint["data"]["diagnostic_count"], len(lint["data"]["diagnostics"]))
        self.assertEqual(
            [item["topic_id"] for item in lint["data"]["diagnostics"] if item["code"] == "STALE_PAGE"],
            ["open-topic", "secret-topic"],
        )

    def test_pinned_version_and_clipping_context_stay_local_across_mcp_and_qa(self) -> None:
        markers = ("SYNTHETIC_PINNED_VERSION_71", "SYNTHETIC_CLIPPING_FIELD_83", "SYNTHETIC_PUBLIC_HEADER_94")
        historical, clipping, public_header = markers
        document = Path(self.tmp.name) / "photometry.md"
        historical_quote = "Photon metrology historical observation " + historical
        document.write_text(historical_quote + "\n", encoding="utf-8")
        old = import_local_file(
            self.vault, document, kind="paper", title="Photon metrology history",
            source_id="photometry", original_url="https://example.org/old", public_safe=True,
        )
        private_topic = "photon-history-canary"
        snapshot = prepare_ingest(self.vault, private_topic, ["photometry"], title="Photon metrology history")
        candidate, summary = self._write_candidate(
            "history", title="Photon metrology history", quote_source_id="photometry", quote=historical_quote,
        )
        proposal = seal_proposal(self.vault, snapshot["run_id"], candidate, summary)
        publish_proposal(self.vault, proposal["proposal_id"], 1, proposal["seal_sha256"])
        document.write_text(
            f"---\nlocal_annotations: {public_header}\n---\nPhoton metrology public follow-up.\n",
            encoding="utf-8",
        )
        current = import_local_file(
            self.vault, document, kind="paper", title="Photon metrology follow-up",
            source_id="photometry", original_url="https://example.org/new", public_safe=True,
        )
        old_metadata = (self.root / old["evidence_path"]).with_name("metadata.json")
        fields = json.loads(old_metadata.read_text(encoding="utf-8"))
        atomic_write_json(old_metadata, {**fields, "privacy_scope": "local_only"})
        self.assertEqual(effective_source_privacy_by_id(self.vault, "photometry"), "public")
        self.assertEqual(effective_source_privacy_by_id(self.vault, "photometry", version=old["version"]), "local_only")

        clip_dir = self.root / "notes" / "clippings"
        clip_dir.mkdir(parents=True)
        (clip_dir / f"{clipping}.md").write_text(
            f"---\nsource_notes: {clipping}\n---\nPhoton metrology clipped details.\n", encoding="utf-8",
        )
        clipped = scan_clippings(self.vault)["imported"][0]
        mcp = KnowledgeWikiMcpServer(default_vault=self.root, profile="full")

        def call(name: str, **arguments):
            response = mcp.handle_message({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            return json.loads(response["result"]["content"][0]["text"]), json.dumps(response)

        for name, arguments in (
            ("wiki_sources", {}),
            ("wiki_topics", {}),
            ("wiki_search", {"query": "Photon metrology"}),
            ("wiki_status", {}),
            ("wiki_show", {"topic": private_topic}),
            ("wiki_read_evidence", {"source_id": "photometry", "version": old["version"]}),
            ("wiki_read_evidence", {"source_id": clipped["source_id"], "version": clipped["version"]}),
            ("wiki_read_evidence", {"source_id": "photometry", "version": current["version"]}),
        ):
            with self.subTest(tool=name, arguments=arguments):
                payload, wire = call(name, **arguments)
                for marker in (*markers, private_topic, clipped["source_id"], str(self.root)):
                    self.assertNotIn(marker, wire)
                if name == "wiki_sources":
                    sources = payload["data"]["sources"]
                    self.assertEqual([item["source_id"] for item in sources], ["photometry"])
                    self.assertEqual([item["version"] for item in sources[0]["versions"]], [current["version"]])
                    self.assertEqual(sources[0]["canonical_url"], "https://example.org/new")
                if name == "wiki_read_evidence" and arguments["version"] == current["version"]:
                    self.assertIn("Photon metrology public follow-up.", payload["data"]["content"])
                    self.assertIn("2: [redacted]", payload["data"]["numbered_content"])
                elif name in {"wiki_read_evidence", "wiki_show"}:
                    self.assertEqual(payload["error_code"], ErrorCode.PRIVACY_BLOCKED)

        runs_before = set(self.vault.runs_dir.iterdir())
        for arguments in (
            {"topic": private_topic, "dream": True},
            {"topic": "private-clip-draft", "title": "Clip draft", "sources": [clipped["source_id"]]},
        ):
            payload, wire = call("wiki_prepare", **arguments)
            self.assertEqual(payload["error_code"], ErrorCode.PRIVACY_BLOCKED)
            self.assertNotIn(private_topic, wire)
            self.assertNotIn(clipped["source_id"], wire)
        self.assertEqual(set(self.vault.runs_dir.iterdir()), runs_before)
        payload, _ = call("wiki_prepare", topic="new-public-draft", title="Public draft", sources=["photometry"])
        self.assertEqual(payload["data"]["privacy_scope"], "public")

        title = f"Observatory metadata referral [[wiki/{private_topic}]]"
        linked = prepare_ingest(self.vault, "observatory-referral", ["photometry"], title=title)
        linked_md, linked_summary = self._write_candidate(
            "frontmatter-link", title=title, quote_source_id="photometry", quote="Photon metrology public follow-up.",
        )
        sealed = seal_proposal(self.vault, linked["run_id"], linked_md, linked_summary)
        publish_proposal(self.vault, sealed["proposal_id"], 1, sealed["seal_sha256"])
        _, public_topics = call("wiki_topics")
        self.assertNotIn(private_topic, public_topics)
        self.assertNotIn("observatory-referral", public_topics)
        remote = ModelClient("https://model.example.invalid/v1", "fake")
        with patch.object(remote, "_post_chat") as wire, self.assertRaises(WikiError) as blocked:
            run_grounded_qa(self.vault, "Observatory metadata referral", include_sources=False, backend="api", client=remote)
        self.assertEqual(blocked.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
        wire.assert_not_called()

        config = read_vault_config(self.vault)
        config["privacy"] = {"mcp_expose_local_only": True}
        save_vault_config(self.vault, config)
        self.assertIn(historical, call("wiki_read_evidence", source_id="photometry", version=old["version"])[1])
        self.assertIn(clipping, call("wiki_read_evidence", source_id=clipped["source_id"])[1])
        payload, _ = call("wiki_prepare", topic=private_topic, dream=True)
        self.assertEqual(payload["data"]["privacy_scope"], "local_only")


        remote = ModelClient("https://model.example.invalid/v1", "fake")
        question = "Photon metrology"
        with patch.object(remote, "_post_chat") as wire, self.assertRaises(WikiError) as blocked:
            run_grounded_qa(self.vault, question, backend="api", client=remote)
        self.assertEqual(blocked.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
        wire.assert_not_called()

        loopback = ModelClient("http://127.0.0.1:8001/v1", "fake")
        with patch.object(loopback, "_post_chat", return_value={
            "choices": [{"message": {"content": '{"answer_markdown": "Verified locally.", "citations": []}'}}],
        }) as wire:
            result = run_grounded_qa(self.vault, question, client=loopback)
        self.assertEqual(result["privacy_scope"], "local_only")
        wire.assert_called_once()
        payload = json.dumps(wire.call_args.args[0])
        self.assertIn(historical, payload)
        self.assertIn("Photon metrology clipped details.", payload)
        self.assertNotIn(public_header, payload)

    def test_imported_evidence_headers_stay_local_with_exact_wire_line_numbers(self) -> None:
        marker = "SYNTHETIC_INDENTED_AND_WRAPPED_HEADER_18"
        quote = "The radio telescope recorded a public spectral observation."
        evidence = (
            f"   ---\noperator: {marker}\n---\n{quote}\n",
            f"\ufeff---\nimported_from: original.md\n---\n\n# Telescope\n\n\ufeff---\noperator: {marker}\n---\n{quote}\n",
        )
        mcp = KnowledgeWikiMcpServer(default_vault=self.root, profile="reader")
        for idx, text in enumerate(evidence):
            with self.subTest(import_shape=idx):
                sid = f"telescope-{idx}"
                source_path = Path(self.tmp.name) / f"{sid}.md"
                source_path.write_text(text, encoding="utf-8")
                source = import_local_file(
                    self.vault, source_path, kind="paper", title="Telescope", source_id=sid, public_safe=True,
                )
                lines = (self.root / source["evidence_path"]).read_text(encoding="utf-8").splitlines()
                physical_line = lines.index(quote) + 1
                payload = mcp.call_tool("wiki_read_evidence", {"source_id": sid})
                payload_text = payload["content"][0]["text"]
                self.assertNotIn(marker, payload_text)
                self.assertIn(f"{physical_line}: {quote}", json.loads(payload_text)["data"]["numbered_content"])

                candidate, summary = self._write_candidate("scope", title="Telescope", quote_source_id=sid, quote=quote)
                model = ModelClient("https://model.example.invalid/v1", "fake")
                response = {
                    "candidate_markdown": candidate.read_text(encoding="utf-8"),
                    "summary_markdown": summary.read_text(encoding="utf-8"),
                }
                with patch.object(model, "_post_chat", return_value={
                    "choices": [{"message": {"content": json.dumps(response)}}],
                }) as wire:
                    run_topic_synthesis(self.vault, sid, [sid], title="Telescope", client=model, auto_publish=False)
                wire.assert_called_once()
                sent = json.dumps(wire.call_args.args[0])
                self.assertNotIn(marker, sent)
                self.assertIn(f"L{physical_line}: {quote}", sent)

    def test_private_focus_keeps_derived_proposal_private_and_requires_promotion_for_existing_topic(self) -> None:
        marker = "SYNTHETIC_PRIVATE_FOCUS_96"
        quote = "Public input for a privacy-sensitive focus."
        document = Path(self.tmp.name) / "focus.md"
        document.write_text(quote + "\n", encoding="utf-8")
        import_local_file(self.vault, document, kind="paper", source_id="focus", public_safe=True)
        initial = prepare_ingest(self.vault, "public-focus", ["focus"], title="Public focus")
        candidate, summary = self._write_candidate("focus", title="Public focus", quote_source_id="focus", quote=quote)
        proposal = seal_proposal(self.vault, initial["run_id"], candidate, summary)
        publish_proposal(self.vault, proposal["proposal_id"], 1, proposal["seal_sha256"])
        before = self.vault.git_head()
        model = ModelClient("http://127.0.0.1:8001/v1", "fake")
        with patch.object(model, "_post_chat") as wire, self.assertRaises(WikiError) as blocked:
            run_topic_synthesis(
                self.vault, "public-focus", ["focus"], title="Public focus", focus=marker,
                client=model, auto_publish=True,
            )
        self.assertEqual(blocked.exception.repair_hints["reason"], "local_only_in_public_topic")
        self.assertEqual(self.vault.git_head(), before)
        wire.assert_not_called()

        draft, _ = self._write_candidate("private-focus", title=marker, quote_source_id="focus", quote=quote)
        response = {"candidate_markdown": draft.read_text(encoding="utf-8"), "summary_markdown": marker}
        with patch.object(model, "_post_chat", return_value={
            "choices": [{"message": {"content": json.dumps(response)}}],
        }) as wire:
            receipt = run_topic_synthesis(
                self.vault, "private-focus", ["focus"], title="Private focus", focus=marker,
                client=model, auto_publish=False,
            )
        wire.assert_called_once()
        self.assertIn(marker, json.dumps(wire.call_args.args[0]))
        stored = self.root / receipt["review_md_path"]
        self.assertIn("privacy_scope: local_only", stored.with_name("candidate.md").read_text(encoding="utf-8"))
        mcp = KnowledgeWikiMcpServer(default_vault=self.root, profile="full")
        for name, args in (("wiki_proposals", {}), ("wiki_review", {"proposal_id": receipt["proposal_id"]})):
            payload = mcp.call_tool(name, args)
            self.assertNotIn(marker, json.dumps(payload))
            self.assertNotIn(receipt["proposal_id"], json.dumps(payload))

    def test_cli_flags_and_subprocess_roundtrip(self) -> None:
        parser = build_parser()
        self.assertTrue(parser.parse_args(["capture", "https://example.com", "--local-only"]).local_only)
        self.assertTrue(parser.parse_args(["import", "x.pdf", "--kind", "paper", "--local-only"]).local_only)
        self.assertTrue(parser.parse_args(["prepare", "topic", "--source", "s", "--promote-topic-local-only"]).promote_topic_local_only)

        doc = Path(self.tmp.name) / "cli-doc.md"
        doc.write_text("CLI imported private document line.\n", encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-m", "knowledge_wiki", "--vault", str(self.root), "import", str(doc), "--kind", "article", "--source-id", "cli-priv", "--url", "https://example.org/x", "--local-only"],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)["data"]
        self.assertEqual(data["privacy_scope"], "local_only")

    def test_auto_digest_uses_effective_privacy_for_historical_version(self) -> None:
        note = Path(self.tmp.name) / "versioned.md"
        note.write_text("Version one public evidence.\n", encoding="utf-8")
        v1 = import_local_file(self.vault, note, kind="article", source_id="versioned", public_safe=True)["version"]
        note.write_text("Version two confidential evidence.\n", encoding="utf-8")
        import_local_file(self.vault, note, kind="article", source_id="versioned", local_only=True)
        with self.assertRaises(WikiError) as caught:
            run_auto_digest(self.vault, "versioned", version=v1, backend="codex")
        self.assertEqual(caught.exception.error_code, ErrorCode.PRIVACY_BLOCKED)

    def test_mcp_proposal_privacy_endpoints(self) -> None:
        quote_public = "Public proposal evidence is suitable for sharing."
        quote_private = "SensitiveSecret proposal evidence must stay private."
        for sid, quote, local in (("proposal-public", quote_public, False), ("proposal-private", quote_private, True)):
            source = Path(self.tmp.name) / f"{sid}.md"
            source.write_text(quote + "\n", encoding="utf-8")
            import_local_file(self.vault, source, kind="paper", source_id=sid, public_safe=not local, local_only=local)
        proposals = []
        for topic, sid, quote, title, local in (
            ("proposal-open", "proposal-public", quote_public, "Open proposal", False),
            ("proposal-secret", "proposal-private", quote_private, "SensitiveSecret title", True),
        ):
            snapshot = prepare_ingest(self.vault, topic, [sid], title=title)
            candidate, summary = self._write_candidate(topic, title=title, quote_source_id=sid, quote=quote, privacy_scope="local_only" if local else None)
            summary.write_text("SensitiveSecret summary" if local else "Public summary", encoding="utf-8")
            proposals.append(seal_proposal(self.vault, snapshot["run_id"], candidate, summary))
        mcp = KnowledgeWikiMcpServer(default_vault=self.root, profile="full")

        def call(name: str, args: dict | None = None) -> tuple[bool, dict]:
            result = mcp.call_tool(name, args or {})
            return result["isError"], json.loads(result["content"][0]["text"])

        err, listing = call("wiki_proposals")
        self.assertFalse(err)
        data = listing["data"]
        self.assertEqual((data["count"], data["redacted_local_only_count"]), (1, 1))
        serialized = json.dumps(data)
        self.assertNotIn("SensitiveSecret", serialized)
        err, blocked = call("wiki_review", {"proposal_id": proposals[1]["proposal_id"]})
        self.assertTrue(err)
        self.assertEqual(blocked["error_code"], ErrorCode.PRIVACY_BLOCKED)
        err, _ = call("wiki_review", {"proposal_id": proposals[0]["proposal_id"]})
        self.assertFalse(err)
        err, status = call("wiki_status")
        self.assertFalse(err)
        self.assertEqual(status["data"]["pending_proposals_count"], 1)
        self.assertEqual(status["data"]["redacted_local_only_proposals_count"], 1)

        cfg = read_vault_config(self.vault)
        cfg["privacy"] = {"vault_local_only": True}
        save_vault_config(self.vault, cfg)
        _, listing = call("wiki_proposals")
        self.assertEqual(listing["data"]["count"], 0)
        self.assertEqual(listing["data"]["redacted_local_only_count"], 2)
        err, _ = call("wiki_review", {"proposal_id": proposals[0]["proposal_id"]})
        self.assertTrue(err)

        cfg["privacy"] = {"vault_local_only": False, "mcp_expose_local_only": True}
        save_vault_config(self.vault, cfg)
        _, listing = call("wiki_proposals")
        self.assertEqual(listing["data"]["count"], 2)
        err, review = call("wiki_review", {"proposal_id": proposals[1]["proposal_id"]})
        self.assertFalse(err)
        self.assertEqual(review["data"]["proposal_id"], proposals[1]["proposal_id"])

    def test_dream_fingerprint_includes_privacy_promotion(self) -> None:
        quote = "Published evidence for privacy promotion fingerprinting."
        source = Path(self.tmp.name) / "dream-public.md"
        source.write_text(quote + "\n", encoding="utf-8")
        import_local_file(self.vault, source, kind="paper", source_id="dream-public", public_safe=True)
        snapshot = prepare_ingest(self.vault, "dream-promotion", ["dream-public"], title="Dream Promotion")
        candidate, summary = self._write_candidate("dream-published", title="Dream Promotion", quote_source_id="dream-public", quote=quote)
        proposal = seal_proposal(self.vault, snapshot["run_id"], candidate, summary)
        publish_proposal(self.vault, proposal["proposal_id"], 1, proposal["seal_sha256"])

        public = prepare_dream(self.vault, "dream-promotion")
        promoted = prepare_dream(self.vault, "dream-promotion", promote_topic_local_only=True)
        self.assertFalse(promoted["reused"])
        self.assertEqual(promoted["privacy_scope"], "local_only")
        self.assertTrue(promoted["promoted_to_local_only"])
        self.assertNotEqual(public["dream_fingerprint"], promoted["dream_fingerprint"])
        promoted_again = prepare_dream(self.vault, "dream-promotion", promote_topic_local_only=True)
        self.assertTrue(promoted_again["reused"])
        self.assertEqual(promoted_again["privacy_scope"], "local_only")
        self.assertTrue(promoted_again["promoted_to_local_only"])


if __name__ == "__main__":
    unittest.main()
