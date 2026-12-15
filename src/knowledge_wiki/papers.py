"""Stateless academic paper discovery and deterministic quality-signal filtering.

Combines arXiv Atom (title/abstract scoped search, comments, journal refs) with
optional zero-key OpenAlex citation and venue signals so humans and Host Agents
(Codex / Claude Code / Pi) can gather and filter high-quality topic papers
without requiring a local LLM or third-party API keys.
"""

from __future__ import annotations

import json
import math
import re
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from .adapters.arxiv import (
    extract_arxiv_id,
    fetch_arxiv_atom,
    parse_arxiv_atom_entries,
)
from .adapters.base import (
    HttpFetcher,
    enrich_network_repair_hints,
    safe_http_get,
)
from .errors import ErrorCode, WikiError
from .vault import Vault

OPENALEX_WORKS_API = "https://api.openalex.org/works"
VALID_DISCOVERY_SORTS = ("hybrid", "citations", "recent", "relevance")

_URL_RE = re.compile(r"https?://[^\s<>\"'\[\](){}]+", re.IGNORECASE)
_CODE_HOST_RE = re.compile(
    r"(?:github\.com|gitlab\.com|huggingface\.co|bitbucket\.org|paperswithcode\.com)",
    re.IGNORECASE,
)
_PROJECT_CONTEXT_RE = re.compile(
    r"(?:code|repo|repository|project(?:\s+page)?|homepage|weights|models?|checkpoints?)\s*[:\-]?\s*(https?://[^\s<>\"'\[\](){}]+)",
    re.IGNORECASE,
)
_ADMIN_FLAG_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("withdrawn", re.compile(r"\bwithdrawn\b", re.IGNORECASE)),
    ("text_overlap", re.compile(r"\b(?:text\s+overlap|plagiarism)\b", re.IGNORECASE)),
    ("retracted", re.compile(r"\bretracted\b", re.IGNORECASE)),
)
_UNDER_REVIEW_RE = re.compile(
    r"\b(?:submitted\s+to|under\s+review|in\s+review|preprint\s+under|work\s+in\s+progress)\b",
    re.IGNORECASE,
)
_ACCEPTED_VENUE_RE = re.compile(
    r"\b(?:accepted(?:\s+(?:to|at|by|for|in))?|published(?:\s+(?:at|in))?|to\s+appear(?:\s+(?:at|in))?|appearing\s+in)\s+([A-Za-z][A-Za-z0-9&\-/\s]{1,42}?(?:\s+'?\d{2,4})?)(?=[.;,()\[\]]|$)",
    re.IGNORECASE,
)
_KNOWN_VENUE_RE = re.compile(
    r"\b(CVPR|ICCV|ECCV|ICLR|ICML|NeurIPS|NIPS|ACL|EMNLP|NAACL|AAAI|IJCAI|CoRL|RSS|ICRA|IROS|TMLR|JMLR|TPAMI|Nature|Science|SIGGRAPH|WACV|ICASSP|ICME|KDD|WWW|MLSys|OSDI|SOSP|AISTATS|UAI|COLT|ESANN|MICCAI)\b(?:\s*'?((?:19|20)?\d{2}))?",
    re.IGNORECASE,
)
_OPENALEX_VENUE_ALIASES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"computer vision and pattern recognition", re.IGNORECASE), "CVPR"),
    (re.compile(r"international conference on computer vision", re.IGNORECASE), "ICCV"),
    (re.compile(r"european conference on computer vision", re.IGNORECASE), "ECCV"),
    (re.compile(r"international conference on learning representations", re.IGNORECASE), "ICLR"),
    (re.compile(r"international conference on machine learning", re.IGNORECASE), "ICML"),
    (re.compile(r"neural information processing systems", re.IGNORECASE), "NeurIPS"),
    (re.compile(r"transactions on machine learning research", re.IGNORECASE), "TMLR"),
    (re.compile(r"journal of machine learning research", re.IGNORECASE), "JMLR"),
    (re.compile(r"pattern analysis and machine intelligence", re.IGNORECASE), "TPAMI"),
    (re.compile(r"association for computational linguistics", re.IGNORECASE), "ACL"),
    (re.compile(r"empirical methods in natural language processing", re.IGNORECASE), "EMNLP"),
    (re.compile(r"conference on robot learning", re.IGNORECASE), "CoRL"),
    (re.compile(r"international conference on robotics and automation", re.IGNORECASE), "ICRA"),
)
_PREPRINT_VENUES = {
    "arxiv",
    "arxiv (cornell university)",
    "corr",
    "zenodo",
    "ssrn",
    "ssrn electronic journal",
    "biorxiv",
    "medrxiv",
    "chemrxiv",
    "research square",
    "osf preprints",
    "preprints.org",
    "openreview",
}
_TIER_PRIORITY = {
    "landmark": 0,
    "peer_reviewed": 1,
    "frontier_with_code": 2,
    "frontier_preprint": 3,
    "flagged": 4,
}


