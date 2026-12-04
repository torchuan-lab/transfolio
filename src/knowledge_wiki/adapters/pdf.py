"""Local PDF text extraction and capture adapter (managed `pypdf` library + pure-stdlib fallback)."""

from __future__ import annotations

import json
import re
import tempfile
import zlib
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from ..asr import ASRAdapter
from ..errors import ErrorCode, WikiError
from ..vault import sha256_bytes
from .base import CapturePayload, HttpFetcher

_PDF_TEXT_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.DOTALL)
_PDF_STRING_RE = re.compile(rb"\((?:\\.|[^\\()])*\)")


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:48] or "document"


def resolve_local_pdf_path(target: str) -> Path | None:
    """Return a Path if target is a local .pdf filesystem path or file:// PDF URI."""
    cleaned = target.strip()
    if not cleaned:
        return None
    if cleaned.lower().startswith("file://"):
        parsed = urlparse(cleaned)
        path_str = unquote(parsed.path)
        if path_str.lower().endswith(".pdf"):
            return Path(path_str).expanduser()
        return None
    if "://" in cleaned:
        return None
    if cleaned.lower().endswith(".pdf"):
        return Path(cleaned).expanduser()
    return None


STDLIB_PDF_WARNING = (
    "Extracted via basic stdlib PDF fallback; install project dependencies "
    "(`./install.sh`) for full `pypdf` support."
)


def _encrypted_pdf_error(pdf_path: Path) -> WikiError:
    return WikiError(
        ErrorCode.FETCH_FAILED,
        f"PDF '{pdf_path.name}' is password-encrypted and cannot be extracted.",
        stage="extract_pdf",
        repair_hints={
            "path": str(pdf_path),
            "failure_category": "encrypted_pdf",
            "action": "Save an authorized unlocked copy locally and import it.",
            "fallback_command": "folio import <unlocked.pdf> --kind paper",
        },
    )


def _extract_with_pypdf(pdf_path: Path) -> tuple[list[str], dict[str, str]] | None:
    """Extract per-page text and metadata using the project-managed `pypdf` Python library."""
    try:
        from pypdf import PdfReader
    except ImportError:
        return None

    try:
        reader = PdfReader(str(pdf_path))
        if reader.is_encrypted:
            try:
                decrypted = reader.decrypt("")
            except Exception as exc:
                raise _encrypted_pdf_error(pdf_path) from exc
            if not decrypted:
                raise _encrypted_pdf_error(pdf_path)

        pages = [(page.extract_text() or "").strip() for page in reader.pages]
        meta_obj = reader.metadata
        meta: dict[str, str] = {}
        if meta_obj is not None:
            if getattr(meta_obj, "title", None):
                meta["title"] = str(meta_obj.title).strip()
            if getattr(meta_obj, "author", None):
                meta["author"] = str(meta_obj.author).strip()
            if getattr(meta_obj, "creation_date_raw", None):
                meta["creationdate"] = str(meta_obj.creation_date_raw).strip()
        return pages, meta
    except WikiError:
        raise
    except Exception:
        return None


def _unescape_pdf_literal(raw: bytes) -> str:
    out = bytearray()
    i = 0
    n = len(raw)
    escapes = {ord("n"): b"\n", ord("r"): b"\r", ord("t"): b"\t", ord("b"): b"\b", ord("f"): b"\f"}
    while i < n:
        ch = raw[i]
        if ch == ord("\\") and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in escapes:
                out.extend(escapes[nxt])
                i += 2
                continue
            if nxt in (ord("("), ord(")"), ord("\\")):
                out.append(nxt)
                i += 2
                continue
            if 48 <= nxt <= 55:
                oct_digits = raw[i + 1 : i + 4]
                m = re.match(rb"[0-7]{1,3}", oct_digits)
                if m:
                    out.append(int(m.group(0), 8) & 0xFF)
                    i += 1 + len(m.group(0))
                    continue
        out.append(ch)
        i += 1
    return out.decode("latin-1", errors="ignore")


