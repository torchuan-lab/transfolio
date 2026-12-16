"""YouTube video & channel capture adapter (pure-stdlib InnerTube + managed `yt_dlp` Python library)."""

from __future__ import annotations

import dataclasses
import html
import json
import math
import re
import xml.etree.ElementTree as ET
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse
from urllib.request import Request

from ..asr import (
    ASRAdapter,
    TranscriptDocument,
    TranscriptSegment,
    parse_json3,
    parse_vtt_or_srt,
    render_transcript_evidence_md,
    transcribe_audio,
)
from ..errors import ErrorCode, WikiError
from ..vault import sha256_file
from .base import (
    CapturePayload,
    HttpFetcher,
    build_safe_http_opener,
    enrich_network_repair_hints,
    lock_audio_cache,
    safe_http_get,
    transcript_repair_hints,
)

_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_INNERTUBE_PLAYER_URL = "https://www.youtube.com/youtubei/v1/player"
_ANDROID_CLIENT_VERSION = "20.10.38"
_ANDROID_USER_AGENT = f"com.google.android.youtube/{_ANDROID_CLIENT_VERSION} (Linux; U; Android 14)"


def extract_youtube_video_id(url: str) -> str | None:
    """Return the 11-character YouTube video ID if URL is a YouTube watch/short/live/youtu.be link."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    host = (parsed.netloc or "").lower().removeprefix("www.").removeprefix("m.")
    if parsed.scheme not in ("http", "https"):
        return None
    if host == "youtu.be":
        cand = parsed.path.strip("/").split("/", 1)[0]
        return cand if _YT_ID_RE.match(cand) else None
    if host in ("youtube.com", "music.youtube.com", "youtube-nocookie.com"):
        qs = parse_qs(parsed.query)
        if "v" in qs and qs["v"] and _YT_ID_RE.match(qs["v"][0]):
            return qs["v"][0]
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] in ("shorts", "live", "embed", "v") and _YT_ID_RE.match(parts[1]):
            return parts[1]
    return None


def default_http_get(url: str, timeout: int = 30, *, user_agent: str | None = None) -> bytes:
    """HTTP GET with explicit User-Agent and timeout."""
    ua = user_agent or (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
    )
    return safe_http_get(url, timeout, headers={
            "User-Agent": ua,
            "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",

        })



def _fetch_innertube_player(video_id: str, *, timeout: int = 20) -> dict[str, Any]:
    """Fetch player metadata & captionTracks directly via YouTube's Android InnerTube API (pure stdlib)."""
    payload = json.dumps(
        {
            "context": {
                "client": {
                    "clientName": "ANDROID",
                    "clientVersion": _ANDROID_CLIENT_VERSION,
                }
            },
            "videoId": video_id,
        }
    ).encode("utf-8")
    req = Request(
        _INNERTUBE_PLAYER_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": _ANDROID_USER_AGENT,
        },
    )

    with build_safe_http_opener(allow_private=False).open(req, timeout=timeout) as resp:

        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    if not isinstance(data, dict):
        raise ValueError("InnerTube returned non-object JSON")
    return data


def _extract_json_object_after(raw_text: str, marker: str) -> dict[str, Any] | None:
    """Extract a balanced JSON object starting after `marker` in HTML/JS."""
    idx = raw_text.find(marker)
    if idx < 0:
        return None
    start = raw_text.find("{", idx + len(marker))
    if start < 0:
        return None
    depth = 0
    in_str = False
    escaped = False
    for pos in range(start, len(raw_text)):
        ch = raw_text[pos]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    data = json.loads(raw_text[start : pos + 1])
                    return data if isinstance(data, dict) else None
                except ValueError:
                    return None
    return None


def _lang_preferences(language: str, original_lang: str | None = None) -> list[str]:
    prefs: list[str] = []
    if language and language.lower() != "auto":
        prefs.append(language.lower())
        if "-" in language:
            prefs.append(language.lower().split("-", 1)[0])
    if original_lang:
        ol = original_lang.lower()
        prefs.append(ol)
        if "-" in ol:
            prefs.append(ol.split("-", 1)[0])
    for fallback in ("en", "zh-hans", "zh-cn", "zh-hant", "zh"):
        if fallback not in prefs:
            prefs.append(fallback)
    return prefs


