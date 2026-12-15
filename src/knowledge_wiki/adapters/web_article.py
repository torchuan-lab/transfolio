"""General web article (and direct web PDF) capture adapter (managed `trafilatura` + pure-stdlib fallback)."""

from __future__ import annotations

import html
import json
import re
import warnings
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from ..asr import ASRAdapter
from ..errors import ErrorCode, WikiError
from ..vault import sha256_bytes
from .base import (
    CapturePayload,
    HttpFetcher,
    enrich_network_repair_hints,
    safe_http_get,
)
from .pdf import STDLIB_PDF_WARNING, extract_pdf_bytes, render_pdf_evidence_md

_HTML_HINT_RE = re.compile(r"<(?:!doctype|html|head|body|article|main|div|p)\b", re.IGNORECASE)
_META_REFRESH_URL_RE = re.compile(
    r"""(?:^|;)\s*url\s*=\s*(?:"([^"]+)"|'([^']+)'|([^;\s>]+))""",
    re.IGNORECASE,
)
_MAX_META_REFRESH_HOPS = 2
_PUBLICATION_CLASSES = {"article-date", "module_date-text", "publication-date", "publish-date", "published-date"}
_X_HOSTS = {"x.com", "twitter.com", "mobile.twitter.com"}
_X_STATUS_PATH = re.compile(r"/[A-Za-z0-9_]{1,15}/status/([0-9]+)/?")
_X_CANONICAL_STATUS = re.compile(
    r"https://(?:www\.)?(?:x\.com|(?:mobile\.)?twitter\.com)(/[A-Za-z0-9_]{1,15}/status/([0-9]+))/?"
)


def _slugify(value: str, *, max_len: int = 24) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:max_len] or "page"


def web_article_source_id(url: str) -> str:
    """Return the ID used when capturing a public web article or remote PDF by URL."""
    cleaned_url = url.strip()
    host = (urlparse(cleaned_url).hostname or "web").lower().removeprefix("www.")
    url_hash = sha256_bytes(cleaned_url.encode("utf-8"))[:10]
    return f"web-{_slugify(host, max_len=24)}-{url_hash}"


