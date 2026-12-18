"""Content-addressed source capture, manual import, and source registry."""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
from collections.abc import Iterable, Iterator
from contextlib import ExitStack
from http.client import HTTPException
from pathlib import Path
from typing import Any, Callable
from unicodedata import normalize
from urllib.parse import urlsplit

from . import CONTRACT_VERSION
from .adapters import (
    ArxivAdapter,
    BilibiliAdapter,
    CapturePayload,
    HttpFetcher,
    LocalPdfAdapter,
    RssPodcastAdapter,
    SourceAdapter,
    WebArticleAdapter,
    YoutubeAdapter,
    extract_pdf_document,
    extract_web_article_html,
    render_pdf_evidence_md,
)
from .adapters.base import build_safe_http_opener, validate_http_url
from .adapters.pdf import STDLIB_PDF_WARNING
from .adapters.rss_podcast import parse_apple_podcast_url
from .asr import (
    ASRAdapter,
    TranscriptDocument,
    parse_json3,
    parse_transcript_json,
    parse_vtt_or_srt,
    render_transcript_evidence_md,
)
from .earnings import extract_earnings_context
from .errors import ErrorCode, WikiError
from .evidence import source_evidence_path
from .feeds import (
    _episode_public_url,
    episode_display_fields,
    format_duration_display,
    is_short_clip_duration,
)
from .privacy import (
    PRIVACY_SCOPES,
    effective_source_privacy,
    effective_source_privacy_by_id,
    infer_source_privacy_scope,
    read_privacy_config,
)
from .vault import (
    Vault,
    assert_no_plaintext_secrets,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    normalize_language_tag,
    read_preferred_language,
    sha256_bytes,
    utc_now_iso,
)

DEFAULT_ADAPTERS: tuple[SourceAdapter, ...] = (
    ArxivAdapter(),
    YoutubeAdapter(),
    RssPodcastAdapter(),
    LocalPdfAdapter(),
    BilibiliAdapter(),
    WebArticleAdapter(),
)

_COVER_MAX_BYTES = 5 * 1024 * 1024


def _capture_cover(
    vault: Vault, source_id: str, version: str, url: Any, fetcher: HttpFetcher | None,
) -> None:
    if not isinstance(url, str) or not url:
        return
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return
    target = vault.sources_dir / source_id / version / "visuals" / "cover.jpg"
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or parsed.username is not None or not parsed.hostname:
            return
        if vault.checked_path(target).exists():
            return
        if fetcher is None:
            with build_safe_http_opener().open(validate_http_url(url), timeout=8) as response:
                source = response.read(_COVER_MAX_BYTES + 1)
        else:
            source = fetcher(url, 8)
        if len(source) > _COVER_MAX_BYTES:
            return
        if source.startswith(b"\xff\xd8\xff"):
            image_format = "mjpeg"
        elif source.startswith(b"\x89PNG\r\n\x1a\n"):
            image_format = "png_pipe"
        elif source[:4] == b"RIFF" and source[8:12] == b"WEBP":
            image_format = "webp_pipe"
        else:
            return
        result = subprocess.run(
            [ffmpeg, "-nostdin", "-loglevel", "error", "-max_alloc", "67108864",
             "-protocol_whitelist", "pipe", "-f", image_format, "-max_pixels", "16777216",
             "-threads", "1", "-i", "pipe:0", "-map_metadata", "-1", "-frames:v", "1",
             "-vf", r"scale=w=min(800\,iw):h=min(800\,ih):force_original_aspect_ratio=decrease",
             "-threads", "1", "-c:v", "mjpeg", "-f", "image2pipe", "pipe:1"],
            input=source, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=True,
        )
        if result.stdout.startswith(b"\xff\xd8\xff") and result.stdout.endswith(b"\xff\xd9"):
            with vault.write_lock():
                if not vault.checked_path(target).exists():
                    atomic_write_bytes(target, result.stdout)
    except (OSError, ValueError, KeyError, HTTPException, WikiError, subprocess.SubprocessError):
        # Artwork is optional. Capture and evidence remain usable without it.
        return


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:48] or "source"