def _extract_stdlib_fallback(pdf_bytes: bytes) -> list[str]:
    """Minimal pure-stdlib fallback for simple uncompressed/FlateDecode text PDFs."""
    chunks: list[str] = []
    for match in _PDF_TEXT_STREAM_RE.finditer(pdf_bytes):
        stream = match.group(1)
        data = stream
        try:
            data = zlib.decompress(stream)
        except zlib.error:
            pass
        if b"BT" not in data or (b"Tj" not in data and b"TJ" not in data):
            continue
        parts = [_unescape_pdf_literal(m.group(0)[1:-1]) for m in _PDF_STRING_RE.finditer(data)]
        joined = " ".join(" ".join(parts).split()).strip()
        if joined:
            chunks.append(joined)
    return chunks


def extract_pdf_document(
    pdf_path: Path,
    *,
    allow_managed_libs: bool = True,
) -> dict[str, Any]:
    """Extract page-structured text and metadata from a local PDF file."""
    resolved = pdf_path.expanduser().resolve()
    if not resolved.is_file():
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            f"PDF file does not exist: {resolved}",
            stage="read_pdf",
            repair_hints={"path": str(resolved)},
        )
    pdf_bytes = resolved.read_bytes()
    if not pdf_bytes.startswith(b"%PDF-"):
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            f"File is not a valid PDF header: {resolved.name}",
            stage="read_pdf",
            repair_hints={"path": str(resolved)},
        )

    extractor = "stdlib"
    pages: list[str] | None = None
    pdf_meta: dict[str, str] = {}
    if allow_managed_libs:
        pypdf_res = _extract_with_pypdf(resolved)
        if pypdf_res is not None:
            pages, pdf_meta = pypdf_res
            extractor = "pypdf"

    if pages is None and re.search(rb"/Encrypt\s+(?:\d+\s+\d+\s+R\b|<<)", pdf_bytes):
        raise _encrypted_pdf_error(resolved)
    if pages is None or not any(p.strip() for p in pages):
        fallback_pages = _extract_stdlib_fallback(pdf_bytes)
        if fallback_pages:
            pages = fallback_pages
            extractor = "stdlib"

    non_empty_pages = [(idx + 1, p.strip()) for idx, p in enumerate(pages or []) if p.strip()]
    total_chars = sum(len(p) for _, p in non_empty_pages)
    if total_chars < 20:
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            f"No extractable text found in PDF '{resolved.name}' (may be scanned/image-only or encrypted).",
            stage="extract_pdf",
            repair_hints={
                "path": str(resolved),
                "extractor_tried": extractor,
                "failure_category": "scanned_or_empty_pdf",
                "fallback_command": "folio import <ocr.md> --kind paper",
                "action": (
                    "Ensure project dependencies are installed (`./install.sh` installs `pypdf`), "
                    "or OCR/convert the scanned PDF to Markdown and import via `folio import <file.md> --kind paper`."
                ),
            },
        )

    return {
        "pages": non_empty_pages,
        "page_count": len(pages or non_empty_pages),
        "extractor": extractor,
        "title": pdf_meta.get("title") or "",
        "author": pdf_meta.get("author") or "",
        "creation_date": pdf_meta.get("creationdate") or "",
        "sha256": sha256_bytes(pdf_bytes),
        "size_bytes": len(pdf_bytes),
    }


def extract_pdf_bytes(pdf_bytes: bytes, *, filename_hint: str = "document.pdf", allow_managed_libs: bool = True) -> dict[str, Any]:
    """Extract PDF content from in-memory bytes (used for direct web PDF URLs)."""
    with tempfile.TemporaryDirectory(prefix="kw-pdf-") as tmp:
        tmp_path = Path(tmp) / (Path(filename_hint).name or "document.pdf")
        if not tmp_path.name.lower().endswith(".pdf"):
            tmp_path = tmp_path.with_suffix(".pdf")
        tmp_path.write_bytes(pdf_bytes)
        return extract_pdf_document(tmp_path, allow_managed_libs=allow_managed_libs)


