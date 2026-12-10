"""Capture public Bilibili video parts and their timestamped evidence."""

from __future__ import annotations

import gzip
import json
import math
import re
import shlex
import zlib
from datetime import UTC, datetime
from http.client import HTTPException
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import SplitResult, parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from ..asr import (
    ASRAdapter,
    TranscriptDocument,
    TranscriptSegment,
    parse_timestamp,
    parse_vtt_or_srt,
    render_transcript_evidence_md,
)
from ..errors import ErrorCode, WikiError
from ..vault import normalize_language_tag
from .base import (
    CapturePayload,
    HttpFetcher,
    enrich_network_repair_hints,
    transcript_repair_hints,
)

_WATCH = "https://www.bilibili.com/video/"
_API = "https://api.bilibili.com"
_WATCH_HOSTS = {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}
_PUBLIC_DOMAINS = ("bilibili.com", "b23.tv", "bilivideo.com", "bilivideo.cn", "hdslb.com", "biliapi.net", "acgvideo.com")
_VIDEO_PATH = re.compile(r"/video/(BV[a-zA-Z0-9]{10}|av[0-9]+)/?")
_SPACE_PATH = re.compile(r"/([1-9][0-9]{0,19})(?:/(?:upload/)?video)?/?")
_SHORT_PATH = re.compile(r"/[a-zA-Z0-9_-]+/?")
_TIMEOUT = 20
_CHANNEL_PAGE_SIZE = 30
_CHANNEL_MAX_BYTES = 2 * 1024 * 1024
_FAILURE_MESSAGES = {
    "subtitle_unavailable": "Bilibili reported no public subtitle tracks.",
    "subtitle_login_required": "Bilibili requires sign-in for subtitles.",
    "subtitle_fetch_failed": "Bilibili did not provide a usable public subtitle track.",
    "audio_fetch_failed": "Bilibili public audio was unavailable for ASR.",
    "asr_failed": "ASR did not produce a usable Bilibili transcript.",
}
_UNAVAILABLE_CODES = {-404, 62002, 62004}


def _allowed_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        return (
            parsed.scheme == "https" and parsed.username is None and parsed.port in (None, 443)
            and any(host == root or host.endswith("." + root) for root in _PUBLIC_DOMAINS)
        )
    except ValueError:
        return False