def _default_http_get(url: str, timeout: int = 15) -> bytes:
    return safe_http_get(
        url,
        timeout,
        headers={"User-Agent": "transfolio/0.1 (+local-research)"},
    )


def build_arxiv_title_abstract_query(query: str) -> str:
    """Build an arXiv Atom query scoped to title and abstract to reduce bibliography noise."""
    cleaned = " ".join(query.split()).strip()
    terms = [term for term in cleaned.replace('"', "").replace("\\", "").split() if term]
    if not terms:
        raise WikiError(ErrorCode.INVALID_INPUT, "Paper search query must contain search terms.")
    return " AND ".join(f'(ti:"{term}" OR abs:"{term}")' for term in terms)


def _normalize_venue(raw: str | None, *, year: int | None = None) -> str | None:
    if not raw or not isinstance(raw, str):
        return None
    text = " ".join(raw.split()).strip(" .;,")
    if not text:
        return None
    lowered = text.casefold()
    if lowered in _PREPRINT_VENUES or lowered.startswith("arxiv"):
        return None
    for pattern, alias in _OPENALEX_VENUE_ALIASES:
        if pattern.search(text):
            return f"{alias} {year}" if year else alias
    if len(text) > 64:
        text = text[:61].rstrip() + "..."
    return text


def _extract_venue_from_comment(comment: str, journal_ref: str) -> str | None:
    if journal_ref:
        normalized = _normalize_venue(journal_ref)
        if normalized:
            return normalized
    if not comment or _UNDER_REVIEW_RE.search(comment):
        return None
    known = _KNOWN_VENUE_RE.search(comment)
    if known:
        name = known.group(1)
        canonical = {
            "cvpr": "CVPR",
            "iccv": "ICCV",
            "eccv": "ECCV",
            "iclr": "ICLR",
            "icml": "ICML",
            "neurips": "NeurIPS",
            "nips": "NeurIPS",
            "acl": "ACL",
            "emnlp": "EMNLP",
            "naacl": "NAACL",
            "aaai": "AAAI",
            "ijcai": "IJCAI",
            "corl": "CoRL",
            "rss": "RSS",
            "icra": "ICRA",
            "iros": "IROS",
            "tmlr": "TMLR",
            "jmlr": "JMLR",
            "tpami": "TPAMI",
            "nature": "Nature",
            "science": "Science",
            "siggraph": "SIGGRAPH",
            "wacv": "WACV",
            "icassp": "ICASSP",
            "icme": "ICME",
            "kdd": "KDD",
            "www": "WWW",
            "mlsys": "MLSys",
            "osdi": "OSDI",
            "sosp": "SOSP",
            "aistats": "AISTATS",
            "uai": "UAI",
            "colt": "COLT",
            "esann": "ESANN",
            "miccai": "MICCAI",
        }.get(name.casefold(), name)
        yr = known.group(2)
        if yr and len(yr) == 2:
            yr = f"20{yr}"
        return f"{canonical} {yr}" if yr else canonical
    accepted = _ACCEPTED_VENUE_RE.search(comment)
    if accepted:
        return _normalize_venue(accepted.group(1))
    return None