def _pick_ytdlp_subtitles(
    info: dict[str, Any],
    *,
    language: str,
) -> list[tuple[str, str, str, bool]]:
    """Return prioritized candidate (lang_code, ext, url, is_auto) tuples from yt_dlp info dict."""
    prefs = _lang_preferences(language, info.get("language"))
    fmt_priority = ("json3", "vtt", "srt", "srv3", "ttml")
    candidates: list[tuple[str, str, str, bool]] = []
    seen: set[tuple[str, str, bool]] = set()

    for is_auto, field in ((False, "subtitles"), (True, "automatic_captions")):
        tracks = info.get(field)
        if not isinstance(tracks, dict) or not tracks:
            continue
        lower_keys = {k.lower(): k for k in tracks.keys()}
        ordered_keys: list[str] = []
        for pref in prefs:
            if is_auto:
                orig_key = f"{pref}-orig"
                if orig_key in lower_keys and lower_keys[orig_key] not in ordered_keys:
                    ordered_keys.append(lower_keys[orig_key])
            if pref in lower_keys and lower_keys[pref] not in ordered_keys:
                ordered_keys.append(lower_keys[pref])
            for lk, orig_k in lower_keys.items():
                if lk.startswith(pref + "-") and orig_k not in ordered_keys:
                    ordered_keys.append(orig_k)
        for orig_k in tracks.keys():
            if orig_k not in ordered_keys:
                ordered_keys.append(orig_k)

        for key in ordered_keys[:4]:
            entries = tracks.get(key)
            if not isinstance(entries, list):
                continue
            for fmt in fmt_priority:
                for entry in entries:
                    if isinstance(entry, dict) and entry.get("ext") == fmt and entry.get("url"):
                        sig = (key, fmt, is_auto)
                        if sig not in seen:
                            seen.add(sig)
                            candidates.append((key, fmt, str(entry["url"]), is_auto))
                        break
    return candidates


def _pick_caption_tracks(
    tracks: list[dict[str, Any]],
    *,
    language: str,
    original_lang: str | None = None,
) -> list[dict[str, Any]]:
    """Return ordered captionTracks from player response (manual first, then language-matched ASR)."""
    if not tracks:
        return []
    prefs = _lang_preferences(language, original_lang)
    manual = [t for t in tracks if t.get("kind") != "asr" and t.get("baseUrl")]
    auto = [t for t in tracks if t.get("kind") == "asr" and t.get("baseUrl")]

    ordered: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for pool in (manual, auto):
        for pref in prefs:
            for track in pool:
                lc = str(track.get("languageCode") or "").lower()
                if (lc == pref or lc.startswith(pref + "-")) and track["baseUrl"] not in seen_urls:
                    seen_urls.add(track["baseUrl"])
                    ordered.append(track)
        for track in pool:
            if track["baseUrl"] not in seen_urls:
                seen_urls.add(track["baseUrl"])
                ordered.append(track)
    return ordered


def _add_query_param(url: str, key: str, value: str) -> str:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query, keep_blank_values=True)
    qs[key] = [value]
    return urlunparse(parsed._replace(query=urlencode(qs, doseq=True)))


def parse_youtube_xml_captions(raw_xml: str, *, language: str, duration_seconds: float | None) -> TranscriptDocument:
    """Parse YouTube `<timedtext format='3'>` (`<p t d>`) or legacy `<text start dur>` XML into TranscriptDocument."""
    root = ET.fromstring(raw_xml)
    raw_entries: list[tuple[float, float | None, str]] = []
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1].lower()
        if tag not in ("text", "p"):
            continue
        text = " ".join(html.unescape("".join(elem.itertext())).split()).strip()
        if not text:
            continue
        if "t" in elem.attrib:
            start = float(elem.attrib.get("t", 0)) / 1000.0
            dur = float(elem.attrib["d"]) / 1000.0 if "d" in elem.attrib else None
        elif "start" in elem.attrib:
            start = float(elem.attrib.get("start", 0))
            dur = float(elem.attrib["dur"]) if "dur" in elem.attrib else None
        else:
            continue
        raw_entries.append((start, dur, text))

    segments: list[TranscriptSegment] = []
    for idx, (start, dur, text) in enumerate(raw_entries):
        if dur is not None and dur > 0:
            end = start + dur
        elif idx + 1 < len(raw_entries):
            end = max(start, raw_entries[idx + 1][0])
        elif duration_seconds is not None and duration_seconds >= start:
            end = float(duration_seconds)
        else:
            end = start + 3.0
        segments.append(TranscriptSegment(id=idx + 1, start=start, end=end, text=text))

    return TranscriptDocument(
        backend="youtube-captions-xml",
        model="youtube",
        language=language,
        segments=segments,
        duration_seconds=duration_seconds,
    )


