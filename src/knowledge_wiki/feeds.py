"""Subscriptions and discovery for YouTube, podcasts, investor relations, and research topics."""

from __future__ import annotations

import html
import ipaddress
import json
import math
import random
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from difflib import SequenceMatcher
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlparse, urlunsplit

from .adapters.base import (
    HttpFetcher,
    build_safe_http_opener,
    enrich_network_repair_hints,
    safe_http_get,
    validate_http_url,
)
from .adapters.bilibili import (
    bilibili_feed_item,
    inspect_bilibili_channel,
    parse_bilibili_space_url,
)
from .adapters.rss_podcast import (
    _discover_rss_link,
    _parse_rss_episodes,
    lookup_apple_podcast,
    parse_apple_lookup_episodes,
    parse_apple_podcast_url,
    parse_apple_storefront,
    parse_xiaoyuzhou_podcast_show,
    parse_xiaoyuzhou_podcast_url,
    parse_xiaoyuzhou_url,
    xiaoyuzhou_show_repair_hints,
)
from .adapters.web_article import web_article_source_id
from .adapters.youtube import (
    _player_duration,
    _player_from_watch_page,
    extract_youtube_video_id,
)
from .earnings import extract_earnings_context, normalize_published_date
from .errors import ErrorCode, WikiError
from .evidence import validate_topic_id
from .vault import Vault, atomic_write_json, sha256_bytes, utc_now_iso

_YT_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{20,}$")
_YT_CHANNEL_HTML_ID_RE = re.compile(
    r'(?:"(?:channelId|externalId)"\s*:\s*"(?P<cid>UC[A-Za-z0-9_-]{20,})"|feeds/videos\.xml\?channel_id=(?P<cid2>UC[A-Za-z0-9_-]{20,}))'
)
_YT_ATOM_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}
_ARXIV_RESULT_RE = re.compile(r'<li class="arxiv-result">(.*?)</li>', re.DOTALL)
_ARXIV_ABS_LINK_RE = re.compile(r'href="https?://arxiv\.org/abs/(?P<id>(?:\d{4}\.\d{4,5}|[a-z\-]+/\d{7})(?:v\d+)?)"', re.IGNORECASE)
_ARXIV_TITLE_RE = re.compile(r'<p class="title[^"]*">(.*?)</p>', re.DOTALL)
_ARXIV_ABSTRACT_FULL_RE = re.compile(r'<span class="abstract-full[^"]*"[^>]*>(.*?)</span>', re.DOTALL)
_ARXIV_AUTHORS_RE = re.compile(r'<p class="authors[^"]*"[^>]*>(.*?)</p>', re.DOTALL)
_ARXIV_AUTHOR_LINK_RE = re.compile(r'<a\b[^>]*>(.*?)</a>', re.DOTALL)
_ARXIV_TAG_RE = re.compile(r'<span class="tag is-small[^"]*"[^>]*>(.*?)</span>', re.DOTALL)
_ARXIV_SUBMITTED_RE = re.compile(r'Submitted</span>\s*([^;<]+)', re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_IR_FEED_RE = re.compile(
    r"\b(?:investors?|newsroom|press[\s_-]+releases?|sec[\s_-]+filings?|"
    r"businesswire|globenewswire|q4cdn|q4inc|q4web)\b|[/.]ir[/.]",
    re.IGNORECASE,
)
VALID_SUBSCRIPTION_MODES = ("notify", "capture", "skim", "digest")
DEFAULT_MIN_DURATION_SECONDS = 300
YOUTUBE_SHORT_MAX_SECONDS = 180
DEFAULT_BACKFILL_LIMIT = 10
_VIDEO_KINDS = {"youtube_channel", "bilibili_channel"}
_SHOW_GROUP_KINDS = _VIDEO_KINDS | {"podcast_rss"}
_SHOW_GROUP_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_EPISODE_ORDINAL = re.compile(
    r"^(?:(?:episode|ep)\s*\.?\s*#?\s*(\d+)\s*(?:[.:、|–—-]\s*|\s+)"
    r"|#?(\d+)\s*[.:、|–—-]\s*|第\s*(\d+)\s*[期集]\s*[.:、|–—-]?\s*)"
)
_MEDIA_EDITION = re.compile(
    r"^\s*[【\[(](?:完整版|完整视频|视频版|音频版|full episode)[】\])]\s*"
    r"|\s*[【\[(](?:完整版|完整视频|视频版|音频版|full episode)[】\])]\s*$"
)
_SHOW_PLATFORM = re.compile(
    r"(?:\s*(?:[-|:·]\s*)?(?:的\s*)?"
    r"(?:bilibili\s*空间|哔哩哔哩|youtube\s*channel|official\s*channel|podcast|播客|官方频道))+$"
)
_LINK_IN_TEXT = re.compile(r"https?://[^\s<>\"'\[\](){}\u3000\uff0c\u3002\uff1b]+", re.I)
_BILIBILI_RSS_MAX_BYTES = 2 * 1024 * 1024
_RSS_CREDENTIAL_KEY = re.compile(
    r"(?:^|[_-])(?:api[_-]?key|(?:access|auth|oauth)[_-]?token|client[_-]?secret|"
    r"authorization|key|token|secret|password|credential|signature|auth|cookie)(?:$|[_-])",
    re.I,
)


def _storefront(region: str) -> str:
    if not isinstance(region, str) or not re.fullmatch(r"[A-Za-z]{2}", region.strip()):
        raise WikiError(ErrorCode.INVALID_INPUT, "Apple Podcasts region must be a two-letter country code.")
    return region.strip().lower()


def _public_rss_option(url: str) -> str:
    if isinstance(url, str):
        try:
            normalized = url.strip()
            parsed = urlparse(normalized)
            host = (parsed.hostname or "").rstrip(".")
            try:
                address = ipaddress.ip_address(host)
            except ValueError:
                address = None
            if (parsed.scheme in {"http", "https"} and host and parsed.username is None
                    and not any(char.isspace() or ord(char) < 32 for char in normalized)
                    and parsed.port != 0 and not parsed.fragment
                    and host != "localhost" and not host.endswith(".localhost")
                    and (address is None or address.is_global and not address.is_multicast)
                    and not any(_RSS_CREDENTIAL_KEY.search(key) for key in parse_qs(parsed.query, keep_blank_values=True))):
                return normalized
        except ValueError:
            pass
    raise WikiError(ErrorCode.INVALID_INPUT, "Bilibili RSS fallback must be a public HTTP(S) URL without credentials.")


def _show_group(group: str, kind: str | None = None) -> str:
    if kind is not None and kind not in _SHOW_GROUP_KINDS:
        raise WikiError(ErrorCode.INVALID_INPUT, "--show-group applies to video channels and podcasts.")
    if not isinstance(group, str) or len(group) > 80 or not _SHOW_GROUP_ID.fullmatch(group):
        raise WikiError(ErrorCode.INVALID_INPUT, "Show group IDs must be lowercase kebab-case.")
    return group


def _show_name(value: str) -> str:
    name = _SHOW_PLATFORM.sub("", unicodedata.normalize("NFKC", value).strip().casefold())
    # Some Chinese show names include the host's romanized name before a divider.
    name = re.sub(r"(?<=[\u3400-\u9fff])[a-zà-ž]+\s*[|·]\s*(?=[\u3400-\u9fff])", "", name)
    return "".join(char for char in name if char.isalnum())


def _episode_title(value: str) -> tuple[str, int | None]:
    title = _MEDIA_EDITION.sub("", unicodedata.normalize("NFKC", value[:512]).strip().casefold())
    ordinal = None
    if prefix := _EPISODE_ORDINAL.match(title):
        ordinal = int(prefix[1] or prefix[2] or prefix[3])
        title = _MEDIA_EDITION.sub("", title[prefix.end():])
    return "".join(char for char in title if char.isalnum()), ordinal


def _episode_public_url(value: object) -> str | None:
    """Normalize public permalinks to stable episode URLs without tracking parameters."""
    if not isinstance(value, str) or any(char.isspace() or ord(char) < 32 for char in value):
        return None
    try:
        url = urlparse(value)
        host = (url.hostname or "").rstrip(".")
        if (
            url.scheme not in {"https", "http"} or not host
            or url.username is not None or url.port not in (None, 443 if url.scheme == "https" else 80)
        ):
            return None
        query = parse_qs(url.query, keep_blank_values=True)
    except ValueError:
        return None
    if video := extract_youtube_video_id(value):
        return f"https://www.youtube.com/watch?v={video}" if len(set(query.get("v", []))) <= 1 else None
    if host in {"bilibili.com", "www.bilibili.com", "m.bilibili.com"} and query.get("p", ["1"]) == ["1"]:
        if item := bilibili_feed_item(value, "", "", None):
            return item["url"]
    if apple := parse_apple_podcast_url(value):
        return f"https://podcasts.apple.com/podcast/id{apple[0]}?i={apple[1]}" if apple[1] else None
    if (
        not url.path.strip("/") or host.endswith((".localhost", ".local")) or "." not in host
        or any(not key.startswith(("utm_", "mtm_")) and key not in {"fbclid", "gclid"} for key in query)
    ):
        return None
    try:
        address = ipaddress.ip_address(host)
        if not address.is_global or address.is_multicast:
            return None
    except ValueError:
        pass
    return urlunsplit((url.scheme, host, url.path, "", ""))


def _episode_peer_urls(description: str) -> list[str]:
    return list(dict.fromkeys(
        url for raw in _LINK_IN_TEXT.findall(html.unescape(description[:16384]))
        if (url := _episode_public_url(raw.rstrip(".,;!，。；！"))) is not None
    ))[:20]


def same_show_episode(video: dict[str, Any], audio: dict[str, Any]) -> bool:
    """Match video and podcast items within a user-associated show group."""
    dates = [normalize_published_date(str(item.get("published") or "")) for item in (video, audio)]
    if not all(dates) or abs((date.fromisoformat(dates[0]) - date.fromisoformat(dates[1])).days) > 7:
        return False
    durations = [item.get("duration_seconds") for item in (video, audio)]
    if all(type(duration) in (int, float) and math.isfinite(duration) and duration > 0 for duration in durations):
        if min(durations) / max(durations) < 0.70:
            return False
    video_title, video_ordinal = _episode_title(str(video.get("title") or ""))
    audio_title, audio_ordinal = _episode_title(str(audio.get("title") or ""))
    ordinal_conflict = (
        video_ordinal is not None and audio_ordinal is not None and video_ordinal != audio_ordinal
    )
    if (
        not ordinal_conflict and video_title and audio_title
        and SequenceMatcher(None, video_title, audio_title, autojunk=False).ratio() >= 0.75
    ):
        return True
    targets = [
        _episode_public_url(video.get("episode_url") or video.get("url")),
        _episode_public_url(audio.get("episode_url") or audio.get("guid")),
    ]
    for item, target in zip((audio, video), targets, strict=True):
        if not target:
            continue
        links = item.get("peer_urls") or _episode_peer_urls(str(item.get("description") or ""))
        if any((url := _episode_public_url(link)) and url.rstrip("/") == target.rstrip("/") for link in links):
            return True
    return False


def normalize_subscription_policy(sub: dict[str, Any]) -> dict[str, Any]:
    """Return a validated copy with safe defaults for legacy records."""
    result = dict(sub)
    result.setdefault("mode", "notify")
    if result["mode"] not in VALID_SUBSCRIPTION_MODES:
        raise WikiError(
            ErrorCode.INVALID_INPUT, f"Invalid subscription mode: {result['mode']}"
        )
    result.setdefault("pre_triage_before_asr", result["mode"] in {"skim", "digest"})
    if not isinstance(result["pre_triage_before_asr"], bool):
        raise WikiError(ErrorCode.INVALID_INPUT, "pre_triage_before_asr must be a boolean")
    result.setdefault("backfill_limit", DEFAULT_BACKFILL_LIMIT)
    if (
        isinstance(result["backfill_limit"], bool)
        or not isinstance(result["backfill_limit"], int)
        or result["backfill_limit"] < 0
    ):
        raise WikiError(
            ErrorCode.INVALID_INPUT, "backfill_limit must be a non-negative integer"
        )
    if "auto_since" not in result:
        result["auto_since"] = str(result.get("created_at") or "")[:10] or None
    since = result["auto_since"]
    if since is not None:
        try:
            if (
                not isinstance(since, str)
                or date.fromisoformat(since).isoformat() != since
            ):
                raise ValueError
        except ValueError as exc:
            raise WikiError(
                ErrorCode.INVALID_INPUT, f"Invalid auto_since date: {since}"
            ) from exc
    result.setdefault(
        "min_duration_seconds",
        0 if result.get("kind") in {"research_topic", "ir_rss"} else DEFAULT_MIN_DURATION_SECONDS,
    )
    duration = result["min_duration_seconds"]
    if isinstance(duration, bool) or not isinstance(duration, int) or duration < 0:
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            "min_duration_seconds must be a non-negative integer",
        )
    keywords = result.get("exclude_keywords", [])
    if not isinstance(keywords, list) or any(
        not isinstance(value, str) for value in keywords
    ):
        raise WikiError(
            ErrorCode.INVALID_INPUT, "exclude_keywords must be a list of strings"
        )
    result["exclude_keywords"] = [value.strip() for value in keywords if value.strip()]
    if result.get("region") is not None:
        if result.get("kind") != "podcast_rss" or not parse_apple_podcast_url(str(result.get("target") or "")):
            raise WikiError(ErrorCode.INVALID_INPUT, "--region applies to Apple Podcasts subscriptions.")
        result["region"] = _storefront(result["region"])
    if result.get("rss_fallback") is not None:
        if result.get("kind") != "bilibili_channel":
            raise WikiError(ErrorCode.INVALID_INPUT, "--rss-fallback applies to Bilibili channel subscriptions.")
        result["rss_fallback"] = _public_rss_option(result["rss_fallback"])
    if result.get("canonical_show_group") is not None:
        result["canonical_show_group"] = _show_group(result["canonical_show_group"], result.get("kind") or "")
    return result


