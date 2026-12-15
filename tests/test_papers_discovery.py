"""Offline unit tests for topic paper discovery, quality signals, and Host-Agent triage recording."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from knowledge_wiki.capture import capture_url
from knowledge_wiki.cli import main
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.human_format import render_human_response
from knowledge_wiki.mcp_server import KnowledgeWikiMcpServer
from knowledge_wiki.papers import (
    build_arxiv_title_abstract_query,
    discover_papers,
    extract_paper_quality_signals,
)
from knowledge_wiki.triage import record_triage
from knowledge_wiki.vault import (
    init_vault,
    load_vault,
    read_vault_config,
    save_vault_config,
)

SAMPLE_OPENALEX_JEPA = json.dumps({
    "results": [
        {
            "id": "https://openalex.org/W1",
            "doi": "https://doi.org/10.1109/cvpr52729.2023.01499",
            "ids": {"doi": "https://doi.org/10.1109/cvpr52729.2023.01499"},
            "title": "Self-Supervised Learning from Images with a Joint-Embedding Predictive Architecture",
            "publication_year": 2023,
            "cited_by_count": 2349,
            "primary_location": {
                "source": {"display_name": "IEEE Computer Society Conference on Computer Vision and Pattern Recognition"},
            },
            "locations": [{"landing_page_url": "http://arxiv.org/abs/2301.08243"}],
            "authorships": [
                {"author": {"display_name": "Mahmoud Assran"}, "institutions": [{"display_name": "Meta AI"}]},
                {"author": {"display_name": "Yann LeCun"}, "institutions": [{"display_name": "New York University"}]},
            ],
        },
        {
            "id": "https://openalex.org/W2",
            "doi": "https://doi.org/10.48550/arxiv.2506.09985",
            "ids": {"doi": "https://doi.org/10.48550/arxiv.2506.09985"},
            "title": "V-JEPA 2: Self-Supervised Video Models Enable Understanding, Prediction and Planning",
            "publication_year": 2025,
            "cited_by_count": 1675,
            "primary_location": {"source": {"display_name": "arXiv"}},
            "locations": [{"landing_page_url": "http://arxiv.org/abs/2506.09985"}],
            "authorships": [
                {"author": {"display_name": "Mido Assran"}, "institutions": [{"display_name": "Meta FAIR"}]},
            ],
        },
        {
            "id": "https://openalex.org/W3",
            "doi": "https://doi.org/10.1000/no-arxiv",
            "ids": {"doi": "https://doi.org/10.1000/no-arxiv"},
            "title": "Non-arXiv Journal Paper Mentioning JEPA",
            "publication_year": 2024,
            "cited_by_count": 500,
            "primary_location": {"source": {"display_name": "Closed Journal"}},
            "locations": [{"landing_page_url": "https://example.org/closed"}],
            "authorships": [],
        },
    ],
}).encode("utf-8")

SAMPLE_ARXIV_HYDRATE = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>http://arxiv.org/abs/2301.08243v3</id>
    <title>Self-Supervised Learning from Images with a Joint-Embedding Predictive Architecture</title>
    <summary>I-JEPA predicts missing target representations in abstract embedding space. Code: https://github.com/facebookresearch/ijepa</summary>
    <author><name>Mahmoud Assran</name></author>
    <category term="cs.CV"/>
    <published>2023-01-19T18:00:00Z</published>
    <updated>2023-04-13T18:00:00Z</updated>
    <arxiv:comment>Accepted at CVPR 2023</arxiv:comment>
  </entry>
  <entry>
    <id>http://arxiv.org/abs/2506.09985v2</id>
    <title>V-JEPA 2: Self-Supervised Video Models Enable Understanding, Prediction and Planning</title>
    <summary>V-JEPA 2 scales video world models to 1M hours of video for planning and robot control.</summary>
    <author><name>Mido Assran</name></author>
    <category term="cs.CV"/>
    <category term="cs.RO"/>
    <published>2025-06-11T18:00:00Z</published>
    <updated>2025-06-15T18:00:00Z</updated>
    <arxiv:comment>Code available at https://github.com/facebookresearch/vjepa2</arxiv:comment>
  </entry>
</feed>
"""