def _parse_subtitle_payload(
    raw_bytes: bytes,
    *,
    ext: str,
    lang: str,
    is_auto: bool,
    duration_seconds: float | None,
) -> TranscriptDocument:
    text = raw_bytes.decode("utf-8", errors="replace")
    stripped = text.lstrip()
    backend = "youtube-auto-captions" if is_auto else "youtube-subtitles"
    if ext == "json3" or stripped.startswith("{"):
        doc = parse_json3(text, language=lang, duration_seconds=duration_seconds)
        return dataclasses.replace(doc, backend=backend)
    if ext in ("vtt", "srt") or "-->" in text:
        return parse_vtt_or_srt(text, backend=backend, language=lang, duration_seconds=duration_seconds)
    if stripped.startswith("<"):
        doc = parse_youtube_xml_captions(text, language=lang, duration_seconds=duration_seconds)
        return dataclasses.replace(doc, backend=backend)
    raise ValueError(f"Unrecognized YouTube subtitle format: {ext}")


def _ytdlp_py_extract_info(canonical_url: str) -> dict[str, Any] | None:
    """Use project-managed `yt_dlp` Python library (no host CLI) to fetch video info."""
    try:
        import yt_dlp
    except ImportError:
        return None
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "ignore_no_formats_error": True,
        "noplaylist": True,
        "extractor_args": {"youtube": {"player_client": ["android", "web"]}},
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(canonical_url, download=False)
        return info if isinstance(info, dict) else None
    except Exception:
        return None


def _existing_youtube_audio(attachments_dir: Path, video_id: str) -> Path | None:
    for path in sorted((attachments_dir / "youtube").glob(f"{video_id}.*")):
        if (path.suffix not in {".part", ".ytdl", ".tmp"} and path.stem == video_id
                and path.is_file() and path.stat().st_size > 0):
            return path
    return None


def _ytdlp_py_download_audio(canonical_url: str, video_id: str, attachments_dir: Path) -> Path:
    """Download best audio via project-managed `yt_dlp` Python library (no host CLI)."""
    try:
        import yt_dlp
    except ImportError as exc:
        raise RuntimeError(
            "Project dependency `yt-dlp` is not installed in the active Python environment; run `./install.sh`."
        ) from exc

    out_dir = attachments_dir / "youtube"
    out_dir.mkdir(parents=True, exist_ok=True)
    if existing := _existing_youtube_audio(attachments_dir, video_id):
        return existing

    last_err: Exception | None = None
    for clients in (["android", "ios", "web"], ["tv", "web"]):
        opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "socket_timeout": 60,
            "format": "bestaudio/best",
            "outtmpl": str(out_dir / f"{video_id}.%(ext)s"),
            "extractor_args": {"youtube": {"player_client": clients}},
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([canonical_url])
            if existing := _existing_youtube_audio(attachments_dir, video_id):
                return existing
        except Exception as exc:
            last_err = exc
    raise RuntimeError(f"yt_dlp audio download failed: {last_err}")


def _player_from_watch_page(watch_html: str) -> dict[str, Any] | None:
    return (_extract_json_object_after(watch_html, "ytInitialPlayerResponse =")
            or _extract_json_object_after(watch_html, '"ytInitialPlayerResponse":'))