def _slugify(value: str, *, max_len: int = 36) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:max_len] or "feed"


def _strip_tags(raw: str) -> str:
    return " ".join(html.unescape(_HTML_TAG_RE.sub(" ", raw)).split()).strip()


def default_http_get(url: str, timeout: int = 25) -> bytes:
    """HTTP GET with explicit User-Agent and timeout."""
    return safe_http_get(url, timeout, headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",

        })



def parse_youtube_container_url(url: str) -> dict[str, str] | None:
    """Return channel/playlist descriptor if URL is a YouTube channel or playlist (not a single video)."""
    cleaned = url.strip()
    if extract_youtube_video_id(cleaned) is not None:
        return None
    parsed = urlparse(cleaned)
    host = (parsed.netloc or "").lower().removeprefix("www.").removeprefix("m.")
    if parsed.scheme not in ("http", "https") or host not in ("youtube.com", "music.youtube.com"):
        return None

    qs = parse_qs(parsed.query)
    parts = [p for p in parsed.path.split("/") if p]
    if parts and parts[0] == "playlist" and qs.get("list"):
        return {"subtype": "playlist", "playlist_id": qs["list"][0], "url": cleaned}
    if len(parts) >= 2 and parts[0] == "channel" and _YT_CHANNEL_ID_RE.match(parts[1]):
        return {"subtype": "channel", "channel_id": parts[1], "url": cleaned}
    if parts and parts[0].startswith("@") and len(parts[0]) > 1:
        return {"subtype": "handle", "handle": parts[0], "url": cleaned}
    if len(parts) >= 2 and parts[0] in ("c", "user"):
        return {"subtype": parts[0], "handle": parts[1], "url": cleaned}
    return None


def is_youtube_channel_or_playlist_url(url: str) -> bool:
    return parse_youtube_container_url(url) is not None


def _is_youtube_short_item(item: dict[str, Any]) -> bool:
    """Return True for YouTube Shorts (/shorts/ URLs) or short clips up to 3 minutes."""
    if item.get("is_youtube_short"):
        return True
    duration = item.get("duration_seconds")
    return isinstance(duration, (int, float)) and 0 < duration <= YOUTUBE_SHORT_MAX_SECONDS


def _parse_youtube_atom_feed(
    xml_bytes: bytes,
    *,
    limit: int | None = 15,
    prefer_author_name: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    root = ET.fromstring(xml_bytes)
    feed_title = (root.findtext("atom:title", "", _YT_ATOM_NS) or "").strip()
    channel_name = feed_title or "YouTube Channel"
    if prefer_author_name:
        author_name = (
            root.findtext("atom:entry/atom:author/atom:name", "", _YT_ATOM_NS)
            or root.findtext("atom:author/atom:name", "", _YT_ATOM_NS)
            or ""
        ).strip()
        if author_name:
            channel_name = author_name
    items: list[dict[str, Any]] = []
    for entry in root.findall("atom:entry", _YT_ATOM_NS):
        video_id = (entry.findtext("yt:videoId", "", _YT_ATOM_NS) or "").strip()
        if not video_id:
            entry_id = (entry.findtext("atom:id", "", _YT_ATOM_NS) or "").strip()
            if entry_id.startswith("yt:video:"):
                video_id = entry_id.split("yt:video:", 1)[1]
        if not video_id:
            continue
        title = " ".join((entry.findtext("atom:title", "", _YT_ATOM_NS) or "").split()).strip() or f"Video {video_id}"
        published = (entry.findtext("atom:published", "", _YT_ATOM_NS) or "")[:10]
        is_short = False
        for link_el in entry.findall("atom:link", _YT_ATOM_NS):
            href = str(link_el.attrib.get("href") or "").strip().lower()
            if "/shorts/" in href:
                is_short = True
                break
        item: dict[str, Any] = {
            "source_id": f"youtube-{video_id}",
            "video_id": video_id,
            "title": title,
            "url": f"https://www.youtube.com/watch?v={video_id}",
            "published": published,
            "duration_seconds": None,
        }
        if is_short:
            item["is_youtube_short"] = True
        items.append(item)
        if links := _episode_peer_urls(entry.findtext("media:group/media:description", "", _YT_ATOM_NS)):
            items[-1]["peer_urls"] = links
        if limit is not None and len(items) >= limit:
            break
    return channel_name, items


def _fill_youtube_durations(items: list[dict[str, Any]], http_get: HttpFetcher, *, live: bool) -> None:
    def fill_metadata(item: dict[str, Any]) -> None:
        try:
            page = http_get(item["url"], 5).decode("utf-8", errors="replace")
            player = _player_from_watch_page(page) or {}
            item["duration_seconds"] = _player_duration(player)
            tracks = ((player.get("captions") or {}).get("playerCaptionsTracklistRenderer") or {}).get("captionTracks") or []
            if any(isinstance(track, dict) and track.get("baseUrl") for track in tracks):
                item["has_native_subtitles"] = True
            description = str((player.get("videoDetails") or {}).get("shortDescription") or "")
            if links := _episode_peer_urls(description):
                item["peer_urls"] = list(dict.fromkeys([*item.get("peer_urls", []), *links]))[:20]
        except Exception:
            # Discovery can still render an item when watch-page metadata is unavailable.
            pass

    missing = [item for item in items if item.get("duration_seconds") is None]
    if live and missing:
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(fill_metadata, missing))
    else:
        for item in missing:
            fill_metadata(item)


