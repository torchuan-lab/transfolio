"""Offline acceptance tests for the llm-wiki v3 workflow."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_m2_evidence import PAPER_QUOTE, WikiFixture

from knowledge_wiki.capture import import_local_file
from knowledge_wiki.cli import main
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.evidence import parse_frontmatter, verify_candidate_markdown
from knowledge_wiki.mcp_server import KnowledgeWikiMcpServer
from knowledge_wiki.model_client import ModelClient
from knowledge_wiki.publish import index_budget_exceeded, rebuild_index_md
from knowledge_wiki.query import search_wiki
from knowledge_wiki.runtime import run_grounded_qa
from knowledge_wiki.transactions import commit_publication
from knowledge_wiki.vault import (
    atomic_write_json,
    read_vault_config,
    run_git,
    save_vault_config,
)

ROOT = Path(__file__).resolve().parents[1]
TOPIC = "quantization"
GUIDANCE = "Management expects Q3 revenue of $32.5 billion, plus or minus 2%."
ACTUAL = "Q3 revenue was $35.1 billion; GAAP diluted EPS was $0.78."


class LlmWikiSpecEval(WikiFixture):
    def cli(self, *args, error=None):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            exit_code = main(["--vault", str(self.root), *map(str, args)])
        response = json.loads(stdout.getvalue())
        self.assertEqual((exit_code, response["ok"]), (2, False) if error else (0, True), response)
        self.assertEqual(response["contract_version"], "1.0")
        if error:
            self.assertEqual(response["error_code"], error)
            return response
        return response["data"]

    def mcp(self, profile, name, **arguments):
        server = KnowledgeWikiMcpServer(default_vault=self.root, profile=profile)
        payload = server.call_tool(name, arguments)
        return json.loads(payload["content"][0]["text"])

    def prepare_run(self, topic=TOPIC, *, sources=None, dream=False):
        sources = [self.paper, self.transcript] if sources is None else sources
        args = ["prepare", topic]
        args.extend(["--dream"] if dream else ["--title", topic])
        for source in sources:
            args.extend(["--source", source["source_id"]])
        return self.cli(*args)

    def drafts(self, run, markdown):
        run_dir = self.vault.runs_dir / run["run_id"]
        draft, summary = run_dir / "candidate.md", run_dir / "summary.md"
        draft.write_text(markdown, encoding="utf-8")
        summary.write_text("Review the evidence and its conditions.\n", encoding="utf-8")
        return draft, summary

    def seal(self, run, markdown, **kwargs):
        draft, summary = self.drafts(run, markdown)
        return self.cli("seal", run["run_id"], draft, "--summary", summary, **kwargs)

    def publish(self, proposal, **kwargs):
        return self.cli("publish", proposal["proposal_id"], "--revision", proposal["revision"],
                        "--seal", proposal["seal_sha256"], **kwargs)

    def publish_topic(self, topic=TOPIC, markdown=None):
        if markdown is None:
            markdown = self.candidate()
        return self.publish(self.seal(self.prepare_run(topic), markdown))

    def snapshot(self):
        files = {
            path.relative_to(self.root): path.read_bytes()
            for path in self.root.rglob("*")
            if path.is_file() and ".git" not in path.relative_to(self.root).parts
        }
        return self.vault.git_head(), files

    def commit_fixture(self, paths):
        run_git(self.root, ["add", "--", *paths])
        run_git(self.root, ["commit", "-m", "Plant acceptance fixtures", "--", *paths])

    def assert_publication_commit(self, topic, parent, receipt):
        parent_oid = run_git(self.root, ["rev-parse", "HEAD^"]).stdout.strip()
        self.assertEqual(parent_oid, parent)
        self.assertEqual(self.vault.git_head(), receipt["published_commit"])
        changed = run_git(self.root, ["diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"]).stdout
        self.assertEqual(set(changed.splitlines()), {
            f"wiki/{topic}.md", f".knowledge-wiki/topics/{topic}.json", "wiki/_index.md", "wiki/_log.md",
        })

    def test_01_spaceless_mixed_and_cross_sentence_search(self):
        self.publish_topic(markdown=self.candidate("端侧推理采用低比特。显存约束另行测量 [S1]。\n\n"
                                                  "CUDA 内核在固定批次下比较吞吐 [S2]。"))
        self.publish_topic("other", self.candidate("端侧设备汇总 [S1] [S2]。").replace("量化技术", "端侧设备"))
        before = self.snapshot()
        for query in ("端侧推理显存约束", "端侧CUDA显存", "吞吐 ＣＵＤＡ", "显", "显端测", "端侧推理", "quantization"):
            with self.subTest(query=query):
                hits = self.cli("search", query, "--limit", 1)["hits"]
                self.assertEqual([hit["topic_id"] for hit in hits], [TOPIC])
                self.assertTrue(hits[0]["matches"])
                self.assertEqual(hits[0]["evidence_paths"], [self.paper["evidence_path"], self.transcript["evidence_path"]])
        for query, limit in (("  ", 1), ("CUDA", 0), ("端侧", True)):
            self.check_error(ErrorCode.INVALID_INPUT, search_wiki, self.vault, query, limit=limit)
        self.assertEqual(self.snapshot(), before)

    def test_02_both_link_styles_check_scope_and_existence(self):
        self.publish_topic("other")
        source = self.paper["evidence_path"]
        bound = self.prepare_run()["sources"]

        def verify(claims):
            return verify_candidate_markdown(self.vault, TOPIC, self.candidate(claims), bound)

        authorized = (
            f"[Paper](../{source}) [[{source.removesuffix('.md')}|Paper]] "
            "[Published topic](./other.md#notes) [[wiki/other|Published topic]] [[other]] "
            "[This topic](./quantization.md) [[wiki/quantization]] "
            "[External reference](https://example.org/paper) [In-page anchor](#notes) [[#notes]] [S1]\n\n"
            f'[Paper][bound-source] [Split link](\n./other.md "Published topic"\n)\n\n[bound-source]: <../{source}>'
        )
        examples = '\n\n`[[wiki/inline-example]]` <!-- [[wiki/comment-example]] -->\n\n```md\n[[wiki/fenced-example]]\n```'
        self.assertEqual([item["citation_id"] for item in verify(authorized + examples)], ["S1", "S2"])
        unauthorized = self.import_source("outside.md", "Evidence outside this snapshot.", "article", "outside")
        for link in (
            "[Missing](./absent.md)", "[Draft](../reviews/secret/candidate.md)",
            f"[Outside the snapshot](../{unauthorized['evidence_path']})",
            f"[[{unauthorized['evidence_path']}|Outside the snapshot]]",
            "[Traversal](../../other.md)", "[Traversal](%2e%2e/%2e%2e/other.md)",
            "[Absolute](/wiki/other.md)", "[File](file:///wiki/other.md)", "[Malformed](http://[bad)",
            "[Missing evidence](../sources/missing/v1/evidence.md)",
            "[[wiki/absent]]", "[split](\n./absent.md\n)", "[forged-source]: ../reviews/secret.md",
        ):
            with self.subTest(link=link):
                failure = self.check_error(ErrorCode.BROKEN_LINK, verify, f"{link}\n\n[S1]")
                self.assertEqual(failure.repair_hints["broken_links"], [link])

    def test_03_okf_defaults_metadata_and_trust_tiers(self):
        legacy, _ = parse_frontmatter(self.candidate())
        self.assertEqual((legacy["type"], legacy["status"], legacy["description"]),
                         ("synthesis", "active", legacy["summary"]))
        header = (
            'type: concept\ndescription: "Testable definition"\nstatus: active\n'
            'stale_after: "2000-02-29"\ntimestamp: "1999-12-31T12:45:00Z"\n'
        )
        markdown = self.candidate().replace("---\n", "---\n" + header, 1)
        metadata, _ = parse_frontmatter(markdown)
        self.assertEqual({key: metadata[key] for key in ("type", "description", "status", "stale_after", "timestamp")}, {
            "type": "concept", "description": "Testable definition", "status": "active",
            "stale_after": "2000-02-29", "timestamp": "1999-12-31T12:45:00Z",
        })
        for extra in ("type: unknown", "status: invalid", "stale_after: 2000-2-29",
                      "stale_after: 2025-02-29", "stale_after: 20251204"):
            with self.subTest(extra=extra):
                self.check_error(ErrorCode.INVALID_INPUT, parse_frontmatter, self.candidate().replace("---\n", f"---\n{extra}\n", 1))

        self.publish_topic("stale-concept", markdown)
        self.publish_topic(markdown=self.candidate().replace("---\n", "---\nstale_after: 9999-12-31\n", 1))
        self.publish_topic("review-status", self.candidate().replace("---\n", "---\nstatus: needs_review\n", 1))
        before = self.snapshot()
        topics = {row["topic_id"]: row for row in self.cli("topics")["topics"]}
        for topic, state in {
            "stale-concept": (True, "stale-needs-review"),
            "review-status": (False, "stale-needs-review"),
            TOPIC: (False, "verified-published"),
        }.items():
            self.assertEqual((topics[topic]["is_stale"], topics[topic]["trust_tier"]), state)
            shown = self.cli("show", topic)
            self.assertEqual((shown["is_stale"], shown["trust_tier"]), state)
            hits = self.cli("search", topic, "--limit", 1)["hits"]
            self.assertEqual([hit["topic_id"] for hit in hits], [topic])
            self.assertEqual((hits[0]["is_stale"], hits[0]["trust_tier"]), state)
        self.assertEqual(self.snapshot(), before)

    def test_03_trust_warns_when_published_binding_is_unavailable_or_drifts(self):
        self.publish_topic()
        path = self.root / self.paper["evidence_path"]
        saved = path.read_bytes()
        path.unlink()
        before = self.snapshot()
        shown = self.cli("show", TOPIC)
        self.assertEqual(shown["trust_tier"], "stale-needs-review")
        self.assertFalse(shown["is_stale"])
        self.assertEqual(self.snapshot(), before)

        path.write_bytes(saved)
        self.assertEqual(self.cli("show", TOPIC)["trust_tier"], "verified-published")
        path.write_bytes(saved + b"\nContent no longer matches the sealed hash.")
        self.assertEqual(self.cli("show", TOPIC)["trust_tier"], "stale-needs-review")
        path.write_bytes(saved)

        self.import_source("revised.md", "Additional context.\n" + PAPER_QUOTE, "paper", self.paper["source_id"])
        before = self.snapshot()
        self.assertEqual(self.cli("topics")["topics"][0]["trust_tier"], "stale-needs-review")
        self.assertEqual(self.cli("search", TOPIC)["hits"][0]["trust_tier"], "stale-needs-review")
        self.assertEqual(self.snapshot(), before)

    def test_04_groups_by_type_and_renders_configured_link_style(self):
        self.publish_topic("synthesis")
        self.publish_topic("entity", self.candidate().replace("title: \"量化技术\"", "type: entity\ntitle: Company Inc"))
        index = self.vault.wiki_dir / "_index.md"
        default = index.read_text(encoding="utf-8")
        self.assertIn("[Company Inc](./entity.md)", default)
        self.assertIn("[量化技术](./synthesis.md)", default)
        self.assertRegex(default, r"(?im)^## .*entity")
        self.assertRegex(default, r"(?im)^## .*synthesis")

        config_path = self.vault.config_path
        config = json.loads(config_path.read_bytes())
        atomic_write_json(config_path, {**config, "link_style": "obsidian_wikilink"})
        self.publish_topic("concept", self.candidate().replace("---\n", "---\ntype: concept\n", 1))
        obsidian = index.read_text(encoding="utf-8")
        self.assertIn("[[wiki/entity|Company Inc]]", obsidian)
        self.assertIn("[[wiki/concept|量化技术]]", obsidian)
        self.assertEqual(rebuild_index_md(self.vault), obsidian)
        for bad_config in ({**config, "link_style": "unknown"}, ["invalid"]):
            atomic_write_json(config_path, bad_config)
            self.assertIn("[Company Inc](./entity.md)", rebuild_index_md(self.vault))
        config_path.write_text("{", encoding="utf-8")
        self.assertIn("[Company Inc](./entity.md)", rebuild_index_md(self.vault))

    def test_04_index_line_and_byte_budgets_do_not_drop_entries(self):
        wiki = self.vault.wiki_dir
        # The contract uses decimal KB. Exact-limit indices stay within budget.
        self.assertFalse(index_budget_exceeded({"lines": 200, "bytes": 25_000}))
        self.assertTrue(index_budget_exceeded({"lines": 200, "bytes": 25_001}))
        self.assertTrue(index_budget_exceeded({"lines": 201, "bytes": 25_000}))
        paths = []
        for number in range(52):
            name = f"wiki/topic-{number:03d}.md"
            self.write(name, self.candidate().replace("量化技术", f"Short topic {number}"))
            paths.append(name)
        self.commit_fixture(paths)
        result = self.publish_topic()
        self.assertTrue(result["index_budget_exceeded"])
        index = wiki / "_index.md"
        data = index.read_text(encoding="utf-8")
        self.assertGreater(len(data.splitlines()), 200)
        self.assertLess(len(data.encode("utf-8")), 25_000)
        self.assertIn("[Short topic 51](./topic-051.md)", data)
        self.assertEqual(len(self.cli("topics")["topics"]), 53)

        for name in paths:
            (self.root / name).unlink()
        self.commit_fixture(paths)
        long_summary = "研究" * 4500
        wide_candidate = self.candidate().replace("两份来源的测试条件", long_summary)
        result = self.publish_topic("byte-budget", wide_candidate)
        self.assertTrue(result["index_budget_exceeded"])
        data = index.read_text(encoding="utf-8")
        self.assertLess(len(data.splitlines()), 200)
        self.assertGreater(len(data.encode("utf-8")), 25_000)
        self.assertIn(long_summary, data)

    def test_05_publish_and_revert_append_log_in_one_commit_each(self):
        parent = self.vault.git_head()
        first = self.publish_topic()
        self.assert_publication_commit(TOPIC, parent, first)
        log = self.vault.wiki_dir / "_log.md"
        original = log.read_bytes()
        self.assertRegex(original.decode("utf-8"), r"(?m)^## \[\d{4}-\d{2}-\d{2}\] publish \| quantization \(r1\)$")
        self.assertEqual(self.publish(first)["published_commit"], first["published_commit"])
        self.assertEqual(log.read_bytes(), original)

        proposal = self.cli("revert", first["published_commit"])
        self.assertEqual(log.read_bytes(), original)
        self.assertEqual(proposal["review_card"]["revert_action"], "delete_page")
        reverted = self.publish(proposal)
        self.assert_publication_commit(TOPIC, first["published_commit"], reverted)
        updated = log.read_bytes()
        self.assertTrue(updated.startswith(original))
        self.assertRegex(updated[len(original):].decode("utf-8"), r"(?m)^## \[\d{4}-\d{2}-\d{2}\] revert \| quantization \(r1\)$")
        self.assertFalse((self.vault.wiki_dir / f"{TOPIC}.md").exists())
        self.assertEqual(self.cli("topics")["topics"], [])

    def test_06_lint_detects_all_six_categories_without_writes(self):
        self.publish_topic()
        page_path = f"wiki/{TOPIC}.md"
        orphan_path = "wiki/orphan.md"
        linked_path = "wiki/linked.md"
        reciprocal_path = "wiki/reciprocal.md"
        draft = self.candidate("昨天发布。报告提到上周和 last week。\n\n"
                               "```md\n[Example](../reviews/placeholder.md)\n```\n"
                               "[Linked](./linked.md) [[wiki/missing]] [S1]。\n\n" + "Measurement. " * 500)
        draft = draft.replace("---\n", "---\nstale_after: 2000-01-01\n", 1)
        self.write(page_path, draft)
        self.write(orphan_path, self.candidate("Independent topic [S1]."))
        self.write(linked_path, self.candidate("[Reciprocal](./reciprocal.md) [S1]."))
        self.write(reciprocal_path, self.candidate("[[wiki/linked]] [S1]."))
        index = self.vault.wiki_dir / "_index.md"
        index.write_text(index.read_text(encoding="utf-8") + "\n" * 210, encoding="utf-8")
        self.commit_fixture([page_path, orphan_path, linked_path, reciprocal_path, "wiki/_index.md"])

        # This uncommitted edit and this pending draft cannot produce lint diagnostics.
        self.seal(self.prepare_run("pending-only"), self.candidate("未批准的草稿昨天写成。"))
        self.write(linked_path, self.candidate("[Draft](../reviews/unwritten.md) [S1]."))
        before = self.snapshot()
        cli_report = self.cli("lint")
        self.assertEqual(cli_report["topic_count"], 4)
        self.assertEqual(cli_report["git_head"], before[0])
        self.assertEqual(cli_report["diagnostic_count"], len(cli_report["diagnostics"]))
        diagnostics = cli_report["diagnostics"]
        for diagnostic in diagnostics:
            self.assertTrue(diagnostic["message"])
            self.assertTrue(diagnostic["repair_hints"])
            self.assertNotIn("pending-only", json.dumps(diagnostic))
            self.assertNotIn("unwritten", json.dumps(diagnostic))
        self.assertEqual({item["code"] for item in diagnostics}, {
            "ORPHAN_PAGE", "BROKEN_LINK", "MISSING_BACKLINK", "PAGE_BLOAT", "STALE_PAGE",
            "RELATIVE_DATE", "INDEX_BUDGET_EXCEEDED",
        })
        self.assertIn(orphan_path, {item["path"] for item in diagnostics if item["code"] == "ORPHAN_PAGE"})
        for code in ("BROKEN_LINK", "PAGE_BLOAT", "STALE_PAGE", "RELATIVE_DATE"):
            self.assertIn(page_path, {item["path"] for item in diagnostics if item["code"] == code})
        broken = [item for item in diagnostics if item["code"] == "BROKEN_LINK"]
        line = next(number for number, text in enumerate(draft.splitlines(), 1) if "[[wiki/missing]]" in text)
        self.assertEqual([(item["link"], item["line"]) for item in broken], [("[[wiki/missing]]", line)])
        # The hand-written pages have no relation but quote the same local evidence.
        for profile in ("reader", "full"):
            report = self.mcp(profile, "wiki_lint")["data"]
            self.assertEqual(report["git_head"], before[0])
            self.assertEqual(report["topic_count"], 0)
            self.assertEqual(report["diagnostic_count"], 0)
            self.assertEqual(report["diagnostics"], [])
            self.assertNotIn(self.paper["source_id"], json.dumps(report))
            self.assertNotIn(self.transcript["source_id"], json.dumps(report))
            self.assertNotIn(PAPER_QUOTE, json.dumps(report))
        self.assertEqual(self.snapshot(), before)

        config = read_vault_config(self.vault)
        config["privacy"] = {**config.get("privacy", {}), "mcp_expose_local_only": True}
        save_vault_config(self.vault, config)
        trusted_before = self.snapshot()
        for profile in ("reader", "full"):
            self.assertEqual(self.mcp(profile, "wiki_lint")["data"], cli_report)
        bridge = self.mcp("bridge", "wiki_lint")
        self.assertFalse(bridge["ok"])
        self.assertEqual(bridge["repair_hints"]["cli_alternative"], "folio lint")
        self.assertEqual(self.snapshot(), trusted_before)

    def test_06_lint_includes_unindexed_public_pages_and_preserves_public_index_diagnostics(self):
        markdown = "---\ntitle: Public document\nsummary: Public measurements.\ntags: [public]\n---\n\n"
        self.write("wiki/visible.md", markdown + "Measured today.\n")
        source_text = "Public measurements from the observatory."
        source = import_local_file(
            self.vault, self.write("public-measurements.md", source_text), kind="article", public_safe=True,
        )
        self.write("wiki/unindexed.md", markdown + "A public [broken link](./missing.md) [S1].\n\n"
                   "## Sources\n"
                   f'- [S1] `{source["source_id"]}` (`{source["version"]}`): "{source_text}"\n')
        index_entry = {"topic_id": "visible", "title": "Public document", "summary": "Public measurements.",
                       "tags": ["public"], "source_count": 0}
        self.write("wiki/_index.md", "# Knowledge Wiki Index\n\n"
                   f"  <!-- knowledge-wiki-topic {json.dumps(index_entry)} -->\n" + "\n" * 210)
        self.commit_fixture(["wiki/visible.md", "wiki/unindexed.md", "wiki/_index.md"])
        self.assertEqual([topic["topic_id"] for topic in self.cli("topics")["topics"]], ["visible"])
        before = self.snapshot()
        report = self.cli("lint")
        self.assertEqual(report["topic_count"], 2)
        self.assertIn(("unindexed", "BROKEN_LINK"), {(item.get("topic_id"), item["code"]) for item in report["diagnostics"]})
        self.assertIn("INDEX_BUDGET_EXCEEDED", {item["code"] for item in report["diagnostics"]})
        for profile in ("reader", "full"):
            self.assertEqual(self.mcp(profile, "wiki_lint")["data"], report)
            self.assertIn(source_text, self.mcp(profile, "wiki_show", topic="unindexed")["data"]["content"])
        self.assertEqual(self.snapshot(), before)

    def test_06_unindexed_pages_with_local_citations_are_local_in_mcp_and_qa(self):
        self.write(
            "wiki/unregistered-detector.md",
            self.candidate("Synthetic microscopy detector studies [S1] [S2]."),
        )
        self.commit_fixture(["wiki/unregistered-detector.md"])
        public = self.write("public-detector.md", "A separate public source about microscopy detector studies.")
        import_local_file(self.vault, public, kind="article", title="Detector studies", public_safe=True)
        before = self.snapshot()
        for profile in ("reader", "full"):
            shown = self.mcp(profile, "wiki_show", topic="unregistered-detector")
            self.assertEqual(shown["error_code"], ErrorCode.PRIVACY_BLOCKED)
            self.assertNotIn(PAPER_QUOTE, json.dumps(shown))

        remote = ModelClient("https://model.example.invalid/v1", "fake")
        with patch.object(remote, "_post_chat") as wire, self.assertRaises(WikiError) as blocked:
            run_grounded_qa(self.vault, "microscopy detector studies", backend="api", client=remote)
        self.assertEqual(blocked.exception.error_code, ErrorCode.PRIVACY_BLOCKED)
        wire.assert_not_called()
        loopback = ModelClient("http://127.0.0.1:8001/v1", "fake")
        with patch.object(loopback, "_post_chat", return_value={
            "choices": [{"message": {"content": '{"answer_markdown": "Reviewed locally.", "citations": []}'}}],
        }) as wire:
            answer = run_grounded_qa(self.vault, "microscopy detector studies", backend="local", client=loopback)
        self.assertEqual(answer["privacy_scope"], "local_only")
        wire.assert_called_once()
        self.assertIn(PAPER_QUOTE, json.dumps(wire.call_args.args[0]))
        self.assertEqual(self.snapshot(), before)

        config = read_vault_config(self.vault)
        config["privacy"] = {**config.get("privacy", {}), "mcp_expose_local_only": True}
        save_vault_config(self.vault, config)
        trusted_before = self.snapshot()
        self.assertIn(PAPER_QUOTE, self.mcp("reader", "wiki_show", topic="unregistered-detector")["data"]["content"])
        self.assertEqual(self.snapshot(), trusted_before)

    def test_06_lint_reports_malformed_page_and_missing_bound_source(self):
        evidence_path = self.paper["evidence_path"]
        self.publish_topic(markdown=self.candidate(f"[Paper](../{evidence_path}) [S1] [S2]"))
        (self.root / evidence_path).unlink()
        self.write("wiki/metadata.md", self.candidate().replace("---\n", "---\ntype: invalid\n", 1))
        self.commit_fixture(["wiki/metadata.md"])
        before = self.snapshot()
        issues = self.cli("lint")["diagnostics"]
        codes = {(issue["topic_id"], issue["code"]) for issue in issues}
        self.assertIn(("metadata", "INVALID_FRONTMATTER"), codes)
        self.assertIn((TOPIC, "SOURCE_DRIFT"), codes)
        self.assertIn((TOPIC, "BROKEN_LINK"), codes)
        self.assertNotIn((TOPIC, "PAGE_BLOAT"), codes)
        self.assertEqual(self.snapshot(), before)

    def test_07_entity_dreaming_closes_guidance_and_keeps_citations(self):
        first_source = self.import_source("q2.md", GUIDANCE, "article", "q2-earnings")
        name = "company"
        base = (
            "---\ntype: entity\ntitle: Measured Systems\nsummary: Quarterly guidance and actuals\n"
            "tags: [earnings]\nstale_after: 2000-11-20\ntimestamp: 2000-08-28\n---\n\n"
            "On 2000-08-28, management guided to Q3 revenue of $32.5 billion ±2% [S1].\n\n"
        )
        citations = f'## Sources\n\n- [S1] `q2-earnings`: "{GUIDANCE}"\n'
        initial = self.publish(self.seal(self.prepare_run(name, sources=[first_source]), base + citations))
        second_source = self.import_source("q3.md", ACTUAL, "article", "q3-earnings")
        dream = self.prepare_run(name, sources=[second_source], dream=True)
        self.assertEqual(dream["base_commit"], initial["published_commit"])
        self.assertEqual(dream["dream_status"], "revision_needed")
        self.assertEqual([item["status"] for item in dream["source_diagnostics"]], ["unchanged", "added"])
        updated = base.replace("stale_after: 2000-11-20", "stale_after: 2001-02-21").replace(
            "timestamp: 2000-08-28", "timestamp: 2000-11-20",
        )
        updated += (
            "superseded 2000-11-20 — the 2000-08-28 forecast remains the prior expectation [S1]. "
            "Actual Q3 revenue was $35.1 billion and GAAP diluted EPS was $0.78 [S2].\n\n"
        )
        updated += citations + f'- [S2] `q3-earnings`: "{ACTUAL}"\n'
        proposal = self.seal(dream, updated)
        self.assertEqual(self.vault.git_head(), initial["published_commit"])
        self.publish(proposal)
        before = self.snapshot()
        shown = self.cli("show", name)
        self.assertEqual(shown["frontmatter"]["type"], "entity")
        self.assertEqual(shown["frontmatter"]["stale_after"], "2001-02-21")
        self.assertIn("superseded 2000-11-20", shown["body"])
        self.assertEqual(shown["trust_tier"], "stale-needs-review")
        for citation, excerpt in zip(shown["verified_citations"], [GUIDANCE, ACTUAL], strict=True):
            evidence = (self.root / citation["evidence_path"]).read_text(encoding="utf-8").splitlines()
            self.assertEqual(citation["excerpt"], excerpt)
            self.assertIn(excerpt, "\n".join(evidence[citation["line_start"] - 1:citation["line_end"]]))
        self.assertIn(
            name, {item["topic_id"] for item in self.cli("lint")["diagnostics"] if item["code"] == "STALE_PAGE"},
        )
        self.assertEqual(self.snapshot(), before)

    def test_08_qa_file_back_is_private_until_reviewed_publication(self):
        self.publish_topic()
        shown = self.cli("show", TOPIC)
        quotes = [row["excerpt"] for row in shown["verified_citations"]]
        self.assertEqual(quotes[0], PAPER_QUOTE)
        run = self.prepare_run("conditions-comparison")
        comparison = self.candidate("orgdocswatermark [S1] [S2]。").replace("---\n", "---\ntype: comparison\n", 1)
        invalid = self.seal(run, comparison.replace(quotes[0], "A fabricated quantitative result."), error="QUOTE_NOT_FOUND")
        self.assertTrue(invalid["repair_hints"]["closest_lines"])
        proposal = self.seal(run, comparison)
        self.assertEqual(proposal["status"], "pending")
        self.assertEqual([item["excerpt"] for item in proposal["verified_citations"]], quotes)
        self.assertEqual({item["key"]: item["action"] for item in proposal["review_card"]["actions"]},
                         {"1": "approve", "2": "amend", "3": "reject"})
        original_page = self.vault.wiki_dir / f"{TOPIC}.md"
        original_page.write_text(self.candidate("orgdocswatermark working edit [S1]。"), encoding="utf-8")
        before = self.snapshot()
        self.assertEqual(self.cli("search", "orgdocswatermark")["hits"], [])
        self.assertEqual([row["topic_id"] for row in self.cli("topics")["topics"]], [TOPIC])
        self.assertNotIn("orgdocswatermark", self.cli("show", TOPIC)["body"])
        self.cli("show", "conditions-comparison", error="SOURCE_NOT_FOUND")
        self.assertEqual(self.mcp("reader", "wiki_search", query="orgdocswatermark")["data"]["hits"], [])
        self.assertEqual(self.snapshot(), before)
        original_page.write_text(shown["content"], encoding="utf-8")

        result = self.publish(proposal)
        self.assert_publication_commit("conditions-comparison", before[0], result)
        self.assertEqual(self.cli("show", "conditions-comparison")["frontmatter"]["type"], "comparison")
        self.assertEqual(self.cli("search", "orgdocswatermark")["hits"][0]["topic_id"], "conditions-comparison")

    def test_09_amend_mismatch_and_stale_baseline_reseal(self):
        run = self.prepare_run()
        original = self.seal(run, self.candidate())
        path, summary = self.drafts(run, self.candidate("Clarify batch conditions [S1] [S2]."))
        amended = self.cli("amend", original["proposal_id"], "--revision", 1, path, "--summary", summary)
        self.assertEqual(amended["revision"], 2)
        self.assertNotEqual(amended["seal_sha256"], original["seal_sha256"])
        invalid = self.cli("publish", amended["proposal_id"], "--revision", 2, "--seal", original["seal_sha256"],
                           error="SEAL_MISMATCH")
        self.assertFalse(invalid["ok"])
        other = self.publish_topic("other")
        self.publish(amended, error="STALE_BASELINE")
        before = self.snapshot()
        review = self.cli("review", amended["proposal_id"], "--revision", 2)
        self.assertTrue(review["stale"])
        self.assertIn("base_commit changed", review["stale_reasons"])
        self.assertEqual(self.snapshot(), before)
        refreshed = self.seal(self.prepare_run(), self.candidate("Clarify batch conditions [S1] [S2]."))
        self.assertEqual(refreshed["base_commit"], other["published_commit"])
        self.assertTrue(refreshed["review_card"]["actions"])
        self.publish(refreshed)

    def interrupt_publish(self, proposal, *, after_commit=False):
        def interrupt(root, args, **kwargs):
            if args[0] == "update-ref":
                if after_commit:
                    run_git(root, args, **kwargs)
                raise KeyboardInterrupt
            return run_git(root, args, **kwargs)

        with patch("knowledge_wiki.publish.run_git", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.publish(proposal)

    def test_09_recovery_rolls_back_log_and_allows_clean_retry(self):
        original = self.publish_topic()
        log = self.vault.wiki_dir / "_log.md"
        baseline = log.read_bytes()
        proposal = self.seal(self.prepare_run(), self.candidate("Reviewed follow-up [S1] [S2]."))
        self.interrupt_publish(proposal)
        self.assertNotEqual(log.read_bytes(), baseline)
        self.assertEqual(self.vault.git_head(), original["published_commit"])
        recovered = self.cli("recover")
        self.assertEqual(len(recovered["rolled_back"]), 1)
        self.assertEqual(log.read_bytes(), baseline)
        self.assertEqual(self.cli("recover")["recovered_count"], 0)
        self.publish(proposal)
        self.assertTrue(log.read_bytes().startswith(baseline))
        self.assertEqual(log.read_text(encoding="utf-8").count("publish | quantization"), 2)

    def test_09_recovers_legacy_three_path_journal(self):
        proposal = self.seal(self.prepare_run(), self.candidate())

        def legacy_commit(vault, proposal_path, revision, artifacts, **kwargs):
            legacy_artifacts = {path: content for path, content in artifacts.items() if path.name != "_log.md"}
            return commit_publication(vault, proposal_path, revision, legacy_artifacts, **kwargs)

        with patch("knowledge_wiki.publish.commit_publication", side_effect=legacy_commit):
            self.interrupt_publish(proposal, after_commit=True)
        log = self.vault.wiki_dir / "_log.md"
        self.assertFalse(log.exists())
        self.assertEqual(len(self.cli("recover")["finalized"]), 1)
        self.assertFalse(log.exists())
        self.assertEqual(self.publish(proposal)["published_commit"], self.vault.git_head())

    def test_10_skill_contract(self):
        skill = (ROOT / "skills/llm-wiki/SKILL.md").read_text(encoding="utf-8")
        self.assertNotRegex(skill, r"(?m)(?:^|`|\$\s*)wiki\s+(?:--vault|topics|search|prepare|show|seal|publish|amend|reject|revert|recover|lint)\b")
        for marker in (
            "v3.0", "MCP_PROFILES", "cli_alternative", ".knowledge-wiki/runs/<run-id>/",
            "synthesis", "concept", "entity", "comparison", "overview", "GAAP", "stale_after", "trust_tier",
            "Close, Don't Delete", "Resolve", "Unslop", "STALE_BASELINE", "folio lint", "folio recover",
            "知乎", "小红书", "朋友圈", "👉 推荐下一步",
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, skill)
        for command in ("seal", "amend", "publish", "reject", "revert"):
            self.assertRegex(skill, rf"\bfolio (?:--vault [^\n]+ )?{command}\b")