def _normalize_text(text: str) -> str:
    """Normalize line endings so content SHA-256 is deterministic across platforms."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.endswith("\n"):
        normalized += "\n"
    return normalized


def _registry_path(vault: Vault, source_id: str) -> Path:
    if not source_id or source_id in {".", ".."} or "/" in source_id or "\\" in source_id:
        raise WikiError(ErrorCode.INVALID_INPUT, "Source ID must be a single path component.")
    return vault.checked_path(vault.source_registry_dir / f"{source_id}.json")


def _infer_source_language(text: str) -> str:
    """Identify distinctive scripts and common English prose without guessing from Latin script alone."""
    words = re.findall(r"[^\W\d_]+", text[:12000].lower())
    counts = sum(len(word) for word in words)
    if not counts:
        return "unknown"
    for language, script in (
        ("ja", r"[ぁ-ヿ]"), ("ko", r"[가-힣]"), ("zh", r"[㐀-鿿]"),
        ("ru", r"[а-яё]"), ("ar", r"[؀-ۿ]"),
    ):
        if sum(len(re.findall(script, word)) for word in words) / counts >= 0.15:
            return language
    english = {"the", "and", "of", "is", "to", "in", "that", "for", "with", "this", "are", "you"}
    return "en" if sum(word in english for word in words) >= max(3, len(words) * 0.10) else "unknown"


def _language_context(vault: Vault, source: str) -> dict[str, Any]:
    preferred, configured = read_preferred_language(vault)
    return {
        "source_language": source,
        "preferred_language": preferred,
        "preferred_language_configured": configured,
        "needs_translation": source != "unknown" and source.split("-")[0] != preferred.split("-")[0],
    }


def _capture_context(vault: Vault, payload: CapturePayload, language: str) -> dict[str, Any]:
    transcript = payload.transcript
    declared = (transcript.language if transcript else None, payload.metadata.get("language"), language)
    tags = (normalize_language_tag(value) for value in declared if isinstance(value, str))
    source = next((tag for tag in tags if tag), None)
    if source is None:
        text = (" ".join(segment.text for segment in transcript.segments) if transcript
                else payload.evidence_md.split("\n---\n", 1)[-1])
        source = _infer_source_language(text)
    result = _language_context(vault, source)
    if payload.kind == "transcript":
        duration = payload.metadata.get("duration_seconds")
        if not isinstance(duration, (float, int)) or not math.isfinite(duration) or duration <= 0:
            duration = transcript.duration_seconds if transcript else None
        if duration is None and transcript and payload.metadata.get("imported_filename"):
            duration = transcript.coverage_end_seconds or None
        result.update(duration_seconds=duration, duration_display=format_duration_display(duration),
                      is_short_clip=is_short_clip_duration(duration))
    if earnings_context := extract_earnings_context(
        url=payload.canonical_url or payload.original_url,
        title=payload.title,
        metadata=payload.metadata,
        body=payload.evidence_md,
    ):
        result["earnings_context"] = earnings_context
    return result


def _load_registry(vault: Vault, source_id: str) -> dict[str, Any]:
    reg_path = _registry_path(vault, source_id)
    if reg_path.is_file():
        return json.loads(reg_path.read_text(encoding="utf-8"))
    return {
        "source_id": source_id,
        "versions": [],
    }


def safe_alternate_url(url: object) -> str | None:
    """Validate a display-only, public episode link without resolving DNS."""
    if not isinstance(url, str) or not url or any(
        ch.isspace() or ord(ch) < 32 or ch in "<>\\" for ch in url
    ):
        return None
    return _episode_public_url(url)


def ready_capture(vault: Vault, source_id: str) -> tuple[str, str] | None:
    """Return the version and first capture time of an intact ready source."""
    try:
        record = _load_registry(vault, source_id)
        if not isinstance(record, dict):
            return None
        version = record.get("current_version")
        if record.get("status") != "ready" or not isinstance(version, str):
            return None
        evidence = source_evidence_path(vault, source_id, version)
        if not evidence.is_file() or not vault.checked_path(evidence.with_name("metadata.json")).is_file():
            return None
        times = [
            row["retrieved_at"] for row in record.get("versions", [])
            if isinstance(row, dict) and isinstance(row.get("retrieved_at"), str)
        ]
        return version, min(times, default=str(record.get("last_captured_at") or ""))
    except (OSError, TypeError, ValueError, WikiError):
        return None


def record_alternate_url(vault: Vault, source_id: str, alternate_id: str, url: object) -> bool:
    """Append a safe mirror link to ready evidence metadata while holding the Vault lock."""
    safe = safe_alternate_url(url)
    with vault.write_lock():
        primary = ready_capture(vault, source_id)
        if primary is None or safe is None:
            return False
        if (
            effective_source_privacy_by_id(vault, alternate_id) == "local_only"
            and effective_source_privacy_by_id(vault, source_id) == "public"
        ):
            return False
        path = vault.checked_path(
            source_evidence_path(vault, source_id, primary[0]).with_name("metadata.json")
        )
        metadata = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(metadata, dict):
            return False
        stored = metadata.get("alternate_urls")
        urls = stored if isinstance(stored, list) else []
        if safe not in urls and safe != metadata.get("canonical_url"):
            metadata["alternate_urls"] = [*urls, safe]
            atomic_write_json(path, metadata)
        return True


def _import_history_metadata(
    vault: Vault, source_id: str, registry: dict[str, Any],
) -> Iterator[dict[str, Any] | None]:
    rows = registry.get("versions", [])
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise WikiError(ErrorCode.INVALID_INPUT, "Cannot verify the registered import history.")
    versions = [row.get("version") for row in rows]
    if "current_version" in registry:
        versions.insert(0, registry["current_version"])
    if ((registry.get("status") == "ready" or "current_version" in registry) and not rows) or any(
        not isinstance(version, str) for version in versions
    ):
        yield None
        return
    for version in dict.fromkeys(versions):
        try:
            evidence = source_evidence_path(vault, source_id, version)
            path = vault.checked_path(evidence.with_name("metadata.json"))
            metadata = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, WikiError):
            yield None
            return
        if not isinstance(metadata, dict):
            yield None
            return
        yield metadata


def _has_local_only_import_history(
    vault: Vault, registry: dict[str, Any], history: Iterable[dict[str, Any] | None],
) -> bool:
    config = read_privacy_config(vault)
    if effective_source_privacy(vault, registry, config) == "local_only":
        return True
    for metadata in history:
        if (
            metadata is None
            or not isinstance(metadata.get("public_safe", False), bool)
            or ("privacy_scope" in metadata and metadata["privacy_scope"] not in PRIVACY_SCOPES)
            or effective_source_privacy(vault, {"public_safe": False, **metadata}, config) == "local_only"
        ):
            return True
    return False


def _historical_import_stem(metadata: dict[str, Any] | None) -> str | None:
    details = metadata.get("details") if metadata is not None else None
    filename = details.get("imported_filename") if isinstance(details, dict) else None
    if not isinstance(filename, str) or filename in ("", ".", "..") or any(
        ord(char) < 32 or char in "/\\" for char in filename
    ):
        return None
    return normalize("NFC", Path(filename).stem).lower()


def _local_import_source_id(vault: Vault, stem: str) -> str:
    legacy_id = f"import-{_slugify(stem)}"
    if stem.isascii():
        return legacy_id
    normalized = normalize("NFC", stem).lower()
    normalized_id = f"import-{_slugify(normalized)}"
    digest = sha256_bytes(normalized.encode("utf-8"))[:12]
    source_id = f"{normalized_id}-{digest}"
    if _registry_path(vault, source_id).is_file():
        return source_id
    decomposed_id = f"import-{_slugify(normalize('NFD', normalized))}"
    matching_legacy = []
    for candidate in dict.fromkeys((normalized_id, decomposed_id, legacy_id)):
        if not _registry_path(vault, candidate).is_file():
            continue
        registry = _load_registry(vault, candidate)
        history = list(_import_history_metadata(vault, candidate, registry))
        historical_stems = {_historical_import_stem(metadata) for metadata in history}
        if historical_stems and None not in historical_stems and normalized not in historical_stems:
            continue
        matching_legacy.append((candidate, registry, history))
    # Prefer the stricter history when legacy Unicode forms produced different IDs.
    if len(matching_legacy) > 1:
        for candidate, registry, history in matching_legacy:
            if _has_local_only_import_history(vault, registry, history):
                return candidate
    return matching_legacy[0][0] if matching_legacy else source_id


def _persist_capture_payload(
    vault: Vault,
    payload: CapturePayload,
    *,
    language: str,
    local_only: bool = False,
    preserve_import_privacy: bool = False,
) -> dict[str, Any]:
    """Persist CapturePayload into sources/<source-id>/<version>/ and update registry."""
    evidence_norm = _normalize_text(payload.evidence_md)
    evidence_bytes = evidence_norm.encode("utf-8")
    digest = sha256_bytes(evidence_bytes)
    version = digest[:12]

    version_dir = vault.sources_dir / payload.source_id / version
    registry_path = _registry_path(vault, payload.source_id)
    evidence_path = vault.checked_path(version_dir / "evidence.md")
    metadata_path = vault.checked_path(version_dir / "metadata.json")
    transcript_path = vault.checked_path(version_dir / "transcript.json")

    retrieved_at = utc_now_iso()
    inferred_privacy_scope = infer_source_privacy_scope(explicit_local_only=local_only, public_safe=payload.public_safe, canonical_url=payload.canonical_url, original_url=payload.original_url)
    reused = False

    with vault.write_lock():
        prior_reg = _load_registry(vault, payload.source_id)
        existing_meta_scope = None
        if metadata_path.is_file():
            try:
                existing_meta = json.loads(metadata_path.read_text(encoding="utf-8"))
                if preserve_import_privacy and not isinstance(existing_meta, dict):
                    raise ValueError("Metadata must be an object.")
                existing_meta_scope = existing_meta.get("privacy_scope")
            except (OSError, ValueError) as exc:
                if preserve_import_privacy:
                    raise WikiError(ErrorCode.INVALID_INPUT, "Cannot verify metadata for the existing import version.") from exc
        privacy_scope = "local_only" if local_only or prior_reg.get("privacy_scope") == "local_only" or existing_meta_scope == "local_only" else inferred_privacy_scope
        if (
            preserve_import_privacy and privacy_scope == "public"
            and _has_local_only_import_history(
                vault, prior_reg, _import_history_metadata(vault, payload.source_id, prior_reg),
            )
        ):
            privacy_scope = "local_only"
        import_is_private = preserve_import_privacy and privacy_scope == "local_only"
        public_safe = False if import_is_private else payload.public_safe
        context = _capture_context(vault, payload, language)
        if evidence_path.is_file() and sha256_bytes(evidence_path.read_bytes()) == digest:
            reused = True
        if not reused or not metadata_path.is_file() or (payload.transcript and not transcript_path.is_file()):
            version_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_text(evidence_path, evidence_norm)
            if payload.transcript is not None:
                atomic_write_json(transcript_path, payload.transcript.to_dict())

            meta_doc: dict[str, Any] = {
                "contract_version": CONTRACT_VERSION,
                "source_id": payload.source_id,
                "version": version,
                "kind": payload.kind,
                "title": payload.title,
                "original_url": payload.original_url,
                "canonical_url": payload.canonical_url,
                "retrieved_at": retrieved_at,
                "evidence_path": vault.relpath(evidence_path),
                "sha256": digest,
                "public_safe": public_safe,
                "privacy_scope": privacy_scope,
                "source_revision": payload.source_revision,
                "attachments": payload.attachments,
                "warnings": payload.warnings,
                "details": payload.metadata,
                **context,
            }
            if payload.transcript is not None:
                meta_doc["transcript_path"] = vault.relpath(transcript_path)
                meta_doc["asr_backend"] = payload.transcript.backend
                meta_doc["asr_model"] = payload.transcript.model
            atomic_write_json(metadata_path, meta_doc)
        else:
            meta_doc = json.loads(metadata_path.read_text(encoding="utf-8"))
            stored_earnings = meta_doc.get("earnings_context")
            if isinstance(stored_earnings, dict):
                earnings = context.setdefault("earnings_context", stored_earnings)
                if all(earnings.get(key) == stored_earnings.get(key) for key in ("company", "event_type")):
                    context["earnings_context"] = {**stored_earnings, **earnings}
            details = {**payload.metadata, **meta_doc.get("details", {})}
            refreshed = {**meta_doc, **context, "details": details}
            audio_attachments = {
                item["relative_path"]: item for item in payload.attachments
                if item.get("kind") == "audio" and item.get("relative_path")
            }
            if audio_attachments:
                refreshed["attachments"] = [
                    audio_attachments.pop(item.get("relative_path"), item) for item in meta_doc.get("attachments", [])
                ] + list(audio_attachments.values())
            refreshed["privacy_scope"] = privacy_scope
            if import_is_private:
                refreshed["public_safe"] = False
            if refreshed != meta_doc:
                atomic_write_json(metadata_path, refreshed)

        reg = prior_reg
        reg["source_id"] = payload.source_id
        reg["kind"] = payload.kind
        reg["title"] = payload.title
        reg["original_url"] = payload.original_url
        reg["canonical_url"] = payload.canonical_url
        reg["public_safe"] = public_safe
        reg["privacy_scope"] = privacy_scope
        reg["current_version"] = version
        reg["current_sha256"] = digest
        reg["status"] = "ready"
        reg["last_captured_at"] = retrieved_at
        reg["last_error"] = None

        versions: list[dict[str, Any]] = list(reg.get("versions", []))
        if not any(v.get("version") == version for v in versions):
            entry: dict[str, Any] = {
                "version": version,
                "sha256": digest,
                "retrieved_at": retrieved_at,
                "evidence_path": vault.relpath(evidence_path),
                "metadata_path": vault.relpath(metadata_path),
                "source_revision": payload.source_revision,
            }
            if payload.transcript is not None:
                entry["transcript_path"] = vault.relpath(transcript_path)
            versions.append(entry)
        reg["versions"] = versions
        atomic_write_json(registry_path, reg)

    suggested_digest_dir = vault.library_dir / payload.source_id / version
    return {
        "source_id": payload.source_id,
        "kind": payload.kind,
        "title": payload.title,
        "version": version,
        "sha256": digest,
        "reused": reused,
        "public_safe": public_safe,
        "privacy_scope": reg["privacy_scope"],
        "evidence_path": vault.relpath(evidence_path),
        "metadata_path": vault.relpath(metadata_path),
        "transcript_path": vault.relpath(transcript_path) if transcript_path.is_file() else None,
        "suggested_digest_path": f"library/{payload.source_id}/{version}/digest.md",
        "suggested_digest_dir_abs": str(suggested_digest_dir),
        "warnings": payload.warnings,
        **context,
    }


def _safe_diagnostic_value(value: Any) -> Any:
    if isinstance(value, dict):
        safe_fields = {}
        for key, item in value.items():
            try:
                assert_no_plaintext_secrets({key: None})
            except WikiError:
                continue
            safe_item = _safe_diagnostic_value(item)
            if safe_item is not None or item is None:
                safe_fields[key] = safe_item
        return safe_fields
    if isinstance(value, (list, tuple)):
        safe_items = []
        for item in value:
            safe_item = _safe_diagnostic_value(item)
            if safe_item is not None or item is None:
                safe_items.append(safe_item)
        return safe_items
    try:
        assert_no_plaintext_secrets(value)
    except WikiError:
        return None
    return value


def _partial_failure_diagnostic(exc: WikiError) -> dict[str, Any]:
    message = _safe_diagnostic_value(exc.message)
    return {
        "error_code": exc.error_code,
        "stage": exc.stage,
        "message": message if message is not None else "Diagnostic message redacted.",
        "partial_artifacts": _safe_diagnostic_value(exc.partial_artifacts),
    }


def _record_partial_failure(vault: Vault, url: str, exc: WikiError) -> None:
    """Persist resumable failure diagnostics if a source_id was already determined."""
    source_id = exc.partial_artifacts.get("source_id")
    if not source_id or _safe_diagnostic_value(source_id) is None:
        return
    diagnostic = _partial_failure_diagnostic(exc)
    with vault.write_lock():
        reg = _load_registry(vault, str(source_id))
        reg["source_id"] = str(source_id)
        safe_url = _safe_diagnostic_value(url)
        if safe_url is not None:
            reg["original_url"] = safe_url
        else:
            reg.pop("original_url", None)
        if not reg.get("current_version"):
            reg["status"] = f"partial_{exc.stage or 'failed'}"
        reg["last_attempt_at"] = utc_now_iso()
        reg["last_error"] = diagnostic
        atomic_write_json(_registry_path(vault, str(source_id)), reg)


def capture_url(
    vault: Vault,
    url: str,
    *,
    asr_adapter: ASRAdapter | None = None,
    language: str = "auto",
    download_media: bool = False,
    episode_hint: str | None = None,
    episode_guid: str | None = None,
    arxiv_metadata: dict[str, Any] | None = None,
    adapters: tuple[SourceAdapter, ...] = DEFAULT_ADAPTERS,
    fetcher: HttpFetcher | None = None,
    progress_fn: Callable[[str], None] | None = None,
    local_only: bool = False,
) -> dict[str, Any]:
    """Route a URL through matching source adapter and persist into the Vault."""
    if episode_guid is None:
        selected = next((adapter for adapter in adapters if adapter.matches(url)), None)
    elif urlsplit(url).scheme in {"http", "https"}:
        selected = next((adapter for adapter in adapters if isinstance(adapter, RssPodcastAdapter)), None)
    else:
        selected = None

    if selected is None:
        raise WikiError(
            ErrorCode.ADAPTER_UNSUPPORTED,
            f"No capture adapter matches URL: {url}",
            stage="route",
            repair_hints={
                "supported_adapters": [a.name for a in adapters],
                "fallback_command": "folio import <local-file> --kind <paper|transcript|article>",
            },
        )

    is_bilibili = isinstance(selected, BilibiliAdapter)
    if is_bilibili:
        url = selected.clean_url(url)
    if progress_fn is not None:
        progress_fn(f"[transfolio] [1/3] Routing via {selected.name}: {url}")
        progress_fn("[transfolio] [2/3] Fetching and extracting evidence...")

    selection = {"episode_guid": episode_guid} if episode_guid is not None else {}
    if arxiv_metadata is not None and isinstance(selected, ArxivAdapter):
        selection["arxiv_metadata"] = arxiv_metadata
    if isinstance(selected, RssPodcastAdapter) and parse_apple_podcast_url(url) is not None:
        from .feeds import find_apple_subscription

        subscription = find_apple_subscription(vault, url)
        if subscription and subscription.get("region") is not None:
            selection["apple_region"] = subscription["region"]
    managed_media = type(selected) in (RssPodcastAdapter, YoutubeAdapter)
    with ExitStack() as media_leases:
        if managed_media:
            selection.update(progress_fn=progress_fn, media_leases=media_leases)
        try:
            payload = selected.capture(
                url,
                attachments_dir=vault.attachments_dir,
                asr_adapter=asr_adapter,
                language=language,
                download_media=download_media,
                episode_hint=episode_hint,
                fetcher=fetcher,
                **selection,
            )
        except WikiError as exc:
            if exc.stage == "select_episode" and exc.repair_hints.get("container_kind"):
                from .feeds import (
                    _source_capture_statuses,
                    find_matching_subscription,
                )

                statuses = _source_capture_statuses(vault)
                target_url = str(exc.repair_hints.get("target") or url)
                feed_url = str(exc.repair_hints.get("resolved_feed_url") or "")
                existing_sub = find_matching_subscription(vault, target=target_url, resolved_feed_url=feed_url)
                enriched_eps = []
                for idx, ep in enumerate(exc.repair_hints.get("recent_episodes") or [], start=1):
                    if isinstance(ep, dict):
                        enriched_eps.append(episode_display_fields(ep, idx, statuses.get(ep.get("source_id"), "uncaptured")))
                exc.repair_hints["recent_episodes"] = enriched_eps
                exc.repair_hints["already_subscribed"] = existing_sub is not None
                exc.repair_hints["subscription_id"] = existing_sub["sub_id"] if existing_sub else None
                exc.repair_hints["ask_subscribe"] = existing_sub is None
                exc.repair_hints["subscribe_command"] = f'folio --vault "{vault.root}" feed add "{target_url}"'
            if is_bilibili and exc.stage == "asr":
                partial = exc.partial_artifacts
                duration = partial["duration_seconds"]
                partial.update(
                    duration_display=format_duration_display(duration),
                    is_short_clip=is_short_clip_duration(duration),
                    **_language_context(vault, partial["source_language"]),
                )
            _record_partial_failure(vault, url, exc)
            raise

        cover_url = payload.metadata.pop("_cover_url", None)
        result = _persist_capture_payload(vault, payload, language=language, local_only=local_only)
        if managed_media and payload.transient_audio is not None:
            try:
                payload.transient_audio.unlink(missing_ok=True)
            except OSError:
                result["warnings"].append("Could not remove the temporary ASR audio from the attachment cache.")
    if cover_url and effective_source_privacy(vault, result) == "public":
        _capture_cover(vault, result["source_id"], result["version"], cover_url, fetcher)
    result["adapter"] = selected.name
    if progress_fn is not None:
        status_label = "reused" if result.get("reused") else "new"
        progress_fn(f"[transfolio] [3/3] Saved {result['source_id']}@{result['version']} ({status_label})")

    # Attach non-intrusive subscription discovery hint for multi-episode feeds (Podcast RSS / Xiaoyuzhou show / YouTube channel).
    feed_discovery: dict[str, Any] | None = None
    if selected.name == "rss-podcast" and (not payload.source_id.startswith("xyz-") or payload.metadata.get("show_target")):
        target_feed = str(payload.metadata.get("show_target") or url)
        feed_url = str(payload.metadata.get("show_target") or payload.metadata.get("feed_url") or url)
        feed_discovery = {
            "container_kind": "podcast_rss",
            "name": str(payload.metadata.get("show_title") or payload.title),
            "target": target_feed,
            "resolved_feed_url": feed_url,
        }
    elif selected.name == "youtube" and payload.metadata.get("channel_feed_url"):
        feed_discovery = {
            "container_kind": "youtube_channel",
            "name": str(payload.metadata.get("channel_name") or "YouTube Channel"),
            "target": str(payload.metadata.get("channel_target") or url),
            "resolved_feed_url": str(payload.metadata["channel_feed_url"]),
        }

    if feed_discovery is not None:
        from .feeds import find_matching_subscription

        existing_sub = find_matching_subscription(
            vault,
            target=feed_discovery["target"],
            resolved_feed_url=feed_discovery["resolved_feed_url"],
        )
        feed_discovery["already_subscribed"] = existing_sub is not None
        feed_discovery["subscription_id"] = existing_sub["sub_id"] if existing_sub else None
        feed_discovery["ask_subscribe"] = existing_sub is None
        feed_discovery["subscribe_command"] = f'folio --vault "{vault.root}" feed add "{feed_discovery["target"]}"'
        result["feed_discovery"] = feed_discovery

    return result


def import_local_file(
    vault: Vault,
    input_path: Path,
    *,
    kind: str,
    title: str | None = None,
    source_id: str | None = None,
    original_url: str | None = None,
    language: str = "unknown",
    public_safe: bool = False,
    local_only: bool = False,
    _snapshot: bytes | None = None,
) -> dict[str, Any]:
    """Import an existing local Markdown, text, subtitle, or transcript JSON file into sources/."""
    if not isinstance(public_safe, bool) or not isinstance(local_only, bool):
        raise WikiError(ErrorCode.INVALID_INPUT, "public_safe and local_only must be booleans.")
    if public_safe and local_only:
        raise WikiError(ErrorCode.INVALID_INPUT, "local_only and public_safe cannot both be true.")
    if kind not in ("paper", "transcript", "article"):
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            f"Unsupported import kind: {kind}",
            repair_hints={"allowed_kinds": ["paper", "transcript", "article"]},
        )

    src_path = input_path if _snapshot is not None else input_path.expanduser().resolve()
    if _snapshot is None and not src_path.is_file():
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            f"Input file does not exist: {src_path}",
            repair_hints={"path": str(src_path)},
        )

    suffix = src_path.suffix.lower()
    resolved_source_id = source_id or _local_import_source_id(vault, src_path.stem)
    _registry_path(vault, resolved_source_id)
    previous = _load_registry(vault, resolved_source_id)
    resuming = str(previous.get("status", "")).startswith("partial_")
    resumed_url = previous.get("original_url") if resuming else None
    resolved_url = original_url or resumed_url or src_path.as_uri()
    canonical_url = resolved_url
    transcript: TranscriptDocument | None = None
    extra_metadata: dict[str, Any] = {"imported_filename": src_path.name}
    if resuming:
        partial = (previous.get("last_error") or {}).get("partial_artifacts", {})
        for key in ("duration_seconds", "description", "shownotes", "chapters", "show_title", "episode_title"):
            if key in partial:
                extra_metadata[key] = partial[key]
        if resolved_source_id.startswith("bilibili-"):
            for key in ("video_id", "cid", "page", "part_title", "author", "published", "parts"):
                if key in partial:
                    extra_metadata[key] = partial[key]
            title = title or partial.get("title")
            canonical_url = original_url or partial.get("canonical_url") or resolved_url
    warnings: list[str] = []

    if suffix == ".pdf" and _snapshot is None:
        try:
            pdf_info = extract_pdf_document(src_path)
        except WikiError as exc:
            exc.repair_hints["source_id"] = resolved_source_id
            if exc.repair_hints.get("fallback_command"):
                exc.repair_hints["fallback_command"] += f" --source-id {resolved_source_id}"
            raise
        resolved_title = title or pdf_info["title"] or src_path.stem.replace("-", " ").replace("_", " ").strip()
        evidence_md = render_pdf_evidence_md(
            source_id=resolved_source_id,
            kind=kind,
            title=resolved_title,
            canonical_url=canonical_url,
            pdf_info=pdf_info,
            filename=src_path.name,
        )
        extra_metadata.update(
            {
                "page_count": pdf_info["page_count"],
                "extractor": pdf_info["extractor"],
                "pdf_sha256": pdf_info["sha256"],
            }
        )
        if pdf_info["extractor"] == "stdlib":
            warnings.append(STDLIB_PDF_WARNING)
    else:
        raw_text = _snapshot.decode("utf-8-sig") if _snapshot is not None else src_path.read_text(encoding="utf-8-sig")
        resolved_title = title or src_path.stem.replace("-", " ").replace("_", " ").strip()

        if suffix in (".vtt", ".srt"):
            transcript = parse_vtt_or_srt(raw_text, backend=f"imported-{suffix.lstrip('.')}", language=language)
            kind = "transcript"
        elif suffix == ".json3":
            transcript = parse_json3(raw_text, language=language)
            kind = "transcript"
        elif suffix == ".json" and kind == "transcript":
            transcript = parse_transcript_json(raw_text)
        elif suffix in (".html", ".htm"):
            parsed_html = extract_web_article_html(raw_text, fallback_url=resolved_url)
            resolved_title = title or parsed_html["title"] or resolved_title
            raw_text = parsed_html["body_md"]
            extra_metadata.update(extractor=parsed_html["extractor"], language=parsed_html.get("language"))

        if transcript is not None:
            evidence_md = render_transcript_evidence_md(
                title=resolved_title,
                source_id=resolved_source_id,
                canonical_url=canonical_url,
                transcript=transcript,
                extra_meta={"imported_from": src_path.name},
            )
            warnings = transcript.computed_warnings()
        else:
            stripped = raw_text.lstrip()
            if stripped.startswith("---\n"):
                evidence_md = raw_text
            else:
                evidence_md = "\n".join(
                    [
                        "---",
                        f"source_id: {resolved_source_id}",
                        f"kind: {kind}",
                        f"title: {json.dumps(resolved_title, ensure_ascii=False)}",
                        f"canonical_url: {json.dumps(canonical_url, ensure_ascii=False)}",
                        f"imported_from: {json.dumps(src_path.name, ensure_ascii=False)}",
                        "---",
                        "",
                        f"# {resolved_title}",
                        "",
                        raw_text,
                    ]
                )

    payload = CapturePayload(
        source_id=resolved_source_id,
        kind=kind,
        title=resolved_title,
        original_url=resolved_url,
        canonical_url=canonical_url,
        evidence_md=evidence_md,
        public_safe=public_safe,
        transcript=transcript,
        metadata=extra_metadata,
        warnings=warnings,
    )
    result = _persist_capture_payload(
        vault, payload, language=language, local_only=not public_safe, preserve_import_privacy=True,
    )
    result["adapter"] = "manual-import"
    return result


def read_source_evidence(
    vault: Vault,
    source_id: str,
    *,
    version: str | None = None,
    start_line: int = 1,
    max_lines: int = 200,
) -> dict[str, Any]:
    """Read a bounded, line-numbered window of a registered source's evidence.md (read-only)."""
    if start_line < 1:
        raise WikiError(ErrorCode.INVALID_INPUT, "start_line must be >= 1.")
    if max_lines < 1:
        raise WikiError(ErrorCode.INVALID_INPUT, "max_lines must be >= 1.")

    reg_path = _registry_path(vault, source_id)
    if not reg_path.is_file():
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            f"Unknown source_id: {source_id}",
            repair_hints={"action": "Run `folio sources` to list registered source IDs."},
        )
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    resolved_version = version or reg.get("current_version")
    if not resolved_version:
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            f"Source '{source_id}' has no captured evidence version yet.",
            repair_hints={"status": reg.get("status"), "last_error": reg.get("last_error")},
        )

    evidence_path = source_evidence_path(vault, source_id, str(resolved_version))

    if not evidence_path.is_file():
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            f"Evidence file not found for {source_id} ({resolved_version}).",
            repair_hints={"expected_path": f"sources/{source_id}/{resolved_version}/evidence.md"},
        )

    text = evidence_path.read_text(encoding="utf-8")
    all_lines = text.removesuffix("\n").split("\n") if text else []
    total_lines = len(all_lines)
    capped_limit = min(max_lines, 2000)
    slice_start = start_line - 1
    slice_lines = all_lines[slice_start : slice_start + capped_limit]
    end_line = slice_start + len(slice_lines) if slice_lines else min(start_line - 1, total_lines)
    has_more = (slice_start + len(slice_lines)) < total_lines
    numbered_lines = [f"{idx}: {line}" for idx, line in enumerate(slice_lines, start=start_line)]

    return {
        "source_id": source_id,
        "version": str(resolved_version),
        "kind": reg.get("kind"),
        "title": reg.get("title"),
        "evidence_path": vault.relpath(evidence_path),
        "suggested_digest_path": f"library/{source_id}/{resolved_version}/digest.md",
        "total_lines": total_lines,
        "start_line": start_line,
        "end_line": end_line,
        "has_more": has_more,
        "next_start_line": (end_line + 1) if has_more else None,
        "content": "\n".join(slice_lines),
        "numbered_content": "\n".join(numbered_lines),
    }