def _ytdlp_flat_playlist(
    url: str,
    *,
    limit: int,
    include_shorts: bool = False,
) -> tuple[str, str | None, list[dict[str, Any]], int] | None:
    """Fallback channel/playlist listing via project-managed `yt_dlp` Python library (no host CLI)."""
    try:
        import yt_dlp
    except ImportError:
        return None
    target_url = url.strip()
    parsed = urlparse(target_url)
    path_parts = [p for p in parsed.path.split("/") if p]
    is_channel_root = (
        bool(path_parts)
        and path_parts[0] != "playlist"
        and path_parts[-1].lower() not in {"videos", "shorts", "streams", "live", "featured", "podcasts"}
    )
    if is_channel_root and not include_shorts:
        # Request the Videos tab directly so yt-dlp returns videos instead of channel tab entries (Videos/Live/Shorts).
        target_url = f"{parsed.scheme}://{parsed.netloc}/{'/'.join(path_parts)}/videos"
    fetch_end = max(1, limit) if include_shorts else max(limit * 3, 30)
    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
        "playlistend": fetch_end,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            data = ydl.extract_info(target_url, download=False)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    name = str(data.get("channel") or data.get("uploader") or data.get("title") or "YouTube Channel").strip()
    if name.endswith(" - Videos"):
        name = name.removesuffix(" - Videos").strip() or name
    channel_id = str(data.get("channel_id") or "").strip() or None
    items: list[dict[str, Any]] = []
    filtered_shorts = 0
    for entry in data.get("entries") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("_type") == "playlist":
            continue
        vid = str(entry.get("id") or "").strip()
        if not vid or _YT_CHANNEL_ID_RE.match(vid):
            continue
        entry_url = str(entry.get("url") or "").strip()
        is_short_url = "/shorts/" in entry_url.lower()
        duration = float(entry["duration"]) if isinstance(entry.get("duration"), (int, float)) else None
        raw_date = str(entry.get("upload_date") or "").strip()
        published = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}" if len(raw_date) == 8 and raw_date.isdigit() else ""
        item: dict[str, Any] = {
            "source_id": f"youtube-{vid}",
            "video_id": vid,
            "title": str(entry.get("title") or f"Video {vid}").strip(),
            "url": f"https://www.youtube.com/watch?v={vid}",
            "published": published,
            "duration_seconds": duration,
        }
        if is_short_url:
            item["is_youtube_short"] = True
        if not include_shorts and _is_youtube_short_item(item):
            filtered_shorts += 1
            continue
        items.append(item)
        if len(items) >= limit:
            break
    return name, channel_id, items, filtered_shorts


def inspect_youtube_channel(
    url: str,
    *,
    limit: int = 15,
    fetcher: HttpFetcher | None = None,
    include_shorts: bool = False,
) -> dict[str, Any]:
    """Resolve a YouTube channel or playlist URL into recent videos via official Atom feed or yt-dlp."""
    info = parse_youtube_container_url(url)
    if info is None:
        raise WikiError(ErrorCode.INVALID_INPUT, f"Not a YouTube channel or playlist URL: {url}", stage="route")

    http_get = fetcher or default_http_get
    feed_url = ""
    channel_id = info.get("channel_id")
    playlist_id = info.get("playlist_id")

    if playlist_id:
        feed_url = f"https://www.youtube.com/feeds/videos.xml?playlist_id={playlist_id}"
    elif channel_id:
        feed_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    else:
        try:
            page_html = http_get(url, 25).decode("utf-8", errors="replace")
            match = _YT_CHANNEL_HTML_ID_RE.search(page_html)
            if match:
                channel_id = match.group("cid") or match.group("cid2")
                feed_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
        except Exception as exc:
            has_ytdlp = False
            try:
                import yt_dlp  # noqa: F401

                has_ytdlp = True
            except ImportError:
                pass
            if fetcher is not None or not has_ytdlp:
                raise WikiError(
                    ErrorCode.FETCH_FAILED,
                    f"Failed to resolve YouTube channel page {url}: {exc}",
                    stage="fetch_channel",
                    repair_hints=enrich_network_repair_hints({"url": url}, exc, target_url=url),
                ) from exc

    if feed_url:
        # Live fast-path: YouTube's UULF uploads playlist contains only long-form videos (excludes Shorts).
        if (
            fetcher is None
            and not include_shorts
            and not playlist_id
            and channel_id
            and channel_id.startswith("UC")
        ):
            uulf_url = f"https://www.youtube.com/feeds/videos.xml?playlist_id=UULF{channel_id[2:]}"
            try:
                uulf_bytes = http_get(uulf_url, 25)
                uulf_name, uulf_items = _parse_youtube_atom_feed(
                    uulf_bytes, limit=None, prefer_author_name=True,
                )
                if uulf_items:
                    # UULF already excludes Shorts; enrich a small window first to avoid excess watch-page fetches.
                    first_window = uulf_items[: max(limit + 3, limit)]
                    _fill_youtube_durations(first_window, http_get, live=True)
                    kept: list[dict[str, Any]] = []
                    filtered_shorts = 0
                    for item in first_window:
                        if _is_youtube_short_item(item):
                            filtered_shorts += 1
                            continue
                        kept.append(item)
                        if len(kept) >= limit:
                            break
                    if len(kept) < limit and len(uulf_items) > len(first_window):
                        rest = uulf_items[len(first_window) :]
                        _fill_youtube_durations(rest, http_get, live=True)
                        for item in rest:
                            if _is_youtube_short_item(item):
                                filtered_shorts += 1
                                continue
                            kept.append(item)
                            if len(kept) >= limit:
                                break
                    result: dict[str, Any] = {
                        "kind": "youtube_channel",
                        "name": uulf_name,
                        "target": url.strip(),
                        "resolved_feed_url": feed_url,
                        "channel_id": channel_id,
                        "playlist_id": playlist_id,
                        "items": kept,
                    }
                    if filtered_shorts:
                        result["filtered_shorts_count"] = filtered_shorts
                    return result
            except Exception:
                # Fall back seamlessly to the standard channel Atom feed below.
                pass

        try:
            xml_bytes = http_get(feed_url, 25)
            raw_limit = limit if include_shorts else None
            name, items = _parse_youtube_atom_feed(xml_bytes, limit=raw_limit)
            filtered_shorts = 0
            if not include_shorts:
                non_short_url_items: list[dict[str, Any]] = []
                for item in items:
                    if item.get("is_youtube_short"):
                        filtered_shorts += 1
                    else:
                        non_short_url_items.append(item)
                _fill_youtube_durations(non_short_url_items, http_get, live=fetcher is None)
                kept_items: list[dict[str, Any]] = []
                for item in non_short_url_items:
                    if _is_youtube_short_item(item):
                        filtered_shorts += 1
                        continue
                    kept_items.append(item)
                    if len(kept_items) >= limit:
                        break
                items = kept_items
            else:
                _fill_youtube_durations(items, http_get, live=fetcher is None)
            result = {
                "kind": "youtube_channel",
                "name": name,
                "target": url.strip(),
                "resolved_feed_url": feed_url,
                "channel_id": channel_id,
                "playlist_id": playlist_id,
                "items": items,
            }
            if filtered_shorts:
                result["filtered_shorts_count"] = filtered_shorts
            return result
        except Exception as exc:
            if fetcher is not None:
                raise WikiError(
                    ErrorCode.FETCH_FAILED,
                    f"Failed to fetch YouTube Atom feed {feed_url}: {exc}",
                    stage="fetch_feed",
                    repair_hints=enrich_network_repair_hints({"feed_url": feed_url}, exc, target_url=url),
                ) from exc

    # Live fallback to yt-dlp --flat-playlist when handle HTML lacked channelId or Atom feed failed.
    if fetcher is None:
        flat = _ytdlp_flat_playlist(url, limit=limit, include_shorts=include_shorts)
        if flat is not None:
            name, detected_cid, items, filtered_shorts = flat
            resolved_feed = (
                f"https://www.youtube.com/feeds/videos.xml?channel_id={detected_cid}"
                if detected_cid
                else (feed_url or url.strip())
            )
            result = {
                "kind": "youtube_channel",
                "name": name,
                "target": url.strip(),
                "resolved_feed_url": resolved_feed,
                "channel_id": detected_cid or channel_id,
                "playlist_id": playlist_id,
                "items": items,
            }
            if filtered_shorts:
                result["filtered_shorts_count"] = filtered_shorts
            return result

    raise WikiError(
        ErrorCode.FETCH_FAILED,
        f"Unable to list videos for YouTube channel/playlist: {url}",
        stage="fetch_channel",
        repair_hints={
            "url": url,
            "action": "Provide a direct channel URL (`https://www.youtube.com/channel/UC...`) or a single video URL.",
        },
    )


