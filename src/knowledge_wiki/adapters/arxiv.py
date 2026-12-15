"""arXiv paper capture adapter using Python standard library only."""

from __future__ import annotations

import html
import json
import re
import threading
import time
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit

from ..asr import ASRAdapter
from ..errors import ErrorCode, WikiError
from ..vault import sha256_bytes
from .base import (
    CapturePayload,
    HttpFetcher,
    enrich_network_repair_hints,
    is_network_restricted_error,
    safe_http_get,
)
from .pdf import STDLIB_PDF_WARNING, extract_pdf_bytes

ARXIV_API = "https://export.arxiv.org/api/query"
_ATOM_REQUEST_LOCK = threading.Lock()
_last_atom_request: float | None = None
ARXIV_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
}

_ARXIV_ID_RE = re.compile(
    r"(?:arxiv\.org/(?:abs|pdf|html)/|^arxiv:)(?P<id>(?:\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?)",
    re.IGNORECASE,
)


def extract_arxiv_id(url: str) -> tuple[str, str] | None:
    """Return (base_id, requested_id_with_optional_version) if URL is an arXiv target."""
    cleaned = url.strip()
    match = _ARXIV_ID_RE.search(cleaned)
    if not match:
        return None
    full_id = match.group("id")
    if full_id.lower().endswith(".pdf"):
        full_id = full_id[:-4]
    base_id = re.sub(r"v\d+$", "", full_id)
    return base_id, full_id


def _atom_entry_metadata(entry: ET.Element, resolved_id: str) -> dict[str, Any]:
    authors = [
        " ".join((author.findtext("atom:name", "", ARXIV_NS) or "").split())
        for author in entry.findall("atom:author", ARXIV_NS)
    ]
    pdf_url = next(
        (link.attrib["href"] for link in entry.findall("atom:link", ARXIV_NS)
         if link.get("title") == "pdf" and link.get("href")),
        f"https://arxiv.org/pdf/{resolved_id}.pdf",
    )
    comment = " ".join((entry.findtext("arxiv:comment", "", ARXIV_NS) or "").split())
    journal_ref = " ".join((entry.findtext("arxiv:journal_ref", "", ARXIV_NS) or "").split())
    metadata: dict[str, Any] = {
        "resolved_id": resolved_id,
        "title": " ".join((entry.findtext("atom:title", "", ARXIV_NS) or "").split()),
        "abstract": " ".join((entry.findtext("atom:summary", "", ARXIV_NS) or "").split()),
        "authors": [author for author in authors if author],
        "categories": [
            category.attrib["term"] for category in entry.findall("atom:category", ARXIV_NS)
            if category.get("term")
        ],
        "published": (entry.findtext("atom:published", "", ARXIV_NS) or "")[:10],
        "updated": (entry.findtext("atom:updated", "", ARXIV_NS) or "")[:10],
        "pdf_url": pdf_url,
    }
    if comment:
        metadata["comment"] = comment
    if journal_ref:
        metadata["journal_ref"] = journal_ref
    return metadata


def parse_arxiv_atom_entries(xml_bytes: bytes) -> list[dict[str, Any]]:
    """Extract canonical paper identities and complete metadata from an arXiv Atom feed."""
    root = ET.fromstring(xml_bytes)
    if root.tag != f"{{{ARXIV_NS['atom']}}}feed":
        raise ValueError("arXiv lookup did not return an Atom feed.")
    papers = []
    for entry in root.findall("atom:entry", ARXIV_NS):
        identifier = (entry.findtext("atom:id", "", ARXIV_NS) or "").strip()
        try:
            parsed_url = urlsplit(identifier)
        except ValueError:
            continue
        if parsed_url.path == "/api/errors":
            raise ValueError("arXiv returned an Atom lookup error.")
        if (
            parsed_url.scheme not in {"http", "https"}
            or parsed_url.netloc not in {"arxiv.org", "www.arxiv.org", "export.arxiv.org"}
            or not parsed_url.path.startswith("/abs/")
        ):
            continue
        resolved = _ARXIV_ID_RE.fullmatch(f"arxiv:{parsed_url.path.removeprefix('/abs/')}")
        if resolved is None:
            continue
        resolved_id = resolved.group("id")
        base_id = re.sub(r"v\d+$", "", resolved_id, flags=re.IGNORECASE)
        item = _atom_entry_metadata(entry, resolved_id)
        if item["title"]:
            papers.append({
                **item,
                "source_id": f"arxiv-{base_id.replace('/', '-')}",
                "arxiv_id": base_id,
                "url": f"https://arxiv.org/abs/{base_id}",
            })
    return papers