def render_pdf_evidence_md(
    *,
    source_id: str,
    kind: str,
    title: str,
    canonical_url: str,
    pdf_info: dict[str, Any],
    filename: str,
) -> str:
    """Render page-numbered Markdown evidence from extracted PDF pages."""
    lines = [
        "---",
        f"source_id: {source_id}",
        f"kind: {kind}",
        f"title: {json.dumps(title, ensure_ascii=False)}",
        f"canonical_url: {json.dumps(canonical_url, ensure_ascii=False)}",
        'source_format: "pdf"',
        f"extractor: {json.dumps(pdf_info['extractor'])}",
        f"page_count: {pdf_info['page_count']}",
        f"pdf_sha256: {json.dumps(pdf_info['sha256'])}",
        f"filename: {json.dumps(filename, ensure_ascii=False)}",
    ]
    if pdf_info.get("author"):
        lines.append(f"author: {json.dumps(pdf_info['author'], ensure_ascii=False)}")
    lines.extend(
        [
            "---",
            "",
            f"# {title}",
            "",
            f"- **Source File**: `{filename}`",
            f"- **Pages**: {pdf_info['page_count']} (extracted via `{pdf_info['extractor']}`)",
        ]
    )
    if pdf_info.get("author"):
        lines.append(f"- **Author**: {pdf_info['author']}")
    lines.append("")
    for page_num, text in pdf_info["pages"]:
        cleaned_paragraphs = [re.sub(r"[ \t]+", " ", para).strip() for para in re.split(r"\n\s*\n", text) if para.strip()]
        lines.append(f"## Page {page_num}")
        lines.append("")
        for para in cleaned_paragraphs:
            lines.append(para)
            lines.append("")
    return "\n".join(lines)


class LocalPdfAdapter:
    """Capture adapter for local PDF paths and file:// PDF URIs."""

    name = "local-pdf"

    def matches(self, url: str) -> bool:
        return resolve_local_pdf_path(url) is not None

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
        pdf_path = resolve_local_pdf_path(url)
        if pdf_path is None:
            raise WikiError(ErrorCode.INVALID_INPUT, f"Not a local PDF path: {url}", stage="route")
        resolved = pdf_path.expanduser().resolve()
        try:
            pdf_info = extract_pdf_document(resolved)
        except WikiError as exc:
            if resolved.is_file():
                source_id = f"pdf-{_slugify(resolved.stem)}-{sha256_bytes(resolved.read_bytes())[:8]}"
                exc.partial_artifacts["source_id"] = source_id
                exc.repair_hints["source_id"] = source_id
                if exc.repair_hints.get("fallback_command"):
                    exc.repair_hints["fallback_command"] += f" --source-id {source_id}"
            raise
        title = pdf_info["title"] or resolved.stem.replace("-", " ").replace("_", " ").strip() or "Untitled PDF"
        source_id = f"pdf-{_slugify(resolved.stem)}-{pdf_info['sha256'][:8]}"
        canonical_url = f"file://{resolved}"

        attachments: list[dict[str, Any]] = []
        if download_media:
            dest = attachments_dir / "pdfs" / f"{source_id}.pdf"
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.is_file():
                dest.write_bytes(resolved.read_bytes())
            attachments.append(
                {
                    "kind": "pdf",
                    "relative_path": f"pdfs/{dest.name}",
                    "url": canonical_url,
                    "sha256": pdf_info["sha256"],
                    "size_bytes": pdf_info["size_bytes"],
                }
            )

        evidence_md = render_pdf_evidence_md(
            source_id=source_id,
            kind="paper",
            title=title,
            canonical_url=canonical_url,
            pdf_info=pdf_info,
            filename=resolved.name,
        )
        warnings: list[str] = []
        if pdf_info["extractor"] == "stdlib":
            warnings.append(STDLIB_PDF_WARNING)

        return CapturePayload(
            source_id=source_id,
            kind="paper",
            title=title,
            original_url=url,
            canonical_url=canonical_url,
            evidence_md=evidence_md,
            public_safe=False,
            source_revision=pdf_info["sha256"][:12],
            attachments=attachments,
            metadata={
                "filename": resolved.name,
                "page_count": pdf_info["page_count"],
                "extractor": pdf_info["extractor"],
                "author": pdf_info["author"],
                "pdf_sha256": pdf_info["sha256"],
            },
            warnings=warnings,
        )