def _ir_item_details(episode: dict[str, Any], publisher: str, url: str) -> dict[str, Any]:
    published = normalize_published_date(episode["pub_date"]) or episode["pub_date"]
    details: dict[str, Any] = {"published": published}
    context = extract_earnings_context(
        url=url,
        title=episode["title"],
        metadata={"published": published, "publisher": publisher, "description": episode["description"]},
    )
    if context:
        details["earnings_context"] = context
    return details


def _ir_article_previews(
    episodes: list[dict[str, Any]], publisher: str,
) -> dict[str, dict[str, Any]]:
    previews: dict[str, dict[str, Any]] = {}
    for episode in episodes:
        target = episode["link"]
        parsed = urlparse(target)
        if (
            parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
            or episode["audio_url"] or episode["transcript_urls"] or target in previews
        ):
            continue
        previews[target] = {
            "source_id": web_article_source_id(target),
            "guid": episode["guid"],
            "title": episode["title"],
            "url": target,
            "duration_seconds": None,
            "has_publisher_transcript": False,
            **_ir_item_details(episode, publisher, target),
        }
    return previews


def _discovery_fields(data: dict[str, Any]) -> dict[str, Any]:
    return {
        key: data[key]
        for key in ("discovery_route", "cooldown_until", "bilibili_blocked", "warnings", "filtered_shorts_count")
        if key in data
    }


def _read_bilibili_cooldowns(vault: Vault) -> dict[str, str]:
    from .feed_sync import sync_state_file

    try:
        state = json.loads(vault.checked_path(sync_state_file(vault)).read_text(encoding="utf-8"))
        cooldowns = state.get("discovery_cooldowns") if isinstance(state, dict) else None
        return cooldowns if isinstance(cooldowns, dict) else {}
    except (OSError, ValueError):
        return {}


def _active_cooldown(cooldowns: dict[str, str], sub_id: str, now: str) -> str | None:
    value = cooldowns.get(sub_id)
    if isinstance(value, str):
        try:
            if datetime.fromisoformat(value) > datetime.fromisoformat(now):
                return value
        except (TypeError, ValueError):
            pass
    return None


def _inspect_bilibili_feed(
    url: str, *, limit: int, fetcher: HttpFetcher | None,
    rss_fallback: str | None = None, cooldown_until: str | None = None,
) -> dict[str, Any]:
    mid = parse_bilibili_space_url(url)
    if mid is None:
        raise WikiError(ErrorCode.INVALID_INPUT, "Provide a Bilibili space URL.", stage="route")
    target = f"https://space.bilibili.com/{mid}"
    markers: dict[str, Any] = {"discovery_route": "cooldown" if cooldown_until else "native"}
    if cooldown_until:
        markers["cooldown_until"] = cooldown_until
        if not rss_fallback:
            return {"kind": "bilibili_channel", "name": f"Bilibili {mid}", "target": target,
                    "resolved_feed_url": target, "items": [], **markers}
    else:
        try:
            return {**inspect_bilibili_channel(target, limit=limit, fetcher=fetcher), **markers}
        except WikiError as exc:
            if exc.repair_hints.get("failure_category") == "blocked_access":
                markers["bilibili_blocked"] = True
            if not rss_fallback:
                exc.repair_hints.update(markers)
                raise

    markers["discovery_route"] = "rss_fallback"
    rss = _public_rss_option(rss_fallback)
    try:
        if fetcher is None:
            with build_safe_http_opener().open(validate_http_url(rss), timeout=25) as response:
                feed_bytes = response.read(_BILIBILI_RSS_MAX_BYTES + 1)
        else:
            feed_bytes = fetcher(rss, 25)
        if len(feed_bytes) > _BILIBILI_RSS_MAX_BYTES:
            raise ValueError("Bilibili RSS fallback exceeds the discovery size limit.")
        name, entries = _parse_rss_episodes(feed_bytes, base_url=rss)
    except (OSError, ValueError, HTTPException, ET.ParseError) as exc:
        raise WikiError(
            ErrorCode.FETCH_FAILED, "Could not read the public Bilibili RSS fallback.",
            stage="fetch_feed", repair_hints=markers,
        ) from exc
    items: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if len(items) >= limit:
            break
        fields = (entry["title"], entry["pub_date"], entry["duration_seconds"])
        item = bilibili_feed_item(entry["link"], *fields) or bilibili_feed_item(entry["guid"], *fields)
        if item:
            if links := _episode_peer_urls(entry["shownotes"]):
                item["peer_urls"] = links
            items.setdefault(item["source_id"], item)
    return {"kind": "bilibili_channel", "name": name, "target": target,
            "resolved_feed_url": target, "items": list(items.values()), **markers}


def _rss_entry_source_id(feed_hash: str, guid: str) -> str:
    return f"rss-{feed_hash}-{sha256_bytes(guid.encode('utf-8'))[:10]}"