def _player_duration(player: dict[str, Any]) -> float | None:
    raw = (player.get("videoDetails") or {}).get("lengthSeconds")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def _player_cover_url(player: dict[str, Any]) -> str | None:
    thumbnail = (player.get("videoDetails") or {}).get("thumbnail")
    images = thumbnail.get("thumbnails") if isinstance(thumbnail, dict) else None
    if not isinstance(images, list):
        return None
    return next(
        (image["url"] for image in reversed(images)
         if isinstance(image, dict) and isinstance(image.get("url"), str) and image["url"]),
        None,
    )


def _watch_chapters(watch_html: str) -> list[dict[str, Any]]:
    data = _extract_json_object_after(watch_html, "ytInitialData =") or {}
    path = ("playerOverlays", "playerOverlayRenderer", "decoratedPlayerBarRenderer",
            "decoratedPlayerBarRenderer", "playerBar")
    for key in path:
        data = data.get(key) or {}
    markers = (data.get("multiMarkersPlayerBarRenderer") or {}).get("markersMap") or []
    tracks = {marker.get("key"): (marker.get("value") or {}).get("chapters") for marker in markers}
    entries = ((data.get("chapteredPlayerBarRenderer") or {}).get("chapters")
               or tracks.get("DESCRIPTION_CHAPTERS") or tracks.get("AUTO_CHAPTERS") or [])
    chapters = []
    for entry in entries:
        chapter = entry.get("chapterRenderer") or {}
        title = (chapter.get("title") or {}).get("simpleText")
        start = chapter.get("timeRangeStartMillis")
        if title and str(start).isdigit():
            chapters.append({"start_time": int(start) / 1000, "title": title})
    return chapters


def _description_chapters(description: str) -> list[dict[str, Any]]:
    chapters: list[dict[str, Any]] = []
    for match in re.finditer(r"^\s*(\d+(?::[0-5]\d){1,2})[ \t]+(.+)$", description, re.MULTILINE):
        timestamp, title = match.groups()
        parts = timestamp.split(":")
        seconds = sum(int(part) * 60**index for index, part in enumerate(reversed(parts)))
        chapters.append({"start_time": seconds, "title": title.strip()})
    return chapters


def _extract_metadata_and_captions_from_player(
    player: dict[str, Any],
    *,
    video_id: str,
    language: str,
    http_get: HttpFetcher,
    prefer_json3: bool = True,
) -> tuple[str, str, str, float | None, TranscriptDocument | None, list[str]]:
    warnings: list[str] = []
    details = player.get("videoDetails") or {}
    title = str(details.get("title") or "").strip()
    channel = str(details.get("author") or "").strip()
    duration_seconds = _player_duration(player)
    micro = (player.get("microformat") or {}).get("playerMicroformatRenderer") or {}
    upload_date = str(micro.get("publishDate") or micro.get("uploadDate") or "")[:10]
    default_lang = str(details.get("defaultAudioLanguage") or "")

    tracks = (((player.get("captions") or {}).get("playerCaptionsTracklistRenderer") or {}).get("captionTracks")) or []
    ordered_tracks = _pick_caption_tracks(tracks, language=language, original_lang=default_lang)

    transcript: TranscriptDocument | None = None
    for track in ordered_tracks[:4]:
        base_url = str(track["baseUrl"])
        track_lang = str(track.get("languageCode") or language or "unknown")
        is_auto = track.get("kind") == "asr"
        urls_to_try = [(_add_query_param(base_url, "fmt", "json3"), "json3"), (base_url, "xml")] if prefer_json3 else [(base_url, "xml"), (_add_query_param(base_url, "fmt", "json3"), "json3")]
        for sub_url, ext in urls_to_try:
            try:
                sub_bytes = http_get(sub_url, 25)
                doc = _parse_subtitle_payload(
                    sub_bytes,
                    ext=ext,
                    lang=track_lang,
                    is_auto=is_auto,
                    duration_seconds=duration_seconds,
                )
                if doc.segments:
                    transcript = doc
                    break
            except Exception as sub_exc:
                # Caption URLs may contain short-lived signatures.
                status = getattr(sub_exc, "code", None)
                reason = f"HTTP {status}" if status else type(sub_exc).__name__
                warnings.append(f"Caption track {track_lang} ({ext}) fetch failed: {reason}")
        if transcript is not None:
            break

    return title, channel, upload_date, duration_seconds, transcript, warnings