def default_http_get(url: str, timeout: int = 30) -> bytes:
    """HTTP GET with explicit User-Agent and timeout."""
    return safe_http_get(url, timeout, headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,text/markdown,text/plain,application/pdf;q=0.9,*/*;q=0.8",
        })



class _WebArticleHtmlParser(HTMLParser):
    """Pure-stdlib HTML-to-Markdown article extractor (fallback when trafilatura is unavailable)."""

    _SKIP_TAGS = {"script", "style", "nav", "header", "footer", "aside", "form", "svg", "noscript", "iframe", "button"}
    _HEADING_MAP = {"h1": "##", "h2": "##", "h3": "###", "h4": "####", "h5": "####", "h6": "####"}
    _BLOCK_TAGS = {"p", "li", "blockquote", "pre", "figcaption"}

    def __init__(self, *, x_status: bool = False) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.refresh_url: str = ""
        self.language = ""
        self.canonical: str = ""
        self.page_title: str = ""
        self._in_title = False
        self._skip_depth = 0
        self._document_form = False
        self._article_depth = 0
        self._main_depth = 0
        self._active_tag: str | None = None
        self._buf: list[str] = []
        self._publication_tag: str | None = None
        self._publication_text: list[str] = []
        self.article_blocks: list[str] = []
        self.main_blocks: list[str] = []
        self.body_blocks: list[str] = []
        self._x_status = x_status
        self._x_body_depth = 0
        self._x_body_seen = False
        self._x_text_depth = 0
        self._x_title = False
        self.x_title = ""
        self._x_title_article_depth: int | None = None
        self.x_language = ""
        self.x_body_blocks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "").strip() for k, v in attrs}
        if t == "html":
            self.language = amap.get("lang", "")
        if t == "meta":
            if (
                not self.refresh_url
                and amap.get("http-equiv", "").lower() == "refresh"
            ):
                match = _META_REFRESH_URL_RE.search(amap.get("content", ""))
                if match:
                    self.refresh_url = (
                        match.group(1) or match.group(2) or match.group(3) or ""
                    ).strip()
            key = (amap.get("property") or amap.get("name") or amap.get("itemprop") or "").lower()
            content = amap.get("content", "")
            if key and content:
                self.meta.setdefault(key, content)
            return
        if "datepublished" not in self.meta and (
            amap.get("itemprop", "").lower() == "datepublished"
            or _PUBLICATION_CLASSES.intersection(amap.get("class", "").split())
            or (t == "time" and "pubdate" in amap)
        ):
            if date_value := amap.get("datetime") or amap.get("content"):
                self.meta["datepublished"] = date_value
            else:
                self._publication_tag = t
        if t == "link" and amap.get("rel", "").lower() == "canonical" and amap.get("href"):
            self.canonical = amap["href"]
            return
        if t == "title":
            self._in_title = True
            return
        # ASP.NET Web Forms can wrap the entire document in a postback form.
        if (
            t == "form" and self._skip_depth == 0 and not self._document_form
            and not self._article_depth and not self._main_depth
            and amap.get("method", "").casefold() == "post"
            and amap.get("action", "").split("?", 1)[0].lower().endswith(".aspx")
        ):
            self._document_form = True
            return
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t == "div":
            if self._x_body_depth:
                self._x_body_depth += 1
            elif (
                self.x_title
                and self._x_title_article_depth is not None
                and (
                    (self._x_title_article_depth > 0 and self._article_depth >= self._x_title_article_depth)
                    or (self._x_title_article_depth == 0 and self._article_depth == 0)
                )
                and not self._x_body_seen
                and amap.get("data-article-part") == "body"
            ):
                self._x_body_depth = 1
                self._x_body_seen = True
                self.x_language = amap.get("lang", "")
            if self._x_text_depth:
                self._x_text_depth += 1
            elif self._x_body_depth and "data-article-body-html" in amap:
                self._flush()
                self._active_tag = None
                self._x_text_depth = 1
                self.x_language = self.x_language or amap.get("lang", "")
        if t == "br" and self._x_text_depth and self._active_tag:
            self._buf.append("\n")
        if t == "article":
            self._article_depth += 1
        elif t == "main":
            self._main_depth += 1
        if t in self._HEADING_MAP or t in self._BLOCK_TAGS:
            self._flush()
            self._active_tag = t
            self._x_title = self._x_status and t == "h1" and amap.get("data-article-part") == "title"

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == self._publication_tag:
            value = " ".join("".join(self._publication_text).split())
            if value:
                self.meta.setdefault("datepublished", value)
            self._publication_tag = None
            self._publication_text.clear()
        if t == "title":
            self._in_title = False
            return
        if t == "form" and self._document_form and not self._skip_depth:
            self._document_form = False
            return
        if t in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return
        if t == self._active_tag:
            self._flush()
            self._active_tag = None
            self._x_title = False
        if t == "div" and self._x_body_depth:
            self._x_body_depth -= 1
            if self._x_text_depth:
                self._x_text_depth -= 1
        if t == "article":
            self._article_depth = max(0, self._article_depth - 1)
            if (
                self._x_title_article_depth is not None
                and self._article_depth < self._x_title_article_depth
            ):
                self._x_title_article_depth = None
        elif t == "main":
            self._main_depth = max(0, self._main_depth - 1)

    def handle_data(self, data: str) -> None:
        if self._publication_tag is not None:
            self._publication_text.append(data)
        if self._in_title:
            self.page_title += data
            return
        if self._skip_depth > 0 or self._active_tag is None:
            return
        self._buf.append(data)

    def _flush(self) -> None:
        if not self._active_tag or not self._buf:
            self._buf.clear()
            return
        raw = "".join(self._buf)
        if not self._x_text_depth and not self._x_title:
            raw = html.unescape(raw)
        self._buf.clear()
        if self._active_tag == "pre":
            code = raw.strip("\n")
            if not code.strip():
                return
            rendered = f"```\n{code}\n```"
        else:
            text = " ".join(raw.split()).strip()
            if not text:
                return
            if self._x_title and not self.x_title:
                self.x_title = text
                self._x_title_article_depth = self._article_depth
            if self._active_tag in self._HEADING_MAP:
                rendered = f"{self._HEADING_MAP[self._active_tag]} {text}"
            elif self._active_tag == "li":
                rendered = f"- {text}"
            elif self._active_tag == "blockquote":
                rendered = f"> {text}"
            else:
                rendered = text

        self.body_blocks.append(rendered)
        if self._x_text_depth:
            self.x_body_blocks.append(rendered)
        if self._main_depth > 0:
            self.main_blocks.append(rendered)
        if self._article_depth > 0:
            self.article_blocks.append(rendered)


def extract_web_article_html(raw_html: str, *, fallback_url: str, use_managed_libs: bool = True) -> dict[str, Any]:
    """Extract clean title, metadata, and Markdown body from HTML (trafilatura with stdlib fallback)."""
    parsed = urlparse(fallback_url)
    host = (parsed.hostname or "").removeprefix("www.")
    x_status = _X_STATUS_PATH.fullmatch(parsed.path) if host in _X_HOSTS else None

    # Always parse lightweight HTML metadata via stdlib so canonical/og:title are reliable.
    parser = _WebArticleHtmlParser(x_status=x_status is not None)
    parser.feed(raw_html)
    parser._flush()

    title = (
        parser.meta.get("citation_title")
        or parser.meta.get("og:title")
        or parser.meta.get("twitter:title")
        or " ".join(parser.page_title.split()).strip()
        or urlparse(fallback_url).netloc
        or "Untitled Article"
    )
    author = (
        parser.meta.get("author")
        or parser.meta.get("article:author")
        or parser.meta.get("citation_author")
        or ""
    )
    published = (
        parser.meta.get("article:published_time")
        or parser.meta.get("publish_date")
        or parser.meta.get("date")
        or ""
    )[:19]
    description = parser.meta.get("og:description") or parser.meta.get("description") or ""
    canonical = parser.canonical or fallback_url
    language = parser.language or parser.meta.get("og:locale")
    source_metadata = {
        key: parser.meta[field]
        for key, field in {
            "publisher": "og:site_name",
            "section": "article:section",
            "company": "company",
            "ticker": "ticker",
            "publication_date": "datepublished",
        }.items()
        if field in parser.meta
    }

    if x_status:
        og_url = parser.meta.get("og:url", "")
        canonical_status = _X_CANONICAL_STATUS.fullmatch(og_url)
        status_matches = not og_url or (canonical_status is not None and canonical_status[2] == x_status[1])
        og_title = " ".join(parser.meta.get("og:title", "").split())
        author_name, on_x, status_title = og_title.partition(" on X: ")
        article_title = status_title.removesuffix(" / X") if on_x else og_title
        article_matches = parser.x_title and article_title in ("", parser.x_title, f'"{parser.x_title}"')
        return {
            "title": parser.x_title or title,
            "author": author_name if on_x else author,
            "published": published,
            "description": description,
            "canonical_url": "https://x.com" + (
                canonical_status[1] if canonical_status and status_matches else parsed.path.rstrip("/")
            ),
            "language": parser.x_language,
            "body_md": "\n\n".join(parser.x_body_blocks) if article_matches and status_matches else "",
            "extractor": "x-article-html",
            **source_metadata,
        }

    if use_managed_libs:
        try:
            # trafilatura only parses already-fetched HTML here; silence
            # urllib3's import-time PySocks warning when SOCKS is unused.
            with warnings.catch_warnings():
                warnings.filterwarnings("ignore", message=".*PySocks.*")
                import trafilatura

            md_body = trafilatura.extract(
                raw_html,
                url=fallback_url,
                output_format="markdown",
                include_links=True,
                include_tables=True,
                include_formatting=True,
            )
            if md_body and len(md_body.strip()) >= 60:
                meta = trafilatura.extract_metadata(raw_html, default_url=fallback_url)
                if meta is not None:
                    title = (getattr(meta, "title", None) or "").strip() or title
                    author = (getattr(meta, "author", None) or "").strip() or author
                    published = str(getattr(meta, "date", None) or "")[:19] or published
                    description = (getattr(meta, "description", None) or "").strip() or description
                    canonical = (getattr(meta, "url", None) or "").strip() or canonical
                return {
                    "title": " ".join(title.split()).strip(),
                    "author": " ".join(author.split()).strip(),
                    "published": published,
                    "description": " ".join(description.split()).strip(),
                    "canonical_url": canonical,
                    "language": language,
                    "body_md": md_body.strip(),
                    "extractor": "trafilatura",
                    **source_metadata,
                }
        except Exception:
            pass

    article_len = sum(len(b) for b in parser.article_blocks)
    main_len = sum(len(b) for b in parser.main_blocks)
    if article_len >= 120:
        blocks = parser.article_blocks
    elif main_len >= 120:
        blocks = parser.main_blocks
    else:
        blocks = parser.body_blocks

    deduped: list[str] = []
    for blk in blocks:
        if not deduped or deduped[-1] != blk:
            deduped.append(blk)

    return {
        "title": " ".join(title.split()).strip(),
        "author": " ".join(author.split()).strip(),
        "published": published,
        "description": " ".join(description.split()).strip(),
        "canonical_url": canonical,
        "language": language,
        "body_md": "\n\n".join(deduped).strip(),
        "extractor": "stdlib-html",
        **source_metadata,
    }


def _article_repair_hints(url: str, source_id: str, exc: BaseException | None = None) -> dict[str, Any]:
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    kind = "paper" if urlparse(url).path.lower().endswith(".pdf") else "article"
    category = "paywall_or_js_required" if exc is None else "fetch_failed"
    action = ("Save the accessible PDF locally, then import it." if kind == "paper"
              else "Save the accessible article as Markdown or HTML, then import it.")
    if host == "mp.weixin.qq.com":
        category = "platform_anti_crawl"
        action = "Open the WeChat article in WeChat, then save the visible article as Markdown and import it."
    elif host in _X_HOSTS:
        category = "platform_anti_crawl"
        action = "Open the X/Twitter post or thread and save the visible text as Markdown, then import it."
    elif host == "b23.tv" or host == "bilibili.com" or host.endswith(".bilibili.com"):
        category = "platform_anti_crawl"
        kind = "transcript"
        action = "Open the Bilibili video and export available subtitles as SRT or VTT, then import them."
    hints: dict[str, Any] = {
        "url": url,
        "source_id": source_id,
        "action": action,
        "fallback_command": f"folio import <file> --kind {kind} --source-id {source_id}",
    }
    if category != "fetch_failed":
        hints["failure_category"] = category
    hints = enrich_network_repair_hints(hints, exc, target_url=url)
    hints.setdefault("failure_category", category)
    return hints


def _extract_meta_refresh_target(raw_html: str, current_url: str) -> str | None:
    """Resolve an HTTP(S) target from an HTML meta-refresh redirect stub."""
    parser = _WebArticleHtmlParser()
    parser.feed(raw_html)
    if not parser.refresh_url:
        return None
    target = urljoin(current_url, parser.refresh_url)
    parsed = urlparse(target)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return target


class WebArticleAdapter:
    """Catch-all capture adapter for public HTTP/HTTPS web articles and direct PDF URLs."""

    name = "web-article"

    def matches(self, url: str) -> bool:
        parsed = urlparse(url.strip())
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)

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
    ) -> CapturePayload:
        cleaned_url = url.strip()
        active_url = cleaned_url
        parsed = urlparse(active_url)
        host = (parsed.hostname or "web").lower().removeprefix("www.")
        source_id = web_article_source_id(cleaned_url)
        http_get = fetcher or default_http_get
        visited_urls = {active_url}

        for _hop in range(_MAX_META_REFRESH_HOPS + 1):
            try:
                raw_bytes = http_get(active_url, 30)
            except Exception as exc:
                raise WikiError(
                    ErrorCode.FETCH_FAILED,
                    f"Failed to fetch web URL {active_url}: {exc}",
                    stage="fetch_page",
                    partial_artifacts={"source_id": source_id},
                    repair_hints=_article_repair_hints(active_url, source_id, exc),
                ) from exc

            # Direct web PDF link!
            if raw_bytes.startswith(b"%PDF-"):
                filename = Path(parsed.path).name or f"{source_id}.pdf"
                try:
                    pdf_info = extract_pdf_bytes(raw_bytes, filename_hint=filename)
                except WikiError as exc:
                    exc.partial_artifacts["source_id"] = source_id
                    exc.repair_hints["source_id"] = source_id
                    if exc.repair_hints.get("fallback_command"):
                        exc.repair_hints["fallback_command"] += f" --source-id {source_id}"
                    raise
                title = pdf_info["title"] or Path(filename).stem.replace("-", " ").replace("_", " ").strip() or host
                attachments: list[dict[str, Any]] = []
                if download_media:
                    dest = attachments_dir / "pdfs" / f"{source_id}.pdf"
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(raw_bytes)
                    attachments.append(
                        {
                            "kind": "pdf",
                            "relative_path": f"pdfs/{dest.name}",
                            "url": active_url,
                            "sha256": pdf_info["sha256"],
                            "size_bytes": len(raw_bytes),
                        }
                    )
                evidence_md = render_pdf_evidence_md(
                    source_id=source_id,
                    kind="paper",
                    title=title,
                    canonical_url=active_url,
                    pdf_info=pdf_info,
                    filename=filename,
                )
                return CapturePayload(
                    source_id=source_id,
                    kind="paper",
                    title=title,
                    original_url=cleaned_url,
                    canonical_url=active_url,
                    evidence_md=evidence_md,
                    public_safe=True,
                    source_revision=pdf_info["sha256"][:12],
                    attachments=attachments,
                    warnings=[STDLIB_PDF_WARNING] if pdf_info["extractor"] == "stdlib" else [],
                    metadata={
                        "domain": host,
                        "filename": filename,
                        "page_count": pdf_info["page_count"],
                        "extractor": pdf_info["extractor"],
                        "pdf_sha256": pdf_info["sha256"],
                        **{key: pdf_info[key] for key in ("author", "creation_date") if pdf_info.get(key)},
                    },
                )

            raw_text = raw_bytes.decode("utf-8", errors="replace")
            is_html = not parsed.path.lower().endswith((".md", ".txt")) and bool(_HTML_HINT_RE.search(raw_text[:2000]))
            if not is_html:
                first_heading = next(
                    (line.lstrip("# ").strip() for line in raw_text.splitlines() if line.strip().startswith("# ")),
                    "",
                )
                extracted = {
                    "title": first_heading or Path(parsed.path).stem or host,
                    "author": "",
                    "published": "",
                    "description": "",
                    "canonical_url": active_url,
                    "body_md": raw_text.strip(),
                    "extractor": "plain-text",
                }
            else:
                extracted = extract_web_article_html(raw_text, fallback_url=active_url)

            body_md = str(extracted.get("body_md") or "").strip()
            hints = _article_repair_hints(active_url, source_id)
            if (
                is_html
                and len(body_md) < 40
                and hints["failure_category"] != "platform_anti_crawl"
                and _hop < _MAX_META_REFRESH_HOPS
            ):
                refresh_target = _extract_meta_refresh_target(raw_text, active_url)
                if refresh_target and refresh_target not in visited_urls:
                    visited_urls.add(refresh_target)
                    active_url = refresh_target
                    parsed = urlparse(active_url)
                    host = (parsed.hostname or "web").lower().removeprefix("www.")
                    continue
            break

        # Generic browser shells from unsupported platforms can look like long text pages.
        browser_shell = hints["failure_category"] == "platform_anti_crawl" and extracted["extractor"] != "x-article-html"
        if host == "mp.weixin.qq.com" and re.search(r'\bid=["\']js_content["\']', raw_text):
            browser_shell = False
        if len(body_md) < 40 or browser_shell:
            raise WikiError(
                ErrorCode.FETCH_FAILED,
                f"Could not extract a supported article from {cleaned_url}; the platform may require a browser.",
                stage="extract_article",
                partial_artifacts={"source_id": source_id, "title": extracted.get("title")},
                repair_hints=hints,
            )

        title = extracted.get("title") or host
        canonical_url = extracted.get("canonical_url") or active_url
        md_lines = [
            "---",
            f"source_id: {source_id}",
            "kind: article",
            f"title: {json.dumps(title, ensure_ascii=False)}",
            f"canonical_url: {json.dumps(canonical_url, ensure_ascii=False)}",
            f"domain: {json.dumps(host)}",
            f"extractor: {json.dumps(extracted.get('extractor', 'stdlib-html'))}",
        ]
        if extracted.get("author"):
            md_lines.append(f"author: {json.dumps(extracted['author'], ensure_ascii=False)}")
        if extracted.get("published"):
            md_lines.append(f"published: {json.dumps(extracted['published'])}")
        md_lines.extend(
            [
                "---",
                "",
                f"# {title}",
                "",
                f"- **Canonical URL**: {canonical_url}",
                f"- **Domain**: `{host}`",
            ]
        )
        if extracted.get("author"):
            md_lines.append(f"- **Author**: {extracted['author']}")
        if extracted.get("published"):
            md_lines.append(f"- **Published**: {extracted['published']}")
        md_lines.extend(["", body_md, ""])

        return CapturePayload(
            source_id=source_id,
            kind="article",
            title=title,
            original_url=cleaned_url,
            canonical_url=canonical_url,
            evidence_md="\n".join(md_lines),
            public_safe=True,
            source_revision=sha256_bytes(body_md.encode("utf-8"))[:12],
            metadata={
                "domain": host,
                "language": extracted.get("language"),
                "author": extracted.get("author") or "",
                "published": extracted.get("published") or "",
                "description": extracted.get("description") or "",
                "extractor": extracted.get("extractor") or "stdlib-html",
                **{
                    key: extracted[key]
                    for key in ("publisher", "section", "company", "ticker", "publication_date")
                    if key in extracted
                },
            },
        )