def inspect_podcast_feed(
    url: str,
    *,
    limit: int = 15,
    fetcher: HttpFetcher | None = None,
    expect_ir: bool = False,
    region: str | None = None,
    apple_origin: bool = False,
    apple_fallback_url: str | None = None,
    include_sync_snapshot: bool = False,
) -> dict[str, Any]:
    """Resolve a public RSS/Atom feed, Xiaoyuzhou show, or Apple Podcasts show."""
    if parse_xiaoyuzhou_url(url) is not None:
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            "Xiaoyuzhou single-episode URLs are captured directly with `folio capture`, not as multi-episode feeds.",
            stage="route",
        )
    http_get = fetcher or default_http_get
    feed_url = url.strip()

    xyz_pid = parse_xiaoyuzhou_podcast_url(feed_url)
    if xyz_pid is not None:
        try:
            show_html = http_get(feed_url, 25).decode("utf-8", errors="replace")
        except Exception as exc:
            raise WikiError(
                ErrorCode.FETCH_FAILED,
                f"Failed to fetch Xiaoyuzhou podcast page {feed_url}: {exc}",
                stage="fetch_feed",
                repair_hints=enrich_network_repair_hints(
                    {**xiaoyuzhou_show_repair_hints(xyz_pid), "feed_url": feed_url}, exc, target_url=url,
                ),
            ) from exc
        parsed_show = parse_xiaoyuzhou_podcast_show(show_html, xyz_pid)
        return {
            "kind": "podcast_rss",
            "name": parsed_show["show_title"],
            "target": feed_url,
            "resolved_feed_url": feed_url,
            "items": [
                {**item, "episode_url": item["url"]} for item in parsed_show["episodes"][:limit]
            ],
        }

    apple = parse_apple_podcast_url(feed_url)
    if apple is None and parse_apple_podcast_url(feed_url.split("?", 1)[0]) is not None:
        raise WikiError(ErrorCode.INVALID_INPUT, "Apple Podcasts selector must identify one numeric episode ID.", stage="route")
    is_apple = apple_origin or apple is not None
    apple_source_url = feed_url if apple is not None else apple_fallback_url
    apple_show_id = (
        apple[0]
        if apple is not None
        else (
            parsed_fb[0]
            if apple_fallback_url and (parsed_fb := parse_apple_podcast_url(apple_fallback_url))
            else None
        )
    )
    if apple is not None:
        lookup = lookup_apple_podcast(feed_url, fetcher=http_get, region=region)
        feed_url = lookup["resolved_feed_url"]

    used_apple_fallback = False
    apple_fallback_warning: str | None = None
    try:
        feed_bytes = http_get(feed_url, 25)
        try:
            show_title, episodes = _parse_rss_episodes(feed_bytes, base_url=feed_url, include_cover=include_sync_snapshot)
        except ET.ParseError:
            show_title, episodes = "", []
        if not episodes:
            discovered = _discover_rss_link(feed_bytes.decode("utf-8", errors="replace"), feed_url)
            if discovered and discovered != feed_url:
                feed_url = discovered
                feed_bytes = http_get(feed_url, 25)
                show_title, episodes = _parse_rss_episodes(feed_bytes, base_url=feed_url, include_cover=include_sync_snapshot)
            elif not show_title:
                raise ET.ParseError("No RSS feed found at URL.")
    except WikiError:
        raise
    except Exception as exc:
        if apple_source_url and apple_show_id:
            # Strip ?i=<episode_id> so show-level directory listing always returns recent episodes.
            show_lookup_url = apple_source_url.split("?", 1)[0]
            try:
                fb_lookup = lookup_apple_podcast(show_lookup_url, fetcher=http_get, region=region, episodes=True)
                fb_title, fb_episodes = parse_apple_lookup_episodes(fb_lookup, include_cover=include_sync_snapshot)
            except Exception:
                fb_title, fb_episodes = "", []
            if fb_episodes:
                show_title, episodes = fb_title, fb_episodes
                used_apple_fallback = True
                apple_show_id = fb_lookup["show_id"]
                apple_fallback_warning = (
                    f"Publisher RSS feed ({feed_url}) was unavailable ({exc}); "
                    "using Apple Podcasts directory metadata instead."
                )
            else:
                raise WikiError(
                    ErrorCode.FETCH_FAILED,
                    f"Failed to fetch RSS/Atom feed {feed_url}: {exc}",
                    stage="fetch_feed",
                    repair_hints=enrich_network_repair_hints({"feed_url": feed_url}, exc, target_url=url),
                ) from exc
        else:
            raise WikiError(
                ErrorCode.FETCH_FAILED,
                f"Failed to fetch RSS/Atom feed {feed_url}: {exc}",
                stage="fetch_feed",
                repair_hints=enrich_network_repair_hints({"feed_url": feed_url}, exc, target_url=url),
            ) from exc

    previews = {} if is_apple else _ir_article_previews(episodes, show_title)
    ir_feed_label = bool(_IR_FEED_RE.search(f"{show_title} {feed_url}"))
    is_ir = not is_apple and (
        expect_ir
        or (ir_feed_label and (not episodes or bool(previews)))
        or any("earnings_context" in item for item in previews.values())
    )
    feed_hash = sha256_bytes(feed_url.encode("utf-8"))[:8]
    items: list[dict[str, Any]] = []
    direct_links: set[str] = set()
    episode_urls = [
        _episode_public_url(ep["link"]) or (_episode_public_url(ep["guid"]) if ep.get("explicit_guid") else None)
        for ep in episodes
    ] if not is_ir else [None] * len(episodes)
    url_counts = Counter(url.rstrip("/") for url in episode_urls if url)
    normalized_feed_url = (_episode_public_url(feed_url) or "").rstrip("/")
    for ep, episode_url in zip(episodes, episode_urls, strict=True):
        if len(items) >= limit:
            break
        if is_ir and not (ep["audio_url"] or ep["transcript_urls"]):
            if (preview := previews.get(ep["link"])) is not None and ep["link"] not in direct_links:
                items.append(preview)
                direct_links.add(ep["link"])
            continue
        if used_apple_fallback and apple_show_id:
            track_id = str(ep.get("apple_track_id") or "").strip()
            ep_part = track_id or sha256_bytes(ep["guid"].encode("utf-8"))[:10]
            item_source_id = f"apple-{apple_show_id}-{ep_part}"
            item_url = ep["link"] or apple_source_url or feed_url
        else:
            item_source_id = _rss_entry_source_id(feed_hash, ep["guid"])
            item_url = feed_url
        item = {
            "source_id": item_source_id,
            "guid": ep["guid"],
            "title": ep["title"],
            "url": item_url,
            "episode_hint": ep["title"],
            "published": ep["pub_date"],
            "duration_seconds": ep["duration_seconds"],
            "has_publisher_transcript": bool(ep["transcript_urls"]),
        }
        if is_ir:
            item.update(_ir_item_details(ep, show_title, ep["link"] or feed_url))
        else:
            if (
                episode_url and episode_url.rstrip("/") != normalized_feed_url
                and url_counts[episode_url.rstrip("/")] == 1
            ):
                item["episode_url"] = episode_url
            if links := _episode_peer_urls(ep["shownotes"]):
                item["peer_urls"] = links
        if include_sync_snapshot:
            item["_episode"] = ep
        items.append(item)
    result: dict[str, Any] = {
        "kind": "ir_rss" if is_ir else "podcast_rss",
        "name": show_title or "Podcast Feed",
        "target": url.strip(),
        "resolved_feed_url": feed_url,
        "items": items,
        "_explicit_guids": [ep["guid"] for ep in episodes if ep.get("explicit_guid")],
    }
    if used_apple_fallback:
        result["discovery_route"] = "apple_itunes_fallback"
        if apple_fallback_warning:
            result["warnings"] = [apple_fallback_warning]
    return result


class _ArxivSearchAbstract(HTMLParser):
    """Collect complete search spans, including text inside highlighted terms."""

    def __init__(self) -> None:
        super().__init__()
        self.abstracts: dict[str, tuple[str, str]] = {}
        self._kind = ""
        self._element_id = ""
        self._span_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "span":
            return
        if self._span_depth:
            self._span_depth += 1
            return
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        for kind in ("abstract-full", "abstract-short"):
            if kind in classes:
                self._kind = kind
                self._element_id = attributes.get("id") or ""
                self._parts = []
                self._span_depth = 1
                break

    def handle_data(self, data: str) -> None:
        if self._span_depth:
            self._parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "span" and self._span_depth:
            self._span_depth -= 1
            if self._span_depth == 0:
                raw = " ".join("".join(self._parts).split())
                abstract = raw.removesuffix("▽ More").removesuffix("△ Less").strip()
                self.abstracts[self._kind] = abstract, self._element_id


def _parse_arxiv_search_html(raw_html: str, *, categories: list[str] | None, limit: int) -> list[dict[str, Any]]:
    cat_set = {c.lower() for c in (categories or []) if c.strip()}
    items: list[dict[str, Any]] = []
    for block in _ARXIV_RESULT_RE.findall(raw_html):
        id_m = _ARXIV_ABS_LINK_RE.search(block)
        if not id_m:
            continue
        raw_id = id_m.group("id")
        base_id = re.sub(r"v\d+$", "", raw_id)
        tags = [_strip_tags(t) for t in _ARXIV_TAG_RE.findall(block)]
        if cat_set and not any(t.lower() in cat_set for t in tags):
            continue
        title_m = _ARXIV_TITLE_RE.search(block)
        title = _strip_tags(title_m.group(1)) if title_m else f"arXiv:{base_id}"
        abstracts = _ArxivSearchAbstract()
        abstracts.feed(block)
        full, full_element_id = abstracts.abstracts.get("abstract-full", ("", ""))
        preview = full or abstracts.abstracts.get("abstract-short", ("", ""))[0]
        full_id = full_element_id.removesuffix("-abstract-full")
        if raw_id == base_id and re.fullmatch(re.escape(base_id) + r"v[0-9]+", full_id):
            raw_id = full_id
        authors_block = _ARXIV_AUTHORS_RE.search(block)
        authors = (
            [_strip_tags(name) for name in _ARXIV_AUTHOR_LINK_RE.findall(authors_block.group(1))]
            if authors_block else []
        )
        sub_m = _ARXIV_SUBMITTED_RE.search(block)
        submitted = _strip_tags(sub_m.group(1)) if sub_m else ""
        try:
            submitted = datetime.strptime(submitted, "%d %B, %Y").date().isoformat()
        except ValueError:
            pass
        items.append(
            {
                "source_id": f"arxiv-{base_id.replace('/', '-')}",
                "arxiv_id": base_id,
                "resolved_id": raw_id,
                "title": title,
                "url": f"https://arxiv.org/abs/{base_id}",
                "published": submitted,
                "updated": "",
                "categories": tags,
                "authors": authors,
                "abstract_preview": preview[:240],
                "abstract_complete": bool(full),
                **({"abstract": full} if full else {}),
            }
        )
        if len(items) >= limit:
            break
    return items