SAMPLE_ARXIV_RECENT = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>http://arxiv.org/abs/2612.22322v1</id>
    <title>Planning from Imitation: Slow Features and On-Policy Data for JEPA World Models</title>
    <summary>JEPA world models learn latent dynamics from offline trajectories. Code: https://github.com/example/jepa-plan</summary>
    <author><name>Zihao Ren</name></author>
    <category term="cs.LG"/>
    <category term="cs.RO"/>
    <published>2026-12-14T10:00:00Z</published>
    <updated>2026-12-14T10:00:00Z</updated>
    <arxiv:comment>Accepted to ICLR 2027</arxiv:comment>
  </entry>
  <entry>
    <id>http://arxiv.org/abs/2612.18609v1</id>
    <title>Decoding JEPAs in Ultrasound Imaging</title>
    <summary>Clinical ultrasound imaging representation study using JEPA.</summary>
    <author><name>Marina Crespo</name></author>
    <category term="cs.CV"/>
    <published>2026-12-11T10:00:00Z</published>
    <updated>2026-12-11T10:00:00Z</updated>
  </entry>
  <entry>
    <id>http://arxiv.org/abs/2311.15830v3</id>
    <title>A-JEPA: Flagged Overlap Preprint</title>
    <summary>Joint-Embedding Predictive Architecture audio study.</summary>
    <author><name>Example Author</name></author>
    <category term="cs.LG"/>
    <published>2023-11-27T10:00:00Z</published>
    <updated>2023-11-27T10:00:00Z</updated>
    <arxiv:comment>arXiv admin note: text overlap with arXiv:2207.06405 by other authors</arxiv:comment>
  </entry>
  <entry>
    <id>http://arxiv.org/abs/2612.16795v1</id>
    <title>QuadGlyph-JEPA for Listed Equities</title>
    <summary>Applying JEPA to stock market chart bars.</summary>
    <author><name>Quant Author</name></author>
    <category term="q-fin.TR"/>
    <published>2026-12-10T10:00:00Z</published>
    <updated>2026-12-10T10:00:00Z</updated>
  </entry>