def default_http_get(url: str, timeout: int = 30, *, max_attempts: int = 3) -> bytes:
    """HTTP GET with bounded retry/backoff for transient arXiv errors."""
    last_err: Exception | None = None
    attempts = max(1, max_attempts)
    for attempt in range(attempts):
        try:

            return safe_http_get(url, timeout, headers={"User-Agent": "knowledge-wiki/0.1 (+local-research)"})

        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            last_err = exc
            if isinstance(exc, URLError) and any(
                marker in str(exc)
                for marker in ("Blocked non-public", "Unsupported HTTP URL", "Invalid HTTP URL")
            ):
                raise
            if isinstance(exc, HTTPError) and exc.code in (403, 404, 410):
                raise
            if is_network_restricted_error(exc):
                raise RuntimeError(f"GET {url} blocked by network/DNS: {exc}") from exc
            if attempt < attempts - 1:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"GET {url} failed: {last_err}") from last_err


def fetch_arxiv_atom(url: str, timeout: int, *, fetcher: HttpFetcher | None = None) -> bytes:
    """Serialize legacy API calls and space their starts by at least three seconds."""
    global _last_atom_request
    with _ATOM_REQUEST_LOCK:
        if _last_atom_request is not None:
            delay = 3.0 - (time.monotonic() - _last_atom_request)
            if delay > 0:
                time.sleep(delay)
        _last_atom_request = time.monotonic()
        if fetcher is None:
            return default_http_get(url, timeout, max_attempts=1)
        return fetcher(url, timeout)