def inspect_research_topic(
    query: str,
    *,
    categories: list[str] | None = None,
    limit: int = 15,
    fetcher: HttpFetcher | None = None,
) -> dict[str, Any]:
    """Query recent arXiv papers matching a tracked research topic (zero API keys)."""
    cleaned_query = " ".join(query.split()).strip()
    if not cleaned_query:
        raise WikiError(ErrorCode.INVALID_INPUT, "Research topic query must not be empty.")
    cats = [c.strip() for c in (categories or []) if c.strip()]
    http_get = fetcher or default_http_get
    search_url = (
        "https://arxiv.org/search/?"
        + urlencode(
            {
                "query": cleaned_query,
                "searchtype": "all",
                "source": "header",
                "order": "-announced_date_first",
                "size": "50",
            }
        )
    )
    from .adapters.arxiv import fetch_arxiv_atom, parse_arxiv_atom_entries
    from .papers import (
        attach_paper_quality_signals,
        build_arxiv_title_abstract_query,
    )

    atom_url = "https://arxiv.org/api/query?" + urlencode({
        "search_query": build_arxiv_title_abstract_query(cleaned_query),
        "sortBy": "submittedDate",
        "sortOrder": "descending",
        "max_results": 50,
    })
    discovery_url = atom_url
    try:
        try:
            raw_atom = fetcher(atom_url, 8) if fetcher else fetch_arxiv_atom(atom_url, 8, fetcher=default_http_get)
            atom_items = parse_arxiv_atom_entries(raw_atom)
        except (OSError, HTTPException, ValueError, ET.ParseError) as exc:
            if isinstance(exc, HTTPError) and exc.code in {401, 403, 429}:
                raise
            discovery_url = search_url
            raw_html = http_get(search_url, 25).decode("utf-8", errors="replace")
            items = [
                attach_paper_quality_signals(item)
                for item in _parse_arxiv_search_html(raw_html, categories=cats, limit=limit)
            ]
        else:
            wanted = {category.casefold() for category in cats}
            items = [
                attach_paper_quality_signals({
                    **item,
                    "abstract_preview": item["abstract"][:240],
                    "abstract_complete": bool(item["abstract"]),
                })
                for item in atom_items
                if not wanted or wanted.intersection(tag.casefold() for tag in item["categories"])
            ][:limit]
    except Exception as exc:
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            f"Failed to search arXiv for research topic '{cleaned_query}': {exc}",
            stage="fetch_topic",
            repair_hints=enrich_network_repair_hints({"search_url": search_url}, exc, target_url=search_url),
        ) from exc

    return {
        "kind": "research_topic",
        "name": cleaned_query,
        "query": cleaned_query,
        "categories": cats,
        "target": f"topic:{cleaned_query}",
        "resolved_feed_url": discovery_url,
        "items": items,
    }


def _subscriptions_path(vault: Vault) -> Path:
    return vault.state_dir / "subscriptions.json"


def _load_subscriptions_raw(vault: Vault) -> list[dict[str, Any]]:
    path = _subscriptions_path(vault)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        subs = data.get("subscriptions", []) if isinstance(data, dict) else []
        return [s for s in subs if isinstance(s, dict)]
    except (OSError, ValueError):
        return []


def _save_subscriptions_raw(vault: Vault, subs: list[dict[str, Any]]) -> None:
    atomic_write_json(
        _subscriptions_path(vault),
        {"version": "1.0", "updated_at": utc_now_iso(), "subscriptions": subs},
    )


def _source_capture_statuses(vault: Vault) -> dict[str, str]:
    if not vault.source_registry_dir.is_dir():
        return {}
    statuses: dict[str, str] = {}
    for reg_file in vault.source_registry_dir.glob("*.json"):
        try:
            reg = json.loads(reg_file.read_text(encoding="utf-8"))
            if not isinstance(reg, dict):
                continue
            source_id = reg.get("source_id")
            if not source_id:
                continue
            status = reg.get("status")
            if status == "ready":
                capture_status = "captured"
            elif (isinstance(status, str) and status.startswith("partial")) or reg.get("last_error"):
                capture_status = "partial"
            else:
                capture_status = "uncaptured"
            statuses[str(source_id)] = capture_status
        except (OSError, ValueError):
            continue
    return statuses


def _apple_capture_aliases(vault: Vault) -> dict[tuple[str, str], str]:
    """Index ready Apple captures by exact feed URL and episode GUID."""
    aliases: dict[tuple[str, str], str] = {}
    for path in sorted(vault.source_registry_dir.glob("apple-*.json")):
        try:
            record = json.loads(vault.checked_path(path).read_text(encoding="utf-8"))
            if not isinstance(record, dict) or record.get("status") != "ready":
                continue
            version = record.get("current_version")
            if not isinstance(version, str) or not re.fullmatch(r"[0-9a-f]{12}", version):
                continue
            metadata_path = vault.sources_dir / path.stem / version / "metadata.json"
            metadata = json.loads(vault.checked_path(metadata_path).read_text(encoding="utf-8"))
            details = metadata.get("details") if isinstance(metadata, dict) else None
            if not isinstance(details, dict):
                continue
            feed_url = details.get("feed_url")
            guid = details.get("guid") or metadata.get("source_revision")
            if isinstance(feed_url, str) and feed_url and isinstance(guid, str) and guid:
                aliases.setdefault((feed_url, guid), path.stem)
        except (OSError, ValueError, WikiError):
            continue
    return aliases


def _episode_capture(
    item: dict[str, Any], statuses: dict[str, str],
    apple_aliases: dict[tuple[str, str], str], explicit_guids: set[str],
) -> tuple[str, str]:
    source_id = item["source_id"]
    status = statuses.get(source_id, "uncaptured")
    guid = item.get("guid")
    if status != "captured" and guid in explicit_guids:
        apple_id = apple_aliases.get((item["url"], guid))
        if apple_id:
            return "captured", apple_id
    return status, source_id


def format_duration_display(duration_seconds: float | int | None) -> str:
    """Format a positive duration as a rounded-up display minute count."""
    if duration_seconds is None or not math.isfinite(duration_seconds) or duration_seconds <= 0:
        return "-"
    minutes = max(1, math.floor(duration_seconds / 60 + 0.5))
    return f"{minutes} 分钟"


def is_short_clip_duration(duration_seconds: float | int | None) -> bool:
    return isinstance(duration_seconds, (int, float)) and 0 < duration_seconds <= 90


def episode_display_fields(item: dict[str, Any], index: int, capture_status: str) -> dict[str, Any]:
    duration = item.get("duration_seconds")
    is_yt_short = bool(item.get("is_youtube_short"))
    cleaned = {k: v for k, v in item.items() if k != "is_youtube_short"}
    return {
        **cleaned,
        "index": index,
        "duration_display": format_duration_display(duration),
        "is_short_clip": is_yt_short or is_short_clip_duration(duration),
        "capture_status": capture_status,
        "already_captured": capture_status == "captured",
    }


def find_matching_subscription(
    vault: Vault,
    *,
    target: str | None = None,
    resolved_feed_url: str | None = None,
    query: str | None = None,
) -> dict[str, Any] | None:
    """Return an existing subscription matching target, resolved_feed_url, or research query (read-only)."""
    norm_target = (target or "").strip().rstrip("/")
    norm_feed = (resolved_feed_url or "").strip().rstrip("/")
    norm_query = " ".join((query or "").split()).casefold()
    for sub in _load_subscriptions_raw(vault):
        if norm_feed and str(sub.get("resolved_feed_url") or "").strip().rstrip("/") == norm_feed:
            return sub
        if norm_target and str(sub.get("target") or "").strip().rstrip("/") == norm_target:
            return sub
        if norm_query and sub.get("kind") == "research_topic":
            if " ".join(str(sub.get("query") or "").split()).casefold() == norm_query:
                return sub
    return None


def find_apple_subscription(vault: Vault, url: str) -> dict[str, Any] | None:
    """Find a stored Apple subscription by its show ID across storefront URLs."""
    apple = parse_apple_podcast_url(url)
    if apple is None:
        return None
    for sub in _load_subscriptions_raw(vault):
        target = parse_apple_podcast_url(str(sub.get("target") or ""))
        if target and target[0] == apple[0]:
            return sub
    return None


def list_episodes(
    vault: Vault,
    url: str,
    *,
    limit: int = 10,
    fetcher: HttpFetcher | None = None,
    include_shorts: bool = False,
) -> dict[str, Any]:
    """Inspect recent YouTube videos or public RSS/Atom entries without writing to the Vault."""
    mid = parse_bilibili_space_url(url)
    target = f"https://space.bilibili.com/{mid}" if mid else url
    apple = parse_apple_podcast_url(url)
    existing_sub = (
        find_matching_subscription(vault, target=target, resolved_feed_url=target)
        or (find_apple_subscription(vault, url) if apple else None)
    )
    if mid:
        cooldown = _active_cooldown(
            _read_bilibili_cooldowns(vault), existing_sub["sub_id"], utc_now_iso(),
        ) if existing_sub else None
        info = _inspect_bilibili_feed(
            target, limit=limit, fetcher=fetcher,
            rss_fallback=existing_sub.get("rss_fallback") if existing_sub else None,
            cooldown_until=cooldown,
        )
    elif is_youtube_channel_or_playlist_url(url):
        info = inspect_youtube_channel(url, limit=limit, fetcher=fetcher, include_shorts=include_shorts)
    else:
        info = inspect_podcast_feed(
            (existing_sub.get("resolved_feed_url") or url) if apple and existing_sub else url,
            limit=limit,
            fetcher=fetcher,
            expect_ir=bool(existing_sub and existing_sub.get("kind") == "ir_rss"),
            region=existing_sub.get("region") if apple and existing_sub else None,
            apple_origin=apple is not None,
            apple_fallback_url=url if apple else None,
        )
        if apple:
            info["target"] = url.strip()

    statuses = _source_capture_statuses(vault)
    aliases = _apple_capture_aliases(vault) if info["kind"] == "podcast_rss" else {}
    explicit_guids = set(info.get("_explicit_guids", ()))
    existing_sub = existing_sub or find_matching_subscription(
        vault,
        target=info["target"],
        resolved_feed_url=info["resolved_feed_url"],
    )
    enriched_items = []
    for idx, item in enumerate(info["items"], start=1):
        status, captured_id = _episode_capture(item, statuses, aliases, explicit_guids)
        entry = episode_display_fields(item, idx, status)
        if apple and not existing_sub and not entry["source_id"].startswith(f"apple-{apple[0]}-"):
            guid_hash = sha256_bytes(item["guid"].encode("utf-8"))[:10]
            entry["source_id"] = f"apple-{apple[0]}-{guid_hash}"
        if status == "captured" and captured_id != entry["source_id"]:
            entry["captured_source_id"] = captured_id
        enriched_items.append(entry)

    return {
        "kind": info["kind"],
        "name": info["name"],
        "target": info["target"],
        "resolved_feed_url": info["resolved_feed_url"],
        "already_subscribed": existing_sub is not None,
        "subscription_id": existing_sub["sub_id"] if existing_sub else None,
        "ask_subscribe": existing_sub is None,
        "subscribe_command": f'folio --vault "{vault.root}" feed add "{info["target"]}"',
        "count": len(enriched_items),
        "items": enriched_items,
        **_discovery_fields(info),
    }