class YoutubeAdapter:
    """Capture adapter for YouTube videos, playlists, and channels."""

    name = "youtube"

    def matches(self, url: str) -> bool:
        if extract_youtube_video_id(url) is not None:
            return True
        from ..feeds import is_youtube_channel_or_playlist_url

        return is_youtube_channel_or_playlist_url(url)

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
        progress_fn: Callable[[str], None] | None = None,
        media_leases: ExitStack | None = None,
    ) -> CapturePayload:
        from ..feeds import (
            inspect_youtube_channel,
            is_youtube_channel_or_playlist_url,
        )

        if is_youtube_channel_or_playlist_url(url):
            ch = inspect_youtube_channel(url, limit=15, fetcher=fetcher, include_shorts=bool(episode_hint))
            items = ch["items"]
            if episode_hint:
                hint = episode_hint.strip().lower()
                matched = next(
                    (it for it in items if hint in it["video_id"].lower() or hint in it["title"].lower()),
                    None,
                )
                if matched is None:
                    raise WikiError(
                        ErrorCode.FETCH_FAILED,
                        f"No recent video in channel '{ch['name']}' matched --episode '{episode_hint}'.",
                        stage="select_episode",
                        repair_hints={
                            "container_kind": "youtube_channel",
                            "channel_name": ch["name"],
                            "target": ch["target"],
                            "resolved_feed_url": ch["resolved_feed_url"],
                            "recent_episodes": items[:10],
                            "ask_subscribe": True,
                        },
                    )
                payload = self.capture(
                    matched["url"],
                    attachments_dir=attachments_dir,
                    asr_adapter=asr_adapter,
                    language=language,
                    download_media=download_media,
                    episode_hint=None,
                    fetcher=fetcher,
                    progress_fn=progress_fn,
                    media_leases=media_leases,
                )
                payload.metadata["channel_target"] = ch["target"]
                payload.metadata["channel_feed_url"] = ch["resolved_feed_url"]
                payload.metadata["channel_name"] = ch["name"]
                return payload

            raise WikiError(
                ErrorCode.INVALID_INPUT,
                f"'{ch['name']}' is a YouTube channel/playlist URL, not a single video. Pick an episode to capture and ask whether to subscribe.",
                stage="select_episode",
                repair_hints={
                    "container_kind": "youtube_channel",
                    "channel_name": ch["name"],
                    "target": ch["target"],
                    "resolved_feed_url": ch["resolved_feed_url"],
                    "recent_episodes": items[:10],
                    "ask_subscribe": True,
                    "recommended_actions": [
                        "Show the user an interactive list of recent_episodes and let them pick one or more videos to capture.",
                        "Ask the user whether they want to subscribe and track this YouTube channel via `folio feed add`.",
                        "Or re-run `folio capture <channel-url> --episode \"<title-or-video-id>\"` to capture a specific video directly.",
                    ],
                },
            )

        video_id = extract_youtube_video_id(url)
        if not video_id:
            raise WikiError(ErrorCode.INVALID_INPUT, f"Not a recognized YouTube URL: {url}", stage="route")

        canonical_url = f"https://www.youtube.com/watch?v={video_id}"
        source_id = f"youtube-{video_id}"
        http_get = fetcher or default_http_get
        warnings: list[str] = []

        title = ""
        channel = ""
        upload_date = ""
        duration_seconds: float | None = None
        transcript: TranscriptDocument | None = None

        # Path 1 (Live primary, pure stdlib): YouTube Android InnerTube player API (fast, reliable, avoids web 429).
        innertube_err: Exception | None = None
        player: dict[str, Any] = {}
        description = ""
        chapters: list[dict[str, Any]] = []
        watch_html = ""
        failure_hints = transcript_repair_hints(source_id)
        if fetcher is None:
            try:
                player = _fetch_innertube_player(video_id)
                android_get: HttpFetcher = lambda u, t: default_http_get(u, t, user_agent=_ANDROID_USER_AGENT)
                title, channel, upload_date, duration_seconds, transcript, sub_warns = (
                    _extract_metadata_and_captions_from_player(
                        player,
                        video_id=video_id,
                        language=language,
                        http_get=android_get,
                        prefer_json3=False,
                    )
                )
                warnings.extend(sub_warns)
                description = str((player.get("videoDetails") or {}).get("shortDescription") or "")
            except Exception as exc:
                innertube_err = exc

        # Path 2 (Offline unit tests with injected fetcher OR fallback when InnerTube lacked captions): watch page parser.
        if transcript is None:
            try:
                watch_html = http_get(canonical_url, 30).decode("utf-8", errors="replace")
            except Exception as exc:
                if not title:
                    hints = enrich_network_repair_hints(
                        {**failure_hints, "canonical_url": canonical_url}, exc, target_url=url,
                    )
                    if not hints.get("network_restricted"):
                        hints = enrich_network_repair_hints(hints, innertube_err, target_url=url)
                    if hints.get("http_status") and not hints.get("network_restricted"):
                        hints["failure_category"] = "http_blocked"
                    raise WikiError(
                        ErrorCode.FETCH_FAILED,
                        f"Failed to fetch YouTube watch page for {video_id}: {exc}",
                        stage="fetch_metadata",
                        partial_artifacts={"source_id": source_id, "video_id": video_id},
                        repair_hints=hints,
                    ) from exc
                watch_html = ""

            watch_player = _player_from_watch_page(watch_html)
            if watch_player is not None:
                player = watch_player
                description = str((player.get("videoDetails") or {}).get("shortDescription") or description)
                w_title, w_channel, w_date, w_dur, w_tr, w_warnings = _extract_metadata_and_captions_from_player(
                    player,
                    video_id=video_id,
                    language=language,
                    http_get=http_get,
                    prefer_json3=True,
                )
                title = title or w_title
                channel = channel or w_channel
                upload_date = upload_date or w_date
                duration_seconds = duration_seconds if duration_seconds is not None else w_dur
                transcript = transcript or w_tr
                warnings.extend(w_warnings)
            elif fetcher is not None:
                raise WikiError(
                    ErrorCode.FETCH_FAILED,
                    f"Unable to locate ytInitialPlayerResponse for YouTube video {video_id}.",
                    stage="parse_metadata",
                    partial_artifacts={"source_id": source_id, "video_id": video_id},
                    repair_hints={**failure_hints, "failure_category": "platform_anti_crawl"},
                )

        cover_url = _player_cover_url(player)
        # Path 3 (Managed in-project `yt_dlp` Python library fallback for captions/metadata in live runs).
        if transcript is None and fetcher is None:
            info = _ytdlp_py_extract_info(canonical_url)
            if info is not None:
                cover_url = cover_url or info.get("thumbnail")
                description = description or str(info.get("description") or "")
                chapters = info.get("chapters") or []
                title = title or str(info.get("title") or "").strip()
                channel = channel or str(info.get("channel") or info.get("uploader") or "").strip()
                raw_date = str(info.get("upload_date") or "").strip()
                if not upload_date and len(raw_date) == 8 and raw_date.isdigit():
                    upload_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
                if duration_seconds is None and info.get("duration") is not None:
                    duration_seconds = float(info["duration"])
                for sub_lang, sub_ext, sub_url, is_auto in _pick_ytdlp_subtitles(info, language=language)[:4]:
                    try:
                        sub_bytes = default_http_get(sub_url, 25, user_agent=_ANDROID_USER_AGENT)
                        doc = _parse_subtitle_payload(
                            sub_bytes,
                            ext=sub_ext,
                            lang=sub_lang,
                            is_auto=is_auto,
                            duration_seconds=duration_seconds,
                        )
                        if doc.segments:
                            transcript = doc
                            break
                    except Exception:
                        continue

        if not title:
            title = f"YouTube Video {video_id}"
        chapters = chapters or _description_chapters(description)
        if not watch_html and transcript is not None and not chapters and fetcher is None:
            try:
                watch_html = http_get(canonical_url, 8).decode("utf-8", errors="replace")
            except OSError:
                pass
        chapters = chapters or _watch_chapters(watch_html)
        partial = {
            "source_id": source_id, "video_id": video_id, "title": title, "channel": channel,
            "duration_seconds": duration_seconds, "description": description, "chapters": chapters,
        }

        # Optional audio download & local ASR fallback (via project-managed `yt_dlp` Python library).
        attachments: list[dict[str, Any]] = []
        audio_local_path: Path | None = None
        transient_audio: Path | None = None
        audio_audit: dict[str, Any] = {}
        needs_asr = not (transcript and transcript.segments) and asr_adapter is not None
        if (download_media or needs_asr) and fetcher is None:
            try:
                target_dir = attachments_dir
                if media_leases is not None:
                    cache = lock_audio_cache(attachments_dir, "youtube", source_id, media_leases)
                    audio_local_path = _existing_youtube_audio(attachments_dir, video_id)
                    if audio_local_path is None:
                        cached = _existing_youtube_audio(cache, video_id)
                        if cached is not None and cached.is_symlink():
                            raise OSError("ASR audio cache file is a symlink.")
                        if not download_media:
                            target_dir = cache
                            audio_local_path = cached
                        elif cached is not None:
                            audio_local_path = attachments_dir / "youtube" / cached.name
                            audio_local_path.parent.mkdir(parents=True, exist_ok=True)
                            cached.replace(audio_local_path)
                if audio_local_path is None:
                    audio_local_path = _ytdlp_py_download_audio(canonical_url, video_id, target_dir)
                audio_record = {
                    "kind": "audio",
                    "sha256": sha256_file(audio_local_path), "size_bytes": audio_local_path.stat().st_size,
                }
                if target_dir != attachments_dir and audio_local_path.parent == target_dir / "youtube":
                    transient_audio = audio_local_path
                    audio_audit["asr_input"] = {**audio_record, "retained": False}
                else:
                    attachments.append({**audio_record, "url": canonical_url, "relative_path": f"youtube/{audio_local_path.name}"})
            except WikiError:
                raise
            except Exception as exc:
                if needs_asr:
                    raise WikiError(
                        ErrorCode.FETCH_FAILED,
                        f"Failed to download YouTube audio for ASR: {exc}",
                        stage="download_audio",
                        partial_artifacts=partial,
                        repair_hints=enrich_network_repair_hints({**failure_hints, "canonical_url": canonical_url}, exc, target_url=url),
                    ) from exc
                warnings.append(f"Audio download skipped: {exc}")

        if needs_asr and asr_adapter is not None and audio_local_path is not None:
            try:
                transcript = transcribe_audio(
                    asr_adapter, audio_local_path, language=language, duration_seconds=duration_seconds,
                    progress_fn=progress_fn,
                )
            except WikiError as exc:
                exc.partial_artifacts.update(partial, audio_local_path=str(audio_local_path))
                exc.repair_hints = {**failure_hints, **exc.repair_hints}
                raise

        if transcript is None or not transcript.segments:
            if any("HTTP 429" in warning for warning in warnings):
                failure_hints["caption_failure_category"] = "http_blocked"
            raise WikiError(
                ErrorCode.ASR_UNAVAILABLE,
                f"YouTube video '{title}' ({video_id}) has no usable captions or ASR transcript.",
                stage="transcribe",
                partial_artifacts={**partial, "audio_local_path": str(audio_local_path) if audio_local_path else None},
                repair_hints=failure_hints,
            )

        evidence_md = render_transcript_evidence_md(
            title=title,
            source_id=source_id,
            canonical_url=canonical_url,
            transcript=transcript,
            extra_meta={
                "video_id": video_id,
                "channel": channel,
                "published": upload_date,
            },
        )
        if transcript.backend == "youtube-auto-captions":
            warnings.append("YouTube automatic captions may contain transcription errors.")
        warnings.extend(transcript.computed_warnings())

        return CapturePayload(
            source_id=source_id,
            kind="transcript",
            title=title,
            original_url=url,
            canonical_url=canonical_url,
            evidence_md=evidence_md,
            public_safe=True,
            source_revision=f"{video_id}-{transcript.language}",
            transcript=transcript,
            attachments=attachments,
            metadata={
                "video_id": video_id,
                "channel": channel,
                "published": upload_date,
                "duration_seconds": duration_seconds,
                "asr_backend": transcript.backend,
                "language": transcript.language,
                "description": description,
                "chapters": chapters,
                "_cover_url": cover_url,
                **audio_audit,
            },
            warnings=warnings,
            transient_audio=transient_audio,
        )