def _extract_code_urls(comment: str, abstract: str) -> list[str]:
    urls: list[str] = []
    combined = f"{comment}\n{abstract}"
    for raw in _URL_RE.findall(combined):
        cleaned = raw.rstrip(".,;:!?)")
        if _CODE_HOST_RE.search(cleaned) and cleaned not in urls:
            urls.append(cleaned)
    for match in _PROJECT_CONTEXT_RE.finditer(combined):
        cleaned = match.group(1).rstrip(".,;:!?)")
        if cleaned not in urls:
            urls.append(cleaned)
    return urls[:5]


def _extract_admin_flags(comment: str) -> list[str]:
    if not comment:
        return []
    return [label for label, pattern in _ADMIN_FLAG_PATTERNS if pattern.search(comment)]


def _parse_year(published: str | None, fallback_year: int | None = None) -> int | None:
    if isinstance(published, str) and len(published) >= 4 and published[:4].isdigit():
        return int(published[:4])
    if isinstance(fallback_year, int):
        return fallback_year
    return None


def extract_paper_quality_signals(
    item: dict[str, Any],
    *,
    now_year: int | None = None,
) -> dict[str, Any]:
    """Derive transparent, deterministic quality signals for one paper item."""
    current_year = now_year or datetime.now(timezone.utc).year
    comment = str(item.get("comment") or "")
    journal_ref = str(item.get("journal_ref") or "")
    abstract = str(item.get("abstract") or item.get("abstract_preview") or "")
    pub_year = _parse_year(item.get("published"), item.get("publication_year"))
    cited_by = item.get("cited_by_count")
    cited_by_int = int(cited_by) if isinstance(cited_by, int) and not isinstance(cited_by, bool) and cited_by >= 0 else None

    venue = _extract_venue_from_comment(comment, journal_ref) or _normalize_venue(
        item.get("openalex_venue"),
        year=pub_year,
    )
    code_urls = _extract_code_urls(comment, abstract)
    admin_flags = _extract_admin_flags(comment)

    citations_per_year: float | None = None
    if cited_by_int is not None and pub_year is not None:
        age_years = max(1, current_year - pub_year + 1)
        citations_per_year = round(cited_by_int / age_years, 1)

    reasons: list[str] = []
    if admin_flags:
        tier = "flagged"
        reasons.extend(f"admin_flag:{flag}" for flag in admin_flags)
    elif cited_by_int is not None and (
        cited_by_int >= 100 or (cited_by_int >= 40 and (citations_per_year or 0.0) >= 25.0)
    ):
        tier = "landmark"
        reasons.append(f"cited:{cited_by_int}")
    elif venue:
        tier = "peer_reviewed"
        reasons.append(f"venue:{venue}")
    elif code_urls or (cited_by_int is not None and cited_by_int >= 10):
        tier = "frontier_with_code"
    else:
        tier = "frontier_preprint"

    if venue and f"venue:{venue}" not in reasons:
        reasons.append(f"venue:{venue}")
    if cited_by_int is not None and cited_by_int > 0 and f"cited:{cited_by_int}" not in reasons:
        reasons.append(f"cited:{cited_by_int}")
    if code_urls:
        reasons.append("open_code")
    if item.get("institutions"):
        reasons.append(f"inst:{item['institutions'][0]}")

    return {
        "venue": venue,
        "peer_reviewed": bool(venue),
        "cited_by_count": cited_by_int,
        "citations_per_year": citations_per_year,
        "has_code": bool(code_urls),
        "code_urls": code_urls,
        "admin_flags": admin_flags,
        "signal_tier": tier,
        "signal_reasons": reasons,
    }


def attach_paper_quality_signals(item: dict[str, Any], *, now_year: int | None = None) -> dict[str, Any]:
    """Return a shallow copy of item augmented with deterministic quality signals."""
    signals = extract_paper_quality_signals(item, now_year=now_year)
    return {
        **item,
        "venue": signals["venue"],
        "cited_by_count": signals["cited_by_count"],
        "citations_per_year": signals["citations_per_year"],
        "has_code": signals["has_code"],
        "code_urls": signals["code_urls"],
        "admin_flags": signals["admin_flags"],
        "signal_tier": signals["signal_tier"],
        "signal_reasons": signals["signal_reasons"],
        "quality_signals": signals,
    }