def list_subscriptions(vault: Vault) -> list[dict[str, Any]]:
    """List all configured subscriptions (read-only)."""
    return [normalize_subscription_policy(sub) for sub in _load_subscriptions_raw(vault)]


def _show_group_suggestions(sub: dict[str, Any], subscriptions: list[dict[str, Any]]) -> list[dict[str, str]]:
    kind = sub["kind"]
    if kind not in _SHOW_GROUP_KINDS or not (name := _show_name(sub["name"])):
        return []
    peer_kinds = _VIDEO_KINDS if kind == "podcast_rss" else {"podcast_rss"}
    group = sub.get("canonical_show_group")
    return [
        {
            "sub_id": peer["sub_id"],
            "name": peer["name"],
            "canonical_show_group": group or peer.get("canonical_show_group") or peer["sub_id"],
        }
        for peer in subscriptions
        if peer.get("kind") in peer_kinds
        and not (group and group == peer.get("canonical_show_group"))
        and _show_name(str(peer.get("name") or "")) == name
    ]


def add_subscription(
    vault: Vault,
    *,
    url: str | None = None,
    query: str | None = None,
    name: str | None = None,
    categories: list[str] | None = None,
    link_topic: str | None = None,
    limit: int = 10,
    fetcher: HttpFetcher | None = None,
    mode: str | None = None,
    auto_since: str | None = None,
    min_duration_seconds: int | None = None,
    exclude_keywords: list[str] | None = None,
    backfill_limit: int | None = None,
    region: str | None = None,
    rss_fallback: str | None = None,
    canonical_show_group: str | None = None,
    include_shorts: bool = False,
) -> dict[str, Any]:
    """Subscribe to a YouTube channel/playlist, RSS/Atom feed, Apple show, or research topic."""
    if bool(url) == bool(query):
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            "Specify either a channel/feed URL or --topic <query> (not both).",
            repair_hints={
                "examples": [
                    'folio feed add "https://www.youtube.com/@DwarkeshPatel"',
                    'folio feed add "https://podcast.example.com/rss.xml"',
                    'folio feed add --topic "agent distillation" --categories cs.AI,cs.CL --link-topic agent-distillation',
                ]
            },
        )

    if link_topic:
        validate_topic_id(link_topic)
    if canonical_show_group is not None:
        _show_group(canonical_show_group, "research_topic" if query else None)

    apple = parse_apple_podcast_url(url) if url else None
    mid = parse_bilibili_space_url(url) if url else None
    if region is not None:
        if apple is None:
            raise WikiError(ErrorCode.INVALID_INPUT, "--region applies to Apple Podcasts subscriptions.")
        region = _storefront(region)
    if rss_fallback is not None:
        if mid is None:
            raise WikiError(ErrorCode.INVALID_INPUT, "--rss-fallback applies to Bilibili channel subscriptions.")
        rss_fallback = _public_rss_option(rss_fallback)
    if query:
        info = inspect_research_topic(
            query, categories=categories, limit=limit, fetcher=fetcher
        )
        prefix = "topic"
        slug_base = query
    else:
        assert url is not None
        if mid:
            target = f"https://space.bilibili.com/{mid}"
            sub = find_matching_subscription(vault, target=target)
            info = _inspect_bilibili_feed(
                target, limit=limit, fetcher=fetcher,
                rss_fallback=rss_fallback or (sub.get("rss_fallback") if sub else None),
                cooldown_until=_active_cooldown(
                    _read_bilibili_cooldowns(vault), sub["sub_id"], utc_now_iso(),
                ) if sub else None,
            )
            prefix = "bili"
        elif is_youtube_channel_or_playlist_url(url):
            info = inspect_youtube_channel(
                url,
                limit=limit,
                fetcher=fetcher,
                include_shorts=include_shorts or (min_duration_seconds == 0),
            )
            prefix = "yt"
        else:
            apple_sub = find_apple_subscription(vault, url) if apple else None
            info = inspect_podcast_feed(
                url, limit=limit, fetcher=fetcher,
                region=region or (apple_sub.get("region") if apple_sub else None),
            )
            prefix = "ir" if info["kind"] == "ir_rss" else "pod"
        slug_base = info["name"]

    statuses = _source_capture_statuses(vault)
    aliases = _apple_capture_aliases(vault) if info["kind"] == "podcast_rss" else {}
    explicit_guids = set(info.get("_explicit_guids", ()))
    detected_region = parse_apple_storefront(url) if apple and url else None
    now = utc_now_iso()

    with vault.write_lock():
        subs = _load_subscriptions_raw(vault)
        existing = find_matching_subscription(
            vault,
            target=info["target"],
            resolved_feed_url=info["resolved_feed_url"],
            query=info.get("query"),
        )
        if apple and (existing is None or existing.get("kind") != "podcast_rss"):
            existing = find_apple_subscription(vault, info["target"])
        if existing is not None:
            if apple:
                existing.update(target=info["target"], resolved_feed_url=info["resolved_feed_url"])
                if region or not existing.get("region") and detected_region:
                    existing["region"] = region or detected_region
            if existing.get("kind") == "podcast_rss" and info["kind"] == "ir_rss":
                existing["kind"] = "ir_rss"
            if name:
                existing["name"] = name.strip()
            if link_topic:
                existing["topic_id"] = link_topic
            if categories is not None and info["kind"] == "research_topic":
                existing["categories"] = info["categories"]
            for key, value in (
                ("mode", mode),
                ("auto_since", auto_since),
                ("min_duration_seconds", min_duration_seconds),
                ("exclude_keywords", exclude_keywords),
                ("backfill_limit", backfill_limit),
                ("rss_fallback", rss_fallback),
                ("canonical_show_group", canonical_show_group),
            ):
                if value is not None:
                    existing[key] = value
            policy = normalize_subscription_policy(existing)
            if "pre_triage_before_asr" not in existing:
                policy.pop("pre_triage_before_asr")
            existing.update(policy)
            existing["last_checked_at"] = now
            updated_subs = [
                existing if s["sub_id"] == existing["sub_id"] else s for s in subs
            ]
            _save_subscriptions_raw(vault, updated_subs)
            sub_record = existing
            created = False
        else:
            base_id = f"sub-{prefix}-{_slugify(slug_base, max_len=28)}"
            used_ids = {str(s.get("sub_id")) for s in subs}
            sub_id = base_id
            if sub_id in used_ids:
                sub_id = f"{base_id}-{sha256_bytes(info['resolved_feed_url'].encode('utf-8'))[:6]}"
            sub_record = {
                "sub_id": sub_id,
                "kind": info["kind"],
                "name": (name or info["name"]).strip(),
                "target": info["target"],
                "resolved_feed_url": info["resolved_feed_url"],
                "topic_id": link_topic,
                "query": info.get("query"),
                "categories": info.get("categories") or [],
                "created_at": now,
                "last_checked_at": now,
                "seen_item_ids": [],
                "mode": mode or "notify",
                "auto_since": auto_since if auto_since is not None else now[:10],
                "min_duration_seconds": (
                    min_duration_seconds
                    if min_duration_seconds is not None
                    else (
                        0
                        if info["kind"] in {"research_topic", "ir_rss"}
                        else DEFAULT_MIN_DURATION_SECONDS
                    )
                ),
                "exclude_keywords": exclude_keywords or [],
                "backfill_limit": (
                    backfill_limit
                    if backfill_limit is not None
                    else DEFAULT_BACKFILL_LIMIT
                ),
            }
            if region or detected_region:
                sub_record["region"] = region or detected_region
            if rss_fallback is not None:
                sub_record["rss_fallback"] = rss_fallback
            if canonical_show_group is not None:
                sub_record["canonical_show_group"] = canonical_show_group
            sub_record = normalize_subscription_policy(sub_record)
            sub_record.pop("pre_triage_before_asr")
            subs.append(sub_record)
            _save_subscriptions_raw(vault, subs)
            created = True

    recent_items = []
    for idx, item in enumerate(info["items"][:limit], start=1):
        status, captured_id = _episode_capture(item, statuses, aliases, explicit_guids)
        entry = {"index": idx, **item, "already_captured": status == "captured"}
        if captured_id != item["source_id"]:
            entry["captured_source_id"] = captured_id
        recent_items.append(entry)
    suggestions = _show_group_suggestions(sub_record, subs)
    return {
        "created": created,
        "subscription": sub_record,
        "recent_items": recent_items,
        **({"show_group_suggestions": suggestions} if suggestions else {}),
        **_discovery_fields(info),
    }