class _PublicRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _allowed_url(newurl):
            raise URLError("Unexpected Bilibili redirect destination.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_public(url: str, timeout: int, *, referer: str = "https://www.bilibili.com/"):
    if not _allowed_url(url):
        raise URLError("Unexpected Bilibili request destination.")
    request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": referer})
    return build_opener(_PublicRedirect()).open(request, timeout=timeout)


def _fetch(
    url: str, timeout: int, *, referer: str = "https://www.bilibili.com/",
    max_bytes: int | None = None,
) -> bytes:
    with _open_public(url, timeout, referer=referer) as response:
        raw = response.read() if max_bytes is None else response.read(max_bytes + 1)
    if max_bytes is None:
        return gzip.decompress(raw) if raw.startswith(b"\x1f\x8b") else raw
    if len(raw) <= max_bytes and raw.startswith(b"\x1f\x8b"):
        with gzip.GzipFile(fileobj=BytesIO(raw)) as stream:
            raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError("Bilibili channel response exceeds the discovery size limit.")
    return raw


def _resolve_short_url(url: str) -> str:
    with _open_public(url, _TIMEOUT) as response:
        return response.geturl()


def _url_parts(url: str) -> SplitResult | None:
    try:
        parsed = urlsplit(url.strip())
        if (parsed.scheme in ("http", "https") and parsed.username is None
                and parsed.port in (None, 80, 443)):
            return parsed
    except ValueError:
        pass
    return None


def parse_bilibili_space_url(url: str) -> str | None:
    """Return the member ID for a public Bilibili space URL."""
    parsed = _url_parts(url)
    if parsed is not None and parsed.hostname == "space.bilibili.com":
        if match := _SPACE_PATH.fullmatch(parsed.path):
            return match.group(1)
    return None


def bilibili_feed_item(
    video: Any, title: str, published: str, duration: float | None
) -> dict[str, Any] | None:
    """Normalize an uploaded video to the direct capture ID and URL."""
    if not isinstance(video, str):
        return None
    if not re.fullmatch(r"BV[a-zA-Z0-9]{10}", video):
        parsed = _url_parts(video)
        match = _VIDEO_PATH.fullmatch(parsed.path) if parsed and parsed.hostname in _WATCH_HOSTS else None
        if not match or not match.group(1).startswith("BV"):
            return None
        video = match.group(1)
    return {
        "source_id": _source_id(video, 1),
        "url": _watch_url(video, 1),
        "title": title.strip() or video,
        "published": published,
        "duration_seconds": _number(duration) or None,
    }


def _part_number(parsed: SplitResult) -> int | None:
    values = parse_qs(parsed.query, keep_blank_values=True).get("p")
    if values is None:
        return None
    if len(values) != 1 or not re.fullmatch(r"[1-9][0-9]{0,5}", values[0]):
        raise WikiError(ErrorCode.INVALID_INPUT, "Bilibili part must be a positive integer.", stage="route")
    return int(values[0])


def _watch_url(video_id: str, page: int) -> str:
    return f"{_WATCH}{video_id}/" + (f"?p={page}" if page > 1 else "")


def _source_id(video_id: str, page: int) -> str:
    return f"bilibili-{video_id}" + (f"-p{page}" if page > 1 else "")


class _ResponseError(ValueError):
    def __init__(self, code: int):
        self.code = code
        super().__init__(f"Bilibili returned code {code}.")


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _objects(value: Any) -> list[dict[str, Any]]:
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def _api_data(get: HttpFetcher, path: str, **params: Any) -> dict[str, Any]:
    response = _object(json.loads(get(f"{_API}{path}?{urlencode(params)}", _TIMEOUT)))
    if response.get("code") != 0:
        raise _ResponseError(response.get("code") if isinstance(response.get("code"), int) else -1)
    return _object(response.get("data"))


def inspect_bilibili_channel(
    url: str, *, limit: int, fetcher: HttpFetcher | None = None
) -> dict[str, Any]:
    """Read the uploads collection when it is embedded in the public space page."""
    mid = parse_bilibili_space_url(url)
    if mid is None:
        raise WikiError(ErrorCode.INVALID_INPUT, "Provide a Bilibili space URL.", stage="route")
    target = f"https://space.bilibili.com/{mid}"
    if fetcher is None:
        def get(request_url: str, timeout: int) -> bytes:
            return _fetch(request_url, timeout, referer=target, max_bytes=_CHANNEL_MAX_BYTES)
    else:
        get = fetcher
    try:
        raw = get(f"{target}/upload/video", _TIMEOUT)
        if len(raw) > _CHANNEL_MAX_BYTES:
            raise ValueError("Bilibili channel response exceeds the discovery size limit.")
        page = raw.decode("utf-8", errors="replace")
        state = re.search(r"(?:window\s*\.\s*)?__INITIAL_STATE__\s*=\s*", page)
        if state:
            payload = _object(json.JSONDecoder().raw_decode(page, state.end())[0])
        elif page.lstrip().startswith("{"):
            payload = _object(json.loads(page))
        else:
            payload = {}
        if payload.get("code") == -352:
            raise _ResponseError(-352)
        data = _object(payload.get("data")) or payload
        videos = _object(data.get("list")).get("vlist") if state else None
        if not isinstance(videos, list):
            raise ValueError("Bilibili did not embed a public uploads list.")
    except (OSError, ValueError, EOFError, HTTPException, RecursionError, zlib.error) as exc:
        blocked = (
            isinstance(exc, _ResponseError) and exc.code == -352
            or isinstance(exc, HTTPError) and exc.code == 412
        )
        hints = enrich_network_repair_hints(
            {"failure_category": "blocked_access" if blocked else "channel_discovery_failed",
             "action": "Configure a public RSS fallback with folio feed add --rss-fallback."},
            exc, target_url=target,
        )
        if isinstance(exc, HTTPError) and exc.code == 412:
            hints["http_status"] = 412
        elif isinstance(exc, _ResponseError) and exc.code == -352:
            hints["platform_code"] = -352
        raise WikiError(
            ErrorCode.FETCH_FAILED, "Could not discover public Bilibili uploads.",
            stage="fetch_feed", repair_hints=hints,
        ) from exc
    items: dict[str, dict[str, Any]] = {}
    name = f"Bilibili {mid}"
    for video in _objects(videos):
        if len(items) >= min(limit, _CHANNEL_PAGE_SIZE):
            break
        if video.get("mid") is not None and str(video["mid"]) != mid:
            continue
        raw_duration = video.get("length", video.get("duration"))
        duration = _number(raw_duration)
        if duration is None and isinstance(raw_duration, str) and re.fullmatch(r"\d{1,5}(?::[0-5]\d){1,2}", raw_duration):
            duration = parse_timestamp(raw_duration)
        item = bilibili_feed_item(
            video.get("bvid"), str(video.get("title") or ""),
            _publication_date({"pubdate": video.get("created") or video.get("pubdate")}) or "",
            duration,
        )
        if item:
            items.setdefault(item["source_id"], item)
            name = str(video.get("author") or name)
    return {"kind": "bilibili_channel", "name": name, "target": target,
            "resolved_feed_url": target, "items": list(items.values())}


def _watch_data(get: HttpFetcher, url: str) -> dict[str, Any]:
    html = get(url, _TIMEOUT).decode("utf-8", errors="replace")
    state = re.search(r"(?:window\s*\.\s*)?__INITIAL_STATE__\s*=\s*", html)
    if state is None:
        return {}
    data, _ = json.JSONDecoder().raw_decode(html, state.end())
    return _object(_object(data).get("videoData"))


def _media_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    url = "https:" + value if value.startswith("//") else value
    return url if _allowed_url(url) else None


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (OverflowError, TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _publication_date(video: dict[str, Any]) -> str | None:
    seconds = _number(video.get("pubdate") or video.get("ctime"))
    if seconds is None:
        return None
    try:
        return datetime.fromtimestamp(seconds, UTC).date().isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _chapters(player: dict[str, Any], description: str, page: int) -> list[dict[str, Any]]:
    chapters = []
    for point in _objects(player.get("view_points")):
        start = _number(point.get("from"))
        title = point.get("content")
        if start is not None and isinstance(title, str) and title.strip():
            chapters.append({"start_time": start, "title": title.strip()})
    if not chapters and page == 1:
        for timestamp, title in re.findall(r"^\s*(\d+(?::[0-5]\d){1,2})[ \t]+(.+)$", description, re.MULTILINE):
            chapters.append({"start_time": parse_timestamp(timestamp), "title": title.strip()})
    return chapters


def _track_language(track: dict[str, Any]) -> str:
    return normalize_language_tag(str(track.get("lan") or "").removeprefix("ai-")) or "unknown"


def _parse_subtitle(raw: bytes, language: str, duration: float | None) -> TranscriptDocument:
    text = raw.decode("utf-8-sig").strip()
    backend = "bilibili-subtitles"
    if not text.startswith("{"):
        return parse_vtt_or_srt(text, backend=backend, language=language, duration_seconds=duration)
    segments = []
    for row in _objects(json.loads(text).get("body")):
        start, end = _number(row.get("from")), _number(row.get("to"))
        content = row.get("content")
        if start is not None and end is not None and end >= start and isinstance(content, str) and content.strip():
            segments.append(TranscriptSegment(len(segments) + 1, start, end, content.strip()))
    return TranscriptDocument(backend, "captions", language, segments, duration)


def _is_login_required(exc: BaseException) -> bool:
    return (isinstance(exc, _ResponseError) and exc.code == -101
            or isinstance(exc, HTTPError) and exc.code == 401)


def _read_subtitles(
    get: HttpFetcher, view_tracks: list[dict[str, Any]], player: dict[str, Any],
    language: str, duration: float | None, failure: str,
) -> tuple[TranscriptDocument | None, str]:
    subtitle = _object(player.get("subtitle"))
    if player.get("need_login_subtitle") or subtitle.get("need_login_subtitle"):
        failure = "subtitle_login_required"
    tracks = _objects(subtitle.get("subtitles")) + view_tracks
    preferred_language = normalize_language_tag(language)
    preferred_base = (preferred_language or "").partition("-")[0]

    def track_priority(track: dict[str, Any]) -> tuple[bool, bool, bool]:
        tag = _track_language(track)
        return tag != preferred_language, tag.partition("-")[0] != preferred_base, str(track.get("lan", "")).startswith("ai-")

    for track in sorted(tracks, key=track_priority):
        advertised_url = track.get("subtitle_url")
        if not advertised_url:
            continue
        url = _media_url(advertised_url)
        if url is not None:
            try:
                document = _parse_subtitle(get(url, _TIMEOUT), _track_language(track), duration)
                if document.segments:
                    return document, failure
            except (OSError, ValueError) as exc:
                if _is_login_required(exc):
                    failure = "subtitle_login_required"
        if failure != "subtitle_login_required":
            failure = "subtitle_fetch_failed"
    return None, failure


def _download_audio(
    get: HttpFetcher, target: Path, bvid: str, cid: int, *, fetcher: HttpFetcher | None, referer: str,
) -> None:
    play = _api_data(get, "/x/player/playurl", bvid=bvid, cid=cid, fnval=16)
    tracks = _objects(_object(play.get("dash")).get("audio"))
    for track in tracks:
        url = _media_url(track.get("baseUrl") or track.get("base_url"))
        if url is None:
            continue
        try:
            if fetcher is not None:
                target.write_bytes(fetcher(url, _TIMEOUT))
            else:
                with _open_public(url, _TIMEOUT, referer=referer) as response, target.open("wb") as handle:
                    while chunk := response.read(1024 * 1024):
                        handle.write(chunk)
            if target.stat().st_size > 0:
                return
        except OSError:
            continue
    raise OSError("Bilibili did not provide public DASH audio.")


def _fetch_error(
    url: str, failure: str, partial: dict[str, Any], exc: BaseException | None = None,
) -> WikiError:
    hints = transcript_repair_hints(partial["source_id"]) if partial else {}
    hints.update(
        failure_category=failure,
        action="Open the Bilibili video and import any available SRT or VTT subtitles.",
        retry_command=f"folio capture {shlex.quote(url)}",
    )
    return WikiError(
        ErrorCode.FETCH_FAILED,
        "Could not read public Bilibili video metadata.",
        stage="fetch_metadata",
        partial_artifacts=partial,
        repair_hints=enrich_network_repair_hints(hints, exc, target_url=url),
    )


class BilibiliAdapter:
    """Resolve Bilibili watch links and capture public video transcript evidence."""

    name = "bilibili"

    def matches(self, url: str) -> bool:
        parsed = _url_parts(url)
        if parsed is None:
            return False
        if parsed.hostname == "b23.tv":
            return _SHORT_PATH.fullmatch(parsed.path) is not None
        return parsed.hostname in _WATCH_HOSTS and _VIDEO_PATH.fullmatch(parsed.path) is not None

    def clean_url(self, url: str) -> str:
        parsed = urlsplit(url.strip())
        page = _part_number(parsed)
        query = urlencode({"p": page}) if page is not None else ""
        return parsed._replace(scheme="https", netloc=parsed.hostname, query=query, fragment="").geturl()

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
        if not self.matches(url):
            raise WikiError(ErrorCode.INVALID_INPUT, "Link must resolve to a Bilibili video.", stage="route")
        original_url = self.clean_url(url)
        parsed = urlsplit(original_url)
        page = _part_number(parsed)
        if parsed.hostname == "b23.tv":
            try:
                resolved = _resolve_short_url(parsed._replace(query="").geturl())
                if not _allowed_url(resolved):
                    raise URLError("Unexpected Bilibili short link destination.")
                parsed = urlsplit(resolved)
            except (OSError, ValueError) as exc:
                raise _fetch_error(original_url, "short_link_failed", {}, exc) from exc
            redirected_page = _part_number(parsed)
            page = page or redirected_page
        match = _VIDEO_PATH.fullmatch(parsed.path)
        if parsed.hostname not in _WATCH_HOSTS or match is None:
            raise WikiError(ErrorCode.INVALID_INPUT, "Link must resolve to a Bilibili video.", stage="route")

        page = page or 1
        requested_id = match[1]
        watch_url = _watch_url(requested_id, page)
        params = {"aid": requested_id[2:]} if requested_id.startswith("av") else {"bvid": requested_id}

        def get(target: str, timeout: int) -> bytes:
            return fetcher(target, timeout) if fetcher is not None else _fetch(target, timeout, referer=watch_url)

        api_error = None
        try:
            video = _api_data(get, "/x/web-interface/view", **params)
        except (OSError, ValueError) as exc:
            video = {}
            api_error = exc
        unavailable = isinstance(api_error, _ResponseError) and api_error.code in _UNAVAILABLE_CODES
        if not video.get("title"):
            try:
                video = _watch_data(get, watch_url)
            except (OSError, ValueError) as exc:
                if not unavailable:
                    api_error = exc
        bvid = str(video.get("bvid") or requested_id)
        if not video.get("title") or not re.fullmatch(r"BV[a-zA-Z0-9]{10}", bvid):
            partial = {"source_id": _source_id(requested_id, page), "canonical_url": watch_url}
            failure = "source_unavailable" if unavailable else "platform_anti_crawl"
            raise _fetch_error(watch_url, failure, partial, api_error)

        raw_parts = _objects(video.get("pages")) or [{"page": 1, **video}]
        parts = [
            {
                "page": part.get("page"),
                "cid": part.get("cid"),
                "title": str(part.get("part") or ""),
                "duration_seconds": _number(part.get("duration")) or None,
            }
            for part in raw_parts
        ]
        selected = next((part for part in parts if part["page"] == page), None)
        if selected is None:
            raise WikiError(ErrorCode.INVALID_INPUT, "Requested Bilibili part does not exist.", stage="route")
        cid = selected["cid"] or (video.get("cid") if page == 1 else None)
        canonical_url = _watch_url(bvid, page)
        source_id = _source_id(bvid, page)
        duration = selected["duration_seconds"]
        if duration is None and len(parts) == 1:
            duration = _number(video.get("duration")) or None
        description = str(video.get("desc") or "")
        title = str(video["title"])
        source_language = normalize_language_tag(str(video.get("language") or "")) or normalize_language_tag(language)
        failure = "subtitle_unavailable"
        player = {}
        if isinstance(cid, int) and cid > 0:
            try:
                player = _api_data(get, "/x/player/v2", bvid=bvid, cid=cid)
            except (OSError, ValueError) as exc:
                failure = "subtitle_login_required" if _is_login_required(exc) else "subtitle_fetch_failed"

        details = {
            "video_id": bvid,
            "cid": cid,
            "page": page,
            "part_title": selected["title"],
            "author": str(_object(video.get("owner")).get("name") or ""),
            "published": _publication_date(video),
            "duration_seconds": duration,
            "description": description,
            "parts": parts,
            "chapters": _chapters(player, description, page),
        }
        view_tracks = []
        default_cid = video.get("cid") or (cid if page == 1 else None)
        if cid is not None and cid == default_cid:
            view_tracks = _objects(_object(video.get("subtitle")).get("list"))
        transcript, failure = _read_subtitles(get, view_tracks, player, language, duration, failure)
        warnings = []
        subtitle_failure = failure
        asr_error = None
        if transcript is None and asr_adapter is not None and isinstance(cid, int) and cid > 0:
            with TemporaryDirectory(prefix="folio-bilibili-") as temp:
                target = Path(temp) / "audio.m4a"
                try:
                    _download_audio(get, target, bvid, cid, fetcher=fetcher, referer=canonical_url)
                except (OSError, ValueError) as exc:
                    failure = "audio_fetch_failed"
                    asr_error = exc
                else:
                    try:
                        transcript = asr_adapter.transcribe(target, language=language, duration_seconds=duration)
                    except (WikiError, OSError, ValueError) as exc:
                        asr_error = exc
                    failure = "asr_failed"
            warnings.append(_FAILURE_MESSAGES[subtitle_failure])

        if transcript is None or not transcript.segments:
            hints = transcript_repair_hints(source_id)
            hints.update(failure_category=failure, retry_command=f"folio capture {shlex.quote(canonical_url)} --asr auto")
            if warnings:
                hints["subtitle_failure_category"] = subtitle_failure
            error_code = asr_error.error_code if isinstance(asr_error, WikiError) else (
                ErrorCode.ASR_FAILED if failure == "asr_failed" else ErrorCode.ASR_UNAVAILABLE
            )
            raise WikiError(
                error_code, _FAILURE_MESSAGES[failure], repair_hints=hints, stage="asr",
                partial_artifacts={
                    **details, "source_id": source_id, "title": title, "canonical_url": canonical_url,
                    "source_language": source_language or "unknown", "failure_category": failure,
                },
            ) from asr_error

        if download_media:
            warnings.append("Bilibili capture saves transcript evidence and metadata. ASR audio is temporary.")
        if source_language:
            details["language"] = source_language
        details["_cover_url"] = _media_url(video.get("pic"))
        evidence = render_transcript_evidence_md(
            title=title, source_id=source_id, canonical_url=canonical_url, transcript=transcript,
            extra_meta={"video_id": bvid, "page": page, "author": details["author"], "published": details["published"]},
        )
        return CapturePayload(
            source_id, "transcript", title, original_url, canonical_url, evidence,
            source_revision=f"{bvid}-{cid}", transcript=transcript, metadata=details,
            warnings=warnings + transcript.computed_warnings(),
        )