class _ArxivHtmlExtractor(HTMLParser):
    """Lightweight HTML-to-Markdown-paragraphs extractor for arXiv HTML papers."""

    _SKIP_TAGS = {"script", "style", "nav", "header", "footer", "svg", "noscript"}
    _HEADING_TAGS = {"h1", "h2", "h3", "h4"}
    _BLOCK_TAGS = {"p", "li", "blockquote", "figcaption"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._active_tag: str | None = None
        self._buf: list[str] = []
        self.blocks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t in self._HEADING_TAGS or t in self._BLOCK_TAGS:
            self._flush()
            self._active_tag = t

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return
        if t == self._active_tag:
            self._flush()
            self._active_tag = None

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or self._active_tag is None:
            return
        self._buf.append(data)

    def _flush(self) -> None:
        if not self._active_tag or not self._buf:
            self._buf.clear()
            return
        text = " ".join(html.unescape("".join(self._buf)).split()).strip()
        self._buf.clear()
        if not text:
            return
        if self._active_tag == "h1":
            self.blocks.append(f"## {text}")
        elif self._active_tag == "h2":
            self.blocks.append(f"### {text}")
        elif self._active_tag in ("h3", "h4"):
            self.blocks.append(f"#### {text}")
        elif self._active_tag == "li":
            self.blocks.append(f"- {text}")
        else:
            self.blocks.append(text)


def extract_arxiv_html_blocks(raw_html: str) -> list[str]:
    """Extract clean readable headings and paragraphs from arXiv HTML source."""
    parser = _ArxivHtmlExtractor()
    parser.feed(raw_html)
    parser._flush()
    return [blk for blk in parser.blocks if len(blk) >= 4]


class _ArxivAbsMetaParser(HTMLParser):
    """Parse official Highwire citation_* <meta> tags from https://arxiv.org/abs/<id>."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, list[str]] = {}
        self.canonical: str = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "meta":
            name = attr_map.get("name", "").lower()
            content = attr_map.get("content", "").strip()
            if name.startswith("citation_") and content:
                self.meta.setdefault(name, []).append(content)
        elif t == "link" and attr_map.get("rel", "").lower() == "canonical":
            href = attr_map.get("href", "").strip()
            if href:
                self.canonical = href


def _parse_abs_page_metadata(raw_html: str, requested_id: str) -> dict[str, object]:
    """Extract normalized paper metadata from an official arXiv /abs/ HTML page."""
    parser = _ArxivAbsMetaParser()
    parser.feed(raw_html)
    meta = parser.meta
    title = " ".join((meta.get("citation_title", [""])[0]).split())
    abstract = " ".join((meta.get("citation_abstract", [""])[0]).split())
    if not title:
        raise ValueError("arXiv /abs/ page missing citation_title metadata.")
    authors = [" ".join(a.split()) for a in meta.get("citation_author", []) if a.strip()]
    published = (meta.get("citation_date", [""])[0]).replace("/", "-")[:10]
    updated = (meta.get("citation_online_date", [published])[0]).replace("/", "-")[:10]
    arxiv_id = (meta.get("citation_arxiv_id", [requested_id])[0]).strip() or requested_id
    # Detect explicit version tag like [v2] in submission history when unversioned ID was requested.
    resolved_id = arxiv_id
    if not re.search(r"v\d+$", resolved_id):
        ver_matches = re.findall(rf"/abs/{re.escape(resolved_id)}(v\d+)", raw_html)
        if ver_matches:
            resolved_id = f"{resolved_id}{ver_matches[-1]}"
    pdf_url = (meta.get("citation_pdf_url", [""])[0]).strip() or f"https://arxiv.org/pdf/{resolved_id}.pdf"
    cats = sorted(set(re.findall(r"\(([a-z\-]+\.[A-Z]{2})\)", raw_html)))
    return {
        "resolved_id": resolved_id,
        "title": title,
        "abstract": abstract,
        "authors": authors,
        "categories": cats,
        "published": published,
        "updated": updated,
        "pdf_url": pdf_url,
    }


class ArxivAdapter:
    """Capture adapter for arXiv paper URLs and IDs."""

    name = "arxiv"

    def matches(self, url: str) -> bool:
        return extract_arxiv_id(url) is not None

    def capture(
        self,
        url: str,
        *,
        attachments_dir: Path,
        asr_adapter: ASRAdapter | None = None,
        language: str = "auto",
        download_media: bool = False,
        episode_hint: str | None = None,
        fetcher: HttpFetcher | None = None,
        arxiv_metadata: dict[str, Any] | None = None,
    ) -> CapturePayload:
        parsed = extract_arxiv_id(url)
        if not parsed:
            raise WikiError(
                ErrorCode.INVALID_INPUT,
                f"Not a recognized arXiv URL: {url}",
                stage="route",
            )
        base_id, requested_id = parsed
        http_get = fetcher or default_http_get

        def _fetch_fast(target_url: str, timeout_s: int) -> bytes:
            if fetcher is None:
                return default_http_get(target_url, timeout=timeout_s, max_attempts=1)
            return http_get(target_url, timeout_s)

        warnings: list[str] = []
        if arxiv_metadata is not None:
            resolved = str(arxiv_metadata.get("resolved_id") or "")
            identity = extract_arxiv_id(f"arXiv:{resolved}")
            if (
                identity != (base_id, resolved)
                or requested_id not in {base_id, resolved}
                or not arxiv_metadata.get("title") or not arxiv_metadata.get("abstract")
            ):
                raise WikiError(ErrorCode.INVALID_INPUT, "arXiv metadata does not match the requested paper.", stage="parse_metadata")
            meta = arxiv_metadata
        else:
            api_url = f"{ARXIV_API}?{urlencode({'id_list': requested_id})}"
            atom_err: Exception | None = None
            xml_bytes: bytes | None = None
            try:
                # Fail fast on Atom API timeout/403 so official /abs/ fallback runs within seconds.
                xml_bytes = fetcher(api_url, 8) if fetcher is not None else fetch_arxiv_atom(api_url, 8)
            except Exception as exc:
                atom_err = exc

            if xml_bytes is not None:
                try:
                    root = ET.fromstring(xml_bytes)
                    entry = root.find("atom:entry", ARXIV_NS)
                except ET.ParseError as exc:
                    raise WikiError(
                        ErrorCode.FETCH_FAILED,
                        f"Failed to parse arXiv Atom XML for {requested_id}: {exc}",
                        stage="parse_metadata",
                    ) from exc

                if entry is None:
                    raise WikiError(
                        ErrorCode.FETCH_FAILED,
                        f"arXiv returned no entry for {requested_id}.",
                        stage="parse_metadata",
                        repair_hints={"arxiv_id": requested_id},
                    )

                abs_url = (entry.findtext("atom:id", "", ARXIV_NS) or "").strip()
                resolved_id = abs_url.rsplit("/abs/", 1)[-1] if "/abs/" in abs_url else requested_id
                meta = _atom_entry_metadata(entry, resolved_id)
                if not meta["title"]:
                    raise WikiError(
                        ErrorCode.FETCH_FAILED,
                        f"arXiv entry for {requested_id} had empty title (invalid paper ID).",
                        stage="parse_metadata",
                        repair_hints={"arxiv_id": requested_id},
                    )
            else:
                # Official /abs/ HTML fallback when export.arxiv.org API is unavailable (e.g. HTTP 403/429).
                abs_fallback_url = f"https://arxiv.org/abs/{requested_id}"
                try:
                    abs_html = http_get(abs_fallback_url, 30).decode("utf-8", errors="replace")
                    meta = _parse_abs_page_metadata(abs_html, requested_id)
                except Exception as fallback_exc:
                    hints = enrich_network_repair_hints(
                        {"api_url": api_url, "abs_url": abs_fallback_url, "arxiv_id": requested_id},
                        fallback_exc if is_network_restricted_error(fallback_exc) else atom_err,
                        target_url=url,
                    )
                    raise WikiError(
                        ErrorCode.FETCH_FAILED,
                        f"Failed to fetch arXiv metadata for {requested_id}: {atom_err} (abs fallback failed: {fallback_exc})",
                        stage="fetch_metadata",
                        repair_hints=hints,
                    ) from fallback_exc
                warnings.append(f"arXiv Atom API unavailable ({atom_err}); resolved metadata from official /abs/ page.")

        resolved_id = str(meta["resolved_id"])
        title = str(meta["title"])
        abstract = str(meta["abstract"])
        authors = list(meta["authors"])  # type: ignore[arg-type]
        categories = list(meta["categories"])  # type: ignore[arg-type]
        published = str(meta["published"])
        updated = str(meta["updated"])
        pdf_url = (
            f"https://arxiv.org/pdf/{resolved_id}"
            if arxiv_metadata is not None else str(meta["pdf_url"])
        )

        body_mode = "abstract_only"
        html_blocks: list[str] = []
        html_url = f"https://arxiv.org/html/{resolved_id}"
        try:
            html_bytes = _fetch_fast(html_url, 12)
            html_blocks = extract_arxiv_html_blocks(html_bytes.decode("utf-8", errors="replace"))
            if len(html_blocks) >= 3:
                body_mode = "html"
            else:
                warnings.append("arXiv HTML page had insufficient text blocks; falling back to abstract.")
        except Exception as exc:
            warnings.append(f"arXiv HTML full text unavailable ({exc}); stored abstract and metadata.")

        attachments: list[dict[str, Any]] = []
        pdf_fallback = arxiv_metadata is not None and body_mode == "abstract_only"
        pdf_info: dict[str, Any] | None = None
        if download_media or pdf_fallback:
            try:
                pdf_bytes = _fetch_fast(pdf_url, 60) if arxiv_metadata is not None else http_get(pdf_url, 60)
                if arxiv_metadata is not None and not pdf_bytes.startswith(b"%PDF-"):
                    raise ValueError("arXiv did not return a PDF.")
                safe_name = resolved_id.replace("/", "_") + ".pdf"
                pdf_dest = attachments_dir / "arxiv" / safe_name
                pdf_dest.parent.mkdir(parents=True, exist_ok=True)
                pdf_dest.write_bytes(pdf_bytes)
                attachments.append(
                    {
                        "kind": "pdf",
                        "relative_path": f"arxiv/{safe_name}",
                        "url": pdf_url,
                        "sha256": sha256_bytes(pdf_bytes),
                        "size_bytes": len(pdf_bytes),
                    }
                )
            except Exception as exc:
                if pdf_fallback:
                    raise WikiError(
                        ErrorCode.FETCH_FAILED, "arXiv full text is unavailable in HTML and PDF.",
                        stage="fetch_full_text",
                        repair_hints=enrich_network_repair_hints(
                            {"arxiv_id": resolved_id, "html_url": html_url, "pdf_url": pdf_url}, exc,
                            target_url=pdf_url,
                        ),
                    ) from exc
                warnings.append(f"PDF download skipped due to error: {exc}")
            else:
                if pdf_fallback:
                    html_blocks = []
                    body_mode = "pdf_attachment"
                    try:
                        pdf_info = extract_pdf_bytes(pdf_bytes, filename_hint=safe_name)
                        body_mode = "pdf"
                        if pdf_info["extractor"] == "stdlib":
                            warnings.append(STDLIB_PDF_WARNING)
                    except WikiError:
                        warnings.append("Full arXiv PDF was saved, but no text could be extracted.")

        stable_slug = base_id.replace("/", "-")
        source_id = f"arxiv-{stable_slug}"
        canonical_url = f"https://arxiv.org/abs/{resolved_id}"

        md_lines = [
            "---",
            f"source_id: {source_id}",
            "kind: paper",
            f"arxiv_id: {json.dumps(resolved_id)}",
            f"title: {json.dumps(title, ensure_ascii=False)}",
            f"authors: {json.dumps(authors, ensure_ascii=False)}",
            f"categories: {json.dumps(categories, ensure_ascii=False)}",
            f"published: {json.dumps(published)}",
            f"updated: {json.dumps(updated)}",
            f"canonical_url: {json.dumps(canonical_url)}",
            f"pdf_url: {json.dumps(pdf_url)}",
            f"body_mode: {json.dumps(body_mode)}",
            "---",
            "",
            f"# {title}",
            "",
            f"- **arXiv ID**: `{resolved_id}`",
            f"- **Authors**: {', '.join(authors)}",
            f"- **Published / Updated**: {published} / {updated}",
            f"- **Categories**: {', '.join(categories)}",
            f"- **Canonical URL**: {canonical_url}",
            f"- **PDF URL**: {pdf_url}",
            "",
            "## Abstract",
            "",
            abstract,
            "",
        ]
        if html_blocks:
            md_lines.append("## Full Text (arXiv HTML)")
            md_lines.append("")
            for block in html_blocks:
                md_lines.append(block)
                md_lines.append("")
        if pdf_info:
            md_lines.extend(["## Full Text (arXiv PDF)", ""])
            for page, page_text in pdf_info["pages"]:
                md_lines.extend([f"### Page {page}", "", page_text, ""])

        return CapturePayload(
            source_id=source_id,
            kind="paper",
            title=title,
            original_url=url,
            canonical_url=canonical_url,
            evidence_md="\n".join(md_lines),
            public_safe=True,
            source_revision=resolved_id,
            attachments=attachments,
            metadata={
                "arxiv_id": resolved_id,
                "base_arxiv_id": base_id,
                "authors": authors,
                "abstract": abstract,
                "categories": categories,
                "published": published,
                "updated": updated,
                "pdf_url": pdf_url,
                "body_mode": body_mode,
            },
            warnings=warnings,
        )
