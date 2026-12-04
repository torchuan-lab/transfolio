"""Source capture adapters."""

from .arxiv import ArxivAdapter
from .base import CapturePayload, HttpFetcher, SourceAdapter
from .bilibili import BilibiliAdapter
from .pdf import LocalPdfAdapter, extract_pdf_document, render_pdf_evidence_md
from .rss_podcast import RssPodcastAdapter
from .web_article import WebArticleAdapter, extract_web_article_html
from .youtube import YoutubeAdapter

__all__ = [
    "ArxivAdapter",
    "BilibiliAdapter",
    "CapturePayload",
    "HttpFetcher",
    "LocalPdfAdapter",
    "RssPodcastAdapter",
    "SourceAdapter",
    "WebArticleAdapter",
    "YoutubeAdapter",
    "extract_pdf_document",
    "extract_web_article_html",
    "render_pdf_evidence_md",
]