</feed>
"""

SAMPLE_OPENALEX_BATCH = json.dumps({
    "results": [
        {
            "id": "https://openalex.org/W4",
            "doi": "https://doi.org/10.48550/arxiv.2612.22322",
            "ids": {"doi": "https://doi.org/10.48550/arxiv.2612.22322"},
            "title": "Planning from Imitation: Slow Features and On-Policy Data for JEPA World Models",
            "publication_year": 2026,
            "cited_by_count": 12,
            "primary_location": {"source": {"display_name": "arXiv"}},
            "locations": [{"landing_page_url": "https://arxiv.org/abs/2612.22322"}],
            "authorships": [],
        },
    ],
}).encode("utf-8")


class PaperDiscoveryAndHostTriageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        home = self.root / "home"
        home.mkdir()
        cfg = home / ".gitconfig"
        cfg.write_text("[user]\n\tname = Tester\n\temail = tester@example.test\n", encoding="utf-8")
        self._old_env = dict(os.environ)
        os.environ["HOME"] = str(home)
        os.environ["GIT_CONFIG_GLOBAL"] = str(cfg)
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
        self.vault_dir = self.root / "vault"
        init_vault(self.vault_dir, attachments_dir=self.root / "attachments", preferred_language="zh-CN")
        self.vault = load_vault(self.vault_dir)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._old_env)
        self._tmp.cleanup()

    def _mock_fetch(self, url: str, _timeout: int) -> bytes:
        if "api.openalex.org/works" in url and "title_and_abstract.search" in url:
            return SAMPLE_OPENALEX_JEPA
        if "api.openalex.org/works" in url and "filter=doi" in url:
            return SAMPLE_OPENALEX_BATCH
        if "export.arxiv.org/api/query" in url and "id_list=" in url:
            return SAMPLE_ARXIV_HYDRATE
        if "export.arxiv.org/api/query" in url and "search_query=" in url:
            return SAMPLE_ARXIV_RECENT
        if "arxiv.org/html/2301.08243" in url:
            return b"<h1>I-JEPA</h1><p>I-JEPA predicts missing target representations in abstract embedding space.</p>"
        raise AssertionError(f"Unexpected URL in offline test: {url}")

    def test_build_arxiv_title_abstract_query(self) -> None:
        self.assertEqual(build_arxiv_title_abstract_query("JEPA"), '(ti:"JEPA" OR abs:"JEPA")')
        self.assertEqual(
            build_arxiv_title_abstract_query("JEPA world"),
            '(ti:"JEPA" OR abs:"JEPA") AND (ti:"world" OR abs:"world")',
        )

    def test_quality_signals_venue_code_and_admin_flags(self) -> None:
        sig_cvpr = extract_paper_quality_signals(
            {
                "comment": "Accepted to CVPR 2023. Code: https://github.com/facebookresearch/ijepa",
                "published": "2023-01-19",
                "cited_by_count": 2349,
            },
            now_year=2026,
        )
        self.assertEqual(sig_cvpr["venue"], "CVPR 2023")
        self.assertEqual(sig_cvpr["signal_tier"], "landmark")
        self.assertTrue(sig_cvpr["has_code"])
        self.assertEqual(sig_cvpr["code_urls"], ["https://github.com/facebookresearch/ijepa"])
        self.assertEqual(sig_cvpr["admin_flags"], [])

        sig_review = extract_paper_quality_signals(
            {"comment": "Submitted to ICLR 2027, under review.", "published": "2026-10-01"},
            now_year=2026,
        )
        self.assertIsNone(sig_review["venue"])
        self.assertEqual(sig_review["signal_tier"], "frontier_preprint")

        sig_flagged = extract_paper_quality_signals(
            {"comment": "arXiv admin note: text overlap with arXiv:2207.06405 by other authors", "published": "2023-11-27"},
            now_year=2026,
        )
        self.assertEqual(sig_flagged["admin_flags"], ["text_overlap"])
        self.assertEqual(sig_flagged["signal_tier"], "flagged")

    def test_hybrid_jepa_discovery_filters_noise_and_balances_tracks(self) -> None:
        cfg = read_vault_config(self.vault)
        cfg["interests"] = {
            "topics": ["JEPA", "world models"],
            "focus_questions": ["How do JEPA world models plan over long horizons?"],
            "exclude_keywords": ["ultrasound"],
            "skim_score_threshold": 3.0,
            "deep_score_threshold": 4.0,
        }
        save_vault_config(self.vault, cfg)

        result = discover_papers(
            "JEPA",
            sort="hybrid",
            categories=["cs.CV", "cs.LG", "cs.RO"],
            limit=10,
            vault=self.vault,
            fetcher=self._mock_fetch,
            now_year=2026,
        )
        ids = [item["arxiv_id"] for item in result["items"]]
        # Keeps landmark I-JEPA + V-JEPA 2 and high-signal frontier Planning from Imitation
        self.assertEqual(ids, ["2301.08243", "2506.09985", "2612.22322"])
        # Filters out text_overlap flagged paper, q-fin.TR category mismatch, and Vault exclude keyword "ultrasound"
        self.assertEqual(result["filtered_out_reasons"]["admin_flagged"], 1)
        self.assertEqual(result["filtered_out_reasons"]["category_mismatch"], 1)
        self.assertEqual(result["filtered_out_reasons"]["exclude_keyword:ultrasound"], 1)
        self.assertEqual(result["items"][0]["signal_tier"], "landmark")
        self.assertEqual(result["items"][0]["venue"], "CVPR 2023")
        self.assertEqual(result["items"][2]["signal_tier"], "peer_reviewed")
        self.assertEqual(result["items"][2]["venue"], "ICLR 2027")

        # Venue-only and min-citations filters narrow deterministically and use valid OpenAlex '>' syntax
        seen_urls: list[str] = []

        def tracking_fetch(url: str, timeout: int) -> bytes:
            seen_urls.append(url)
            return self._mock_fetch(url, timeout)

        strict = discover_papers(
            "JEPA",
            sort="hybrid",
            since_year=2023,
            venue_only=True,
            min_citations=100,
            fetcher=tracking_fetch,
            now_year=2026,
        )
        self.assertEqual([item["arxiv_id"] for item in strict["items"]], ["2301.08243"])
        oa_urls = [u for u in seen_urls if "title_and_abstract.search" in u]
        self.assertTrue(oa_urls and "publication_year%3A%3E2022" in oa_urls[0] and "cited_by_count%3A%3E99" in oa_urls[0])

    def test_hybrid_degrades_gracefully_when_openalex_unavailable(self) -> None:
        def arxiv_only_fetch(url: str, _timeout: int) -> bytes:
            if "api.openalex.org" in url:
                raise OSError("OpenAlex unreachable")
            return SAMPLE_ARXIV_RECENT

        result = discover_papers(
            "JEPA",
            sort="hybrid",
            categories=["cs.LG", "cs.RO"],
            fetcher=arxiv_only_fetch,
            now_year=2026,
        )
        self.assertEqual([item["arxiv_id"] for item in result["items"]], ["2612.22322"])
        self.assertTrue(any("OpenAlex" in w for w in result["warnings"]))

    def test_mcp_discover_papers_works_without_vault_and_in_reader_profile(self) -> None:
        empty_dir = self.root / "no-vault-yet"
        empty_dir.mkdir()
        server = KnowledgeWikiMcpServer(default_vault=empty_dir, profile="reader", fetcher=self._mock_fetch)
        resp = server.call_tool("wiki_discover_papers", {"query": "JEPA", "categories": ["cs.CV", "cs.LG"]})
        self.assertFalse(resp["isError"])
        payload = json.loads(resp["content"][0]["text"])
        self.assertTrue(payload["ok"])
        self.assertGreaterEqual(payload["data"]["count"], 2)

    def test_record_triage_persists_host_agent_verdict_without_local_llm(self) -> None:
        captured = capture_url(self.vault, "https://arxiv.org/abs/2301.08243", fetcher=self._mock_fetch)
        source_id = captured["source_id"]
        verdict = {
            "evidence_cue": "CVPR 2023 landmark with 2349 citations and open code.",
            "relevance": 5,
            "novelty": 5,
            "rigor_utility": 5,
            "section_id": None,
            "matched_focus_questions": ["How do JEPA world models avoid pixel reconstruction?"],
            "one_liner": "Foundational image JEPA predicting abstract representations.",
            "archive_reason": None,
        }
        rec = record_triage(self.vault, source_id, verdict, model_id="claude-opus-host")
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["overall_score"], 5.0)
        self.assertEqual(rec["decision"], "recommend_deep")
        triage_file = self.vault_dir / rec["path"]
        self.assertTrue(triage_file.is_file())
        saved = json.loads(triage_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["provenance"]["model_id"], "claude-opus-host")
        library_index = self.vault_dir / "library" / "_index.md"
        self.assertTrue(library_index.is_file())
        self.assertIn("5.0", library_index.read_text(encoding="utf-8"))

        # Verify CLI `folio triage <source_id> --record <file>` works without any local model configured
        record_path = self.root / "verdict.json"
        record_path.write_text(json.dumps({**verdict, "relevance": 4, "novelty": 4, "rigor_utility": 3}), encoding="utf-8")
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = main(["--vault", str(self.vault_dir), "triage", source_id, "--record", str(record_path)])
        self.assertEqual(code, 0)
        cli_out = json.loads(buf.getvalue())
        self.assertEqual(cli_out["data"]["overall_score"], 3.7)
        self.assertEqual(cli_out["data"]["decision"], "skim_only")

        # Invalid score rejected cleanly
        with self.assertRaises(WikiError) as caught:
            record_triage(self.vault, source_id, {**verdict, "relevance": 9})
        self.assertEqual(caught.exception.error_code, ErrorCode.INVALID_INPUT)

    def test_human_render_discover_and_rfc2822_feed_dates(self) -> None:
        result = discover_papers("JEPA", sort="hybrid", categories=["cs.CV", "cs.LG"], fetcher=self._mock_fetch, now_year=2026)
        rendered = render_human_response("discover", result)
        self.assertIn("Paper Discovery: JEPA", rendered)
        self.assertIn("[LANDMARK]", rendered)
        self.assertIn("2349 cites", rendered)
        self.assertIn("CVPR 2023", rendered)

        feed_rendered = render_human_response(
            "feed-add",
            {
                "created": True,
                "subscription": {"sub_id": "sub-pod-1", "name": "localfirst.fm", "kind": "podcast_rss", "mode": "notify", "target": "https://example.test/feed.xml"},
                "recent_items": [{"published": "Tue, 31 Mar 2026 08:00:00 GMT", "title": "Special Episode", "source_id": "rss-1"}],
            },
        )
        self.assertIn("[2026-03-31]", feed_rendered)


if __name__ == "__main__":
    unittest.main()