def update_subscription_policy(
    vault: Vault,
    sub_id: str,
    *,
    mode: str | None = None,
    auto_since: str | None = None,
    clear_auto_since: bool = False,
    min_duration_seconds: int | None = None,
    exclude_keywords: list[str] | None = None,
    backfill_limit: int | None = None,
    region: str | None = None,
    rss_fallback: str | None = None,
    canonical_show_group: str | None = None,
    include_shorts: bool = False,
) -> dict[str, Any]:
    """Update explicitly supplied subscription policy fields."""
    with vault.write_lock():
        subs = _load_subscriptions_raw(vault)
        target = next((item for item in subs if item.get("sub_id") == sub_id), None)
        if target is None:
            raise WikiError(
                ErrorCode.INVALID_INPUT, f"Subscription not found: {sub_id}"
            )
        if mode is not None:
            target["mode"] = mode
        if clear_auto_since:
            target["auto_since"] = None
        elif auto_since is not None:
            target["auto_since"] = auto_since
        if min_duration_seconds is not None:
            target["min_duration_seconds"] = min_duration_seconds
        if exclude_keywords is not None:
            target["exclude_keywords"] = exclude_keywords
        if backfill_limit is not None:
            target["backfill_limit"] = backfill_limit
        if region is not None:
            target["region"] = region
        if rss_fallback is not None:
            target["rss_fallback"] = rss_fallback
        if canonical_show_group is not None:
            target["canonical_show_group"] = canonical_show_group
        policy = normalize_subscription_policy(target)
        if "pre_triage_before_asr" not in target:
            policy.pop("pre_triage_before_asr")
        target.update(policy)
        _save_subscriptions_raw(vault, subs)
        return dict(target)


def remove_subscription(vault: Vault, sub_id: str) -> dict[str, Any]:
    """Unsubscribe from a feed without deleting any captured sources or wiki pages."""
    with vault.write_lock():
        subs = _load_subscriptions_raw(vault)
        kept = [s for s in subs if s.get("sub_id") != sub_id]
        if len(kept) == len(subs):
            raise WikiError(
                ErrorCode.INVALID_INPUT,
                f"Subscription not found: {sub_id}",
                repair_hints={"available_sub_ids": [s.get("sub_id") for s in subs]},
            )
        _save_subscriptions_raw(vault, kept)
    return {"removed": sub_id, "remaining_count": len(kept)}


def check_subscriptions(
    vault: Vault,
    *,
    sub_id: str | None = None,
    limit: int = 10,
    mark_seen: bool = False,
    fetcher: HttpFetcher | None = None,
    discovery_cooldowns: dict[str, str] | None = None,
    now_iso: str | None = None,
    staged: bool = False,
    deferred_sub_ids: set[str] | None = None,
    can_start=None,
    include_shorts: bool = False,
) -> dict[str, Any]:
    """Check one or all subscriptions for new uncaptured items."""
    subs = _load_subscriptions_raw(vault)
    targets = [s for s in subs if s.get("sub_id") == sub_id] if sub_id else list(subs)
    if sub_id and not targets:
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            f"Subscription not found: {sub_id}",
            repair_hints={"available_sub_ids": [s.get("sub_id") for s in subs]},
        )

    statuses = _source_capture_statuses(vault)
    aliases = _apple_capture_aliases(vault) if any(sub.get("kind") == "podcast_rss" for sub in targets) else {}
    results: list[dict[str, Any]] = []
    total_new = 0
    seen_updates: dict[str, list[str]] = {}
    checked_at = now_iso or utc_now_iso()
    cooldowns = discovery_cooldowns
    if cooldowns is None:
        cooldowns = _read_bilibili_cooldowns(vault) if any(sub.get("kind") == "bilibili_channel" for sub in targets) else {}
    requested_native_bilibili = False

    for sub in targets:
        sid = str(sub["sub_id"])
        if can_start is not None and not can_start():
            break
        if sid in (deferred_sub_ids or ()):
            continue
        kind = str(sub["kind"])
        seen_set = set(sub.get("seen_item_ids") or [])
        apple = parse_apple_podcast_url(str(sub.get("target") or "")) if kind == "podcast_rss" else None
        try:
            if kind == "youtube_channel":
                sub_include_shorts = include_shorts or (sub.get("min_duration_seconds") == 0)
                info = inspect_youtube_channel(
                    sub["target"],
                    limit=limit,
                    fetcher=fetcher,
                    include_shorts=sub_include_shorts,
                )
            elif kind == "bilibili_channel":
                cooldown_until = _active_cooldown(cooldowns, sid, checked_at)
                if fetcher is None and cooldown_until is None:
                    if requested_native_bilibili:
                        time.sleep(random.uniform(0.25, 0.75))
                    requested_native_bilibili = True
                info = _inspect_bilibili_feed(
                    sub["target"], limit=limit, fetcher=fetcher, rss_fallback=sub.get("rss_fallback"),
                    cooldown_until=cooldown_until,
                )
            elif kind in {"podcast_rss", "ir_rss"}:
                info = inspect_podcast_feed(
                    sub.get("resolved_feed_url") or sub["target"],
                    limit=limit, fetcher=fetcher, expect_ir=kind == "ir_rss",
                    region=sub.get("region"), apple_origin=apple is not None,
                    apple_fallback_url=sub["target"] if apple else None,
                    include_sync_snapshot=staged,
                )
            elif kind == "research_topic":
                info = inspect_research_topic(
                    str(sub.get("query") or sub["name"]),
                    categories=sub.get("categories") or [],
                    limit=limit,
                    fetcher=fetcher,
                )
            else:
                raise WikiError(ErrorCode.INVALID_INPUT, f"Unsupported subscription kind: {kind}")

            legacy_feed_hash = ""
            if info["kind"] == "ir_rss" and seen_set:
                legacy_feed_hash = sha256_bytes(info["resolved_feed_url"].encode("utf-8"))[:8]
            items_out: list[dict[str, Any]] = []
            new_items: list[dict[str, Any]] = []
            explicit_guids = set(info.get("_explicit_guids", ()))
            for idx, item in enumerate(info["items"][:limit], start=1):
                src_id = item["source_id"]
                capture_status, captured_id = _episode_capture(item, statuses, aliases, explicit_guids)
                already_cap = capture_status == "captured"
                was_seen = src_id in seen_set or (
                    legacy_feed_hash and _rss_entry_source_id(legacy_feed_hash, item["guid"]) in seen_set
                )
                if apple and seen_set and item.get("guid") in explicit_guids:
                    guid_hash = sha256_bytes(item["guid"].encode("utf-8"))[:10]
                    was_seen = was_seen or f"apple-{apple[0]}-{guid_hash}" in seen_set
                is_new = not (already_cap or was_seen)
                enriched = episode_display_fields(item, idx, capture_status)
                enriched["is_new"] = is_new
                if captured_id != src_id:
                    enriched["captured_source_id"] = captured_id
                items_out.append(enriched)
                if is_new:
                    new_items.append(enriched)
            total_new += len(new_items)
            if mark_seen:
                seen_updates[sid] = [it["source_id"] for it in items_out]
            results.append(
                {
                    "sub_id": sid,
                    "kind": info["kind"],
                    "name": sub["name"],
                    "topic_id": sub.get("topic_id"),
                    "ask_subscribe": False,
                    "ok": True,
                    **({"canonical_show_group": sub["canonical_show_group"]} if sub.get("canonical_show_group") else {}),
                    "new_count": len(new_items),
                    "new_items": new_items,
                    "items": items_out,
                    **_discovery_fields(info),
                }
            )
        except WikiError as exc:
            results.append(
                {
                    "sub_id": sid,
                    "kind": kind,
                    "name": sub["name"],
                    "topic_id": sub.get("topic_id"),
                    "ok": False,
                    "error_code": exc.error_code,
                    "message": exc.message,
                    "repair_hints": exc.repair_hints,
                    **_discovery_fields(exc.repair_hints),
                }
            )

    if mark_seen and targets:
        with vault.write_lock():
            fresh = _load_subscriptions_raw(vault)
            for s in fresh:
                sid = str(s.get("sub_id"))
                if sid in seen_updates:
                    seen = [*(s.get("seen_item_ids") or []), *seen_updates[sid]]
                    s["seen_item_ids"] = list(dict.fromkeys(seen))[-200:]
                    s["last_checked_at"] = checked_at
            _save_subscriptions_raw(vault, fresh)

    return {
        "checked_at": checked_at,
        "checked_count": len(results),
        "total_new_items": total_new,
        "marked_seen": mark_seen,
        "results": results,
    }