def _openalex_arxiv_id(work: dict[str, Any]) -> str | None:
    for loc in work.get("locations") or []:
        if not isinstance(loc, dict):
            continue
        for field in ("landing_page_url", "pdf_url"):
            url = loc.get(field)
            if isinstance(url, str) and "arxiv.org" in url.casefold():
                parsed = extract_arxiv_id(url)
                if parsed:
                    return parsed[0]
    ids = work.get("ids") if isinstance(work.get("ids"), dict) else {}
    for candidate in (work.get("doi"), ids.get("doi")):
        if isinstance(candidate, str):
            match = re.search(r"10\.48550/arxiv\.(\d{4}\.\d{4,5}|[a-z\-]+/\d{7})", candidate, re.IGNORECASE)
            if match:
                return match.group(1)
    return None


def _openalex_institutions(work: dict[str, Any]) -> list[str]:
    insts: list[str] = []
    for author in (work.get("authorships") or [])[:6]:
        if not isinstance(author, dict):
            continue
        for inst in author.get("institutions") or []:
            name = inst.get("display_name") if isinstance(inst, dict) else None
            if isinstance(name, str) and name.strip() and name.strip() not in insts:
                insts.append(name.strip())
    return insts[:4]


def _openalex_authors(work: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for author in (work.get("authorships") or [])[:12]:
        if not isinstance(author, dict):
            continue
        info = author.get("author") if isinstance(author.get("author"), dict) else {}
        name = info.get("display_name")
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    return names


def _openalex_venue(work: dict[str, Any]) -> str | None:
    primary = work.get("primary_location") if isinstance(work.get("primary_location"), dict) else {}
    source = primary.get("source") if isinstance(primary.get("source"), dict) else {}
    name = source.get("display_name")
    return name.strip() if isinstance(name, str) and name.strip() else None


def _sanitize_openalex_search(query: str) -> str:
    cleaned = re.sub(r'[|,;:]+', " ", " ".join(query.split())).strip()
    if not cleaned:
        raise WikiError(ErrorCode.INVALID_INPUT, "Paper search query must not be empty.")
    return f'"{cleaned}"' if " " in cleaned else cleaned


def _search_openalex_landmarks(
    query: str,
    *,
    limit: int,
    since_year: int | None,
    min_citations: int | None,
    fetcher: HttpFetcher,
) -> list[dict[str, Any]]:
    filters = [f"title_and_abstract.search:{_sanitize_openalex_search(query)}"]
    if since_year is not None:
        filters.append(f"publication_year:>{since_year - 1}")
    if min_citations is not None and min_citations > 0:
        filters.append(f"cited_by_count:>{min_citations - 1}")
    url = OPENALEX_WORKS_API + "?" + urlencode({
        "filter": ",".join(filters),
        "sort": "cited_by_count:desc",
        "per-page": max(25, min(50, limit * 3)),
        "select": "id,doi,ids,title,publication_year,cited_by_count,primary_location,locations,authorships",
    })
    raw = fetcher(url, 12)
    payload = json.loads(raw.decode("utf-8", errors="replace"))
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for work in payload.get("results") or []:
        if not isinstance(work, dict):
            continue
        arxiv_id = _openalex_arxiv_id(work)
        if not arxiv_id or arxiv_id in seen_ids:
            continue
        seen_ids.add(arxiv_id)
        year = work.get("publication_year")
        results.append({
            "source_id": f"arxiv-{arxiv_id.replace('/', '-')}",
            "arxiv_id": arxiv_id,
            "resolved_id": arxiv_id,
            "title": " ".join(str(work.get("title") or f"arXiv:{arxiv_id}").split()),
            "url": f"https://arxiv.org/abs/{arxiv_id}",
            "published": f"{year}-01-01" if isinstance(year, int) else "",
            "publication_year": year if isinstance(year, int) else None,
            "updated": "",
            "authors": _openalex_authors(work),
            "institutions": _openalex_institutions(work),
            "categories": [],
            "abstract": "",
            "abstract_preview": "",
            "abstract_complete": False,
            "cited_by_count": work.get("cited_by_count"),
            "openalex_venue": _openalex_venue(work),
            "discovery_track": "landmark",
        })
    return results


def _hydrate_arxiv_by_ids(
    arxiv_ids: list[str],
    *,
    fetcher: HttpFetcher | None,
) -> dict[str, dict[str, Any]]:
    if not arxiv_ids:
        return {}
    batch = list(dict.fromkeys(arxiv_ids))[:40]
    url = "https://export.arxiv.org/api/query?" + urlencode({
        "id_list": ",".join(batch),
        "max_results": len(batch),
    })
    raw = fetcher(url, 12) if fetcher else fetch_arxiv_atom(url, 12, fetcher=_default_http_get)
    parsed = parse_arxiv_atom_entries(raw)
    return {item["arxiv_id"]: item for item in parsed}


def _enrich_with_openalex_batch(
    items: list[dict[str, Any]],
    *,
    fetcher: HttpFetcher,
) -> dict[str, dict[str, Any]]:
    arxiv_ids = [item["arxiv_id"] for item in items if item.get("arxiv_id") and item.get("cited_by_count") is None]
    if not arxiv_ids:
        return {}
    batch = list(dict.fromkeys(arxiv_ids))[:35]
    doi_filter = "|".join(f"https://doi.org/10.48550/arxiv.{aid}" for aid in batch)
    url = OPENALEX_WORKS_API + "?" + urlencode({
        "filter": f"doi:{doi_filter}",
        "per-page": len(batch),
        "select": "id,doi,ids,title,publication_year,cited_by_count,primary_location,locations,authorships",
    })
    raw = fetcher(url, 12)
    payload = json.loads(raw.decode("utf-8", errors="replace"))
    by_arxiv: dict[str, dict[str, Any]] = {}
    by_title: dict[str, dict[str, Any]] = {}
    for work in payload.get("results") or []:
        if not isinstance(work, dict):
            continue
        meta = {
            "cited_by_count": work.get("cited_by_count"),
            "openalex_venue": _openalex_venue(work),
            "institutions": _openalex_institutions(work),
            "publication_year": work.get("publication_year"),
        }
        aid = _openalex_arxiv_id(work)
        if aid:
            by_arxiv[aid] = meta
        title = " ".join(str(work.get("title") or "").split()).casefold()
        if title:
            by_title[title] = meta
    resolved: dict[str, dict[str, Any]] = {}
    for item in items:
        aid = item.get("arxiv_id")
        if not aid:
            continue
        hit = by_arxiv.get(aid) or by_title.get(" ".join(str(item.get("title") or "").split()).casefold())
        if hit:
            resolved[aid] = hit
    return resolved


def _search_arxiv_track(
    query: str,
    *,
    sort_by: str,
    max_results: int,
    fetcher: HttpFetcher | None,
) -> tuple[str, list[dict[str, Any]]]:
    atom_url = "https://export.arxiv.org/api/query?" + urlencode({
        "search_query": build_arxiv_title_abstract_query(query),
        "sortBy": sort_by,
        "sortOrder": "descending",
        "max_results": max_results,
    })
    raw = fetcher(atom_url, 12) if fetcher else fetch_arxiv_atom(atom_url, 12, fetcher=_default_http_get)
    entries = parse_arxiv_atom_entries(raw)
    items = [
        {
            **entry,
            "abstract_preview": entry["abstract"][:240],
            "abstract_complete": bool(entry["abstract"]),
            "institutions": [],
            "discovery_track": "frontier" if sort_by == "submittedDate" else "relevance",
        }
        for entry in entries
    ]
    return atom_url, items


def _capture_statuses_for_vault(vault: Vault | None) -> dict[str, str]:
    if vault is None or not vault.source_registry_dir.is_dir():
        return {}
    statuses: dict[str, str] = {}
    for reg_file in vault.source_registry_dir.glob("*.json"):
        try:
            record = json.loads(reg_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        source_id = record.get("source_id")
        if not source_id:
            continue
        raw = str(record.get("status") or "")
        if raw == "ready":
            statuses[str(source_id)] = "captured"
        elif raw.startswith("partial") or record.get("last_error"):
            statuses[str(source_id)] = "partial"
    return statuses


def _vault_exclude_keywords(vault: Vault | None) -> list[str]:
    if vault is None:
        return []
    from .triage import read_interests_config

    interests, _ = read_interests_config(vault)
    return [str(word).strip() for word in interests.get("exclude_keywords", []) if isinstance(word, str) and word.strip()]


def discover_papers(
    query: str,
    *,
    sort: str = "hybrid",
    categories: list[str] | None = None,
    since_year: int | None = None,
    min_citations: int | None = None,
    venue_only: bool = False,
    with_code_only: bool = False,
    exclude_keywords: list[str] | None = None,
    include_flagged: bool = False,
    enrich_citations: bool = True,
    limit: int = 15,
    vault: Vault | None = None,
    fetcher: HttpFetcher | None = None,
    now_year: int | None = None,
) -> dict[str, Any]:
    """Discover and deterministically filter high-quality topic papers (read-only)."""
    cleaned_query = " ".join(query.split()).strip()
    if not cleaned_query:
        raise WikiError(ErrorCode.INVALID_INPUT, "Paper search query must not be empty.")
    if sort not in VALID_DISCOVERY_SORTS:
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            f"Unsupported sort mode: {sort}",
            repair_hints={"allowed_sorts": list(VALID_DISCOVERY_SORTS)},
        )
    if limit < 1 or limit > 50:
        raise WikiError(ErrorCode.INVALID_INPUT, "--limit must be between 1 and 50.")

    cats = [c.strip() for c in (categories or []) if c and c.strip()]
    cat_set = {c.casefold() for c in cats}
    excludes = list(dict.fromkeys([
        *[w.strip() for w in (exclude_keywords or []) if w and w.strip()],
        *_vault_exclude_keywords(vault),
    ]))
    http_get = fetcher or _default_http_get
    warnings: list[str] = []
    tracks_used: list[str] = []
    merged: dict[str, dict[str, Any]] = {}
    raw_candidates_count = 0

    def _merge_item(candidate: dict[str, Any]) -> None:
        aid = candidate["arxiv_id"]
        existing = merged.get(aid)
        if existing is None:
            merged[aid] = dict(candidate)
            return
        # Combine landmark + frontier metadata without losing full abstract or citations.
        if existing.get("discovery_track") != candidate.get("discovery_track"):
            existing["discovery_track"] = "both"
        if not existing.get("abstract") and candidate.get("abstract"):
            existing["abstract"] = candidate["abstract"]
            existing["abstract_preview"] = candidate["abstract"][:240]
            existing["abstract_complete"] = bool(candidate.get("abstract_complete"))
        for field in ("categories", "authors", "institutions"):
            if not existing.get(field) and candidate.get(field):
                existing[field] = candidate[field]
        for field in ("comment", "journal_ref", "pdf_url", "openalex_venue", "resolved_id"):
            if not existing.get(field) and candidate.get(field):
                existing[field] = candidate[field]
        if existing.get("cited_by_count") is None and candidate.get("cited_by_count") is not None:
            existing["cited_by_count"] = candidate["cited_by_count"]
        if len(str(candidate.get("published") or "")) > len(str(existing.get("published") or "")):
            existing["published"] = candidate["published"]

    # 1) Landmark citation track via OpenAlex + batch arXiv hydration.
    if sort in ("hybrid", "citations"):
        try:
            oa_hits = _search_openalex_landmarks(
                cleaned_query,
                limit=limit,
                since_year=since_year,
                min_citations=min_citations,
                fetcher=http_get,
            )
            tracks_used.append("openalex_citations")
            raw_candidates_count += len(oa_hits)
            if oa_hits:
                try:
                    hydrated = _hydrate_arxiv_by_ids([item["arxiv_id"] for item in oa_hits], fetcher=fetcher)
                except (OSError, HTTPException, ValueError, ET.ParseError) as exc:
                    warnings.append(f"arXiv metadata hydration degraded for OpenAlex hits: {exc}")
                    hydrated = {}
                for item in oa_hits:
                    arxiv_meta = hydrated.get(item["arxiv_id"])
                    if arxiv_meta:
                        item = {
                            **item,
                            **arxiv_meta,
                            "cited_by_count": item["cited_by_count"],
                            "openalex_venue": item["openalex_venue"],
                            "institutions": item["institutions"],
                            "abstract_preview": arxiv_meta["abstract"][:240],
                            "abstract_complete": bool(arxiv_meta["abstract"]),
                            "discovery_track": "landmark",
                        }
                    _merge_item(item)
        except (OSError, HTTPException, HTTPError, URLError, ValueError) as exc:
            if sort == "citations":
                raise WikiError(
                    ErrorCode.FETCH_FAILED,
                    f"Failed to query OpenAlex for '{cleaned_query}': {exc}",
                    stage="discover_papers",
                    repair_hints=enrich_network_repair_hints({"sort": sort}, exc, target_url=OPENALEX_WORKS_API),
                ) from exc
            warnings.append(f"OpenAlex citation track unavailable ({exc}); falling back to arXiv.")

    # 2) Frontier / relevance track via title/abstract-scoped arXiv Atom.
    if sort in ("hybrid", "recent", "relevance") or (sort == "hybrid" and not merged):
        arxiv_sort = "relevance" if sort == "relevance" else "submittedDate"
        try:
            _, arxiv_hits = _search_arxiv_track(
                cleaned_query,
                sort_by=arxiv_sort,
                max_results=max(30, min(50, limit * 3)),
                fetcher=fetcher,
            )
            tracks_used.append(f"arxiv_{arxiv_sort}")
            raw_candidates_count += len(arxiv_hits)
            for item in arxiv_hits:
                _merge_item(item)
        except (OSError, HTTPException, HTTPError, URLError, ValueError, ET.ParseError) as exc:
            if not merged:
                raise WikiError(
                    ErrorCode.FETCH_FAILED,
                    f"Failed to search arXiv for '{cleaned_query}': {exc}",
                    stage="discover_papers",
                    repair_hints=enrich_network_repair_hints(
                        {"query": cleaned_query, "sort": sort},
                        exc,
                        target_url="https://export.arxiv.org/api/query",
                    ),
                ) from exc
            warnings.append(f"arXiv {arxiv_sort} track unavailable ({exc}); returning OpenAlex hits only.")

    # 3) Best-effort OpenAlex citation/venue enrichment for arXiv-only items.
    if enrich_citations and merged:
        unenriched = [item for item in merged.values() if item.get("cited_by_count") is None]
        if unenriched:
            try:
                enriched = _enrich_with_openalex_batch(unenriched, fetcher=http_get)
                for aid, meta in enriched.items():
                    target = merged.get(aid)
                    if target is None:
                        continue
                    if target.get("cited_by_count") is None and meta.get("cited_by_count") is not None:
                        target["cited_by_count"] = meta["cited_by_count"]
                    if not target.get("openalex_venue") and meta.get("openalex_venue"):
                        target["openalex_venue"] = meta["openalex_venue"]
                    if not target.get("institutions") and meta.get("institutions"):
                        target["institutions"] = meta["institutions"]
            except (OSError, HTTPException, HTTPError, URLError, ValueError) as exc:
                warnings.append(f"OpenAlex citation enrichment unavailable ({exc}); using arXiv signals only.")

    # 4) Attach deterministic quality signals + Vault capture status, then filter.
    capture_statuses = _capture_statuses_for_vault(vault)
    filtered_reasons: Counter[str] = Counter()
    kept: list[dict[str, Any]] = []
    for raw_item in merged.values():
        enriched_item = attach_paper_quality_signals(raw_item, now_year=now_year)
        enriched_item["capture_status"] = capture_statuses.get(enriched_item["source_id"], "uncaptured")

        if enriched_item["admin_flags"] and not include_flagged:
            filtered_reasons["admin_flagged"] += 1
            continue
        if cat_set:
            item_cats = {tag.casefold() for tag in (enriched_item.get("categories") or [])}
            if item_cats and not (cat_set & item_cats):
                filtered_reasons["category_mismatch"] += 1
                continue
        pub_year = _parse_year(enriched_item.get("published"), enriched_item.get("publication_year"))
        if since_year is not None and pub_year is not None and pub_year < since_year:
            filtered_reasons["before_since_year"] += 1
            continue
        if min_citations is not None and (enriched_item.get("cited_by_count") or 0) < min_citations:
            filtered_reasons["below_min_citations"] += 1
            continue
        if venue_only and not enriched_item["venue"]:
            filtered_reasons["no_peer_reviewed_venue"] += 1
            continue
        if with_code_only and not enriched_item["has_code"]:
            filtered_reasons["no_open_code"] += 1
            continue
        if excludes:
            haystack = " ".join([
                str(enriched_item.get("title") or ""),
                str(enriched_item.get("abstract") or enriched_item.get("abstract_preview") or ""),
                str(enriched_item.get("comment") or ""),
                " ".join(enriched_item.get("categories") or []),
            ]).casefold()
            matched_kw = next((kw for kw in excludes if kw.casefold() in haystack), None)
            if matched_kw:
                filtered_reasons[f"exclude_keyword:{matched_kw}"] += 1
                continue
        kept.append(enriched_item)

    # 5) Rank candidates cleanly according to sort mode.
    def _landmark_key(x: dict[str, Any]) -> tuple[Any, ...]:
        return (
            1 if x["signal_tier"] == "flagged" else 0,
            -(x.get("cited_by_count") or 0),
            -(x.get("citations_per_year") or 0.0),
            _TIER_PRIORITY.get(x["signal_tier"], 9),
            x.get("published") or "",
        )

    def _frontier_key(x: dict[str, Any]) -> tuple[Any, ...]:
        return (
            _TIER_PRIORITY.get(x["signal_tier"], 9),
            0 if x.get("has_code") else 1,
            -(x.get("cited_by_count") or 0),
            -(int((x.get("published") or "0000-00-00").replace("-", "")[:8]) if (x.get("published") or "").replace("-", "")[:8].isdigit() else 0),
        )

    if sort == "citations":
        ordered = sorted(kept, key=_landmark_key)[:limit]
    elif sort == "recent":
        ordered = sorted(
            kept,
            key=lambda x: (
                1 if x["signal_tier"] == "flagged" else 0,
                -(int((x.get("published") or "0000-00-00").replace("-", "")[:8]) if (x.get("published") or "").replace("-", "")[:8].isdigit() else 0),
                _TIER_PRIORITY.get(x["signal_tier"], 9),
            ),
        )[:limit]
    elif sort == "relevance":
        # Preserve arXiv relevance order, pushing admin-flagged items to the bottom.
        ordered = sorted(kept, key=lambda x: 1 if x["signal_tier"] == "flagged" else 0)[:limit]
    else:
        # Hybrid: balance battle-tested landmarks + high-signal recent frontier papers.
        landmarks = sorted(
            [x for x in kept if x.get("discovery_track") in ("landmark", "both")],
            key=_landmark_key,
        )
        frontier = sorted(
            [x for x in kept if x.get("discovery_track") == "frontier"],
            key=_frontier_key,
        )
        landmark_quota = math.ceil(limit / 2) if frontier else limit
        chosen = landmarks[:landmark_quota]
        remaining = limit - len(chosen)
        chosen.extend(frontier[:remaining])
        if len(chosen) < limit:
            chosen_ids = {x["arxiv_id"] for x in chosen}
            leftovers = [x for x in landmarks[landmark_quota:] + frontier[remaining:] if x["arxiv_id"] not in chosen_ids]
            chosen.extend(leftovers[: limit - len(chosen)])
        ordered = chosen

    # Strip internal OpenAlex scratch key from output.
    clean_items = [{k: v for k, v in item.items() if k != "openalex_venue"} for item in ordered]
    tier_counts = dict(Counter(item["signal_tier"] for item in clean_items))
    return {
        "query": cleaned_query,
        "sort": sort,
        "tracks_used": tracks_used,
        "filters": {
            "categories": cats,
            "since_year": since_year,
            "min_citations": min_citations,
            "venue_only": venue_only,
            "with_code_only": with_code_only,
            "exclude_keywords": excludes,
            "include_flagged": include_flagged,
        },
        "total_candidates": raw_candidates_count,
        "unique_candidates": len(merged),
        "filtered_out_count": sum(filtered_reasons.values()),
        "filtered_out_reasons": dict(filtered_reasons),
        "tier_counts": tier_counts,
        "count": len(clean_items),
        "items": clean_items,
        "warnings": warnings,
    }
