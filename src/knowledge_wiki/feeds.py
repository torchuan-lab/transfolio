"""Subscriptions and discovery for YouTube, podcasts, investor relations, and research topics."""

from __future__ import annotations

import html
import json
import math
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

from .adapters.base import HttpFetcher, enrich_network_repair_hints
from .adapters.rss_podcast import (
    _discover_rss_link,
    _parse_rss_episodes,
    parse_apple_podcast_url,
    parse_xiaoyuzhou_podcast_show,
    parse_xiaoyuzhou_podcast_url,
    parse_xiaoyuzhou_url,
    xiaoyuzhou_show_repair_hints,
)
from .adapters.web_article import web_article_source_id
from .adapters.youtube import _player_duration, _player_from_watch_page, extract_youtube_video_id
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
}
_ARXIV_RESULT_RE = re.compile(r'<li class="arxiv-result">(.*?)</li>', re.DOTALL)
_ARXIV_ABS_LINK_RE = re.compile(r'href="https?://arxiv\.org/abs/(?P<id>(?:\d{4}\.\d{4,5}|[a-z\-]+/\d{7})(?:v\d+)?)"', re.IGNORECASE)
_ARXIV_TITLE_RE = re.compile(r'<p class="title[^"]*">(.*?)</p>', re.DOTALL)
_ARXIV_ABSTRACT_RE = re.compile(r'<span class="abstract-short[^"]*">(.*?)</span>', re.DOTALL)
_ARXIV_TAG_RE = re.compile(r'<span class="tag is-small[^"]*"[^>]*>(.*?)</span>', re.DOTALL)
_ARXIV_SUBMITTED_RE = re.compile(r'Submitted</span>\s*([^;<]+)', re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_IR_FEED_RE = re.compile(
    r"\b(?:investors?|newsroom|press[\s_-]+releases?|sec[\s_-]+filings?|"
    r"businesswire|globenewswire|q4cdn|q4inc|q4web)\b|[/.]ir[/.]",
    re.IGNORECASE,
)
VALID_SUBSCRIPTION_MODES = ("notify", "capture", "digest")
DEFAULT_MIN_DURATION_SECONDS = 300
DEFAULT_BACKFILL_LIMIT = 10


def normalize_subscription_policy(sub: dict[str, Any]) -> dict[str, Any]:
    """Return a validated copy with safe defaults for legacy records."""
    result = dict(sub)
    result.setdefault("mode", "notify")
    if result["mode"] not in VALID_SUBSCRIPTION_MODES:
        raise WikiError(
            ErrorCode.INVALID_INPUT, f"Invalid subscription mode: {result['mode']}"
        )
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
    return result


def _slugify(value: str, *, max_len: int = 36) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:max_len] or "feed"


def _strip_tags(raw: str) -> str:
    return " ".join(html.unescape(_HTML_TAG_RE.sub(" ", raw)).split()).strip()


def default_http_get(url: str, timeout: int = 25) -> bytes:
    """HTTP GET with explicit User-Agent and timeout."""
    req = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
        },
    )
    with urlopen(req, timeout=timeout) as resp:  # noqa: S310 - user-provided public URL
        return resp.read()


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


def _parse_youtube_atom_feed(xml_bytes: bytes, *, limit: int) -> tuple[str, list[dict[str, Any]]]:
    root = ET.fromstring(xml_bytes)
    channel_name = (root.findtext("atom:title", "", _YT_ATOM_NS) or "").strip() or "YouTube Channel"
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
        items.append(
            {
                "source_id": f"youtube-{video_id}",
                "video_id": video_id,
                "title": title,
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "published": published,
                "duration_seconds": None,
            }
        )
        if len(items) >= limit:
            break
    return channel_name, items


def _fill_youtube_durations(items: list[dict[str, Any]], http_get: HttpFetcher, *, live: bool) -> None:
    def get_duration(item: dict[str, Any]) -> float | None:
        try:
            page = http_get(item["url"], 5).decode("utf-8", errors="replace")
            return _player_duration(_player_from_watch_page(page) or {})
        except Exception:
            # Discovery can still render an item when its duration is unavailable.
            return None

    missing = [item for item in items if item.get("duration_seconds") is None]
    if not missing:
        return
    if live:
        with ThreadPoolExecutor(max_workers=4) as pool:
            durations = list(pool.map(get_duration, missing))
    else:
        durations = [get_duration(item) for item in missing]
    for item, duration in zip(missing, durations):
        item["duration_seconds"] = duration


def _ytdlp_flat_playlist(url: str, *, limit: int) -> tuple[str, str | None, list[dict[str, Any]]] | None:
    """Fallback channel/playlist listing via project-managed `yt_dlp` Python library (no host CLI)."""
    try:
        import yt_dlp
    except ImportError:
        return None
    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
        "playlistend": max(1, limit),
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            data = ydl.extract_info(url, download=False)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    name = str(data.get("channel") or data.get("uploader") or data.get("title") or "YouTube Channel").strip()
    channel_id = str(data.get("channel_id") or "").strip() or None
    items: list[dict[str, Any]] = []
    for entry in (data.get("entries") or [])[:limit]:
        if not isinstance(entry, dict):
            continue
        vid = str(entry.get("id") or "").strip()
        if not vid:
            continue
        raw_date = str(entry.get("upload_date") or "").strip()
        published = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}" if len(raw_date) == 8 and raw_date.isdigit() else ""
        items.append(
            {
                "source_id": f"youtube-{vid}",
                "video_id": vid,
                "title": str(entry.get("title") or f"Video {vid}").strip(),
                "url": f"https://www.youtube.com/watch?v={vid}",
                "published": published,
                "duration_seconds": float(entry["duration"]) if isinstance(entry.get("duration"), (int, float)) else None,
            }
        )
    return name, channel_id, items


def inspect_youtube_channel(
    url: str,
    *,
    limit: int = 15,
    fetcher: HttpFetcher | None = None,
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
        try:
            xml_bytes = http_get(feed_url, 25)
            name, items = _parse_youtube_atom_feed(xml_bytes, limit=limit)
            _fill_youtube_durations(items, http_get, live=fetcher is None)
            return {
                "kind": "youtube_channel",
                "name": name,
                "target": url.strip(),
                "resolved_feed_url": feed_url,
                "channel_id": channel_id,
                "playlist_id": playlist_id,
                "items": items,
            }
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
        flat = _ytdlp_flat_playlist(url, limit=limit)
        if flat is not None:
            name, detected_cid, items = flat
            resolved_feed = (
                f"https://www.youtube.com/feeds/videos.xml?channel_id={detected_cid}"
                if detected_cid
                else (feed_url or url.strip())
            )
            return {
                "kind": "youtube_channel",
                "name": name,
                "target": url.strip(),
                "resolved_feed_url": resolved_feed,
                "channel_id": detected_cid or channel_id,
                "playlist_id": playlist_id,
                "items": items,
            }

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


def _rss_entry_source_id(feed_hash: str, guid: str) -> str:
    return f"rss-{feed_hash}-{sha256_bytes(guid.encode('utf-8'))[:10]}"


def inspect_podcast_feed(
    url: str,
    *,
    limit: int = 15,
    fetcher: HttpFetcher | None = None,
    expect_ir: bool = False,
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
            "items": parsed_show["episodes"][:limit],
        }

    apple_info = parse_apple_podcast_url(feed_url)
    apple_show_id: str | None = None

    if apple_info is not None:
        apple_show_id, _ = apple_info
        lookup_url = f"https://itunes.apple.com/lookup?id={apple_show_id}&entity=podcast&limit=1"
        try:
            lookup_data = json.loads(http_get(lookup_url, 25).decode("utf-8", errors="replace"))
        except Exception as exc:
            raise WikiError(
                ErrorCode.FETCH_FAILED,
                f"Failed to resolve Apple Podcasts show id={apple_show_id}: {exc}",
                stage="apple_lookup",
                repair_hints=enrich_network_repair_hints({"lookup_url": lookup_url}, exc, target_url=url),
            ) from exc
        results = lookup_data.get("results") or []
        feed_url = str(results[0].get("feedUrl") or "") if results else ""
        if not feed_url:
            raise WikiError(
                ErrorCode.FETCH_FAILED,
                f"Apple Podcasts show id={apple_show_id} does not expose a public RSS feedUrl.",
                stage="apple_lookup",
            )

    try:
        feed_bytes = http_get(feed_url, 25)
        try:
            show_title, episodes = _parse_rss_episodes(feed_bytes, base_url=feed_url)
        except ET.ParseError:
            show_title, episodes = "", []
        if not episodes:
            discovered = _discover_rss_link(feed_bytes.decode("utf-8", errors="replace"), feed_url)
            if discovered and discovered != feed_url:
                feed_url = discovered
                feed_bytes = http_get(feed_url, 25)
                show_title, episodes = _parse_rss_episodes(feed_bytes, base_url=feed_url)
            elif not show_title:
                raise ET.ParseError("No RSS feed found at URL.")
    except WikiError:
        raise
    except Exception as exc:
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            f"Failed to fetch RSS/Atom feed {feed_url}: {exc}",
            stage="fetch_feed",
            repair_hints=enrich_network_repair_hints({"feed_url": feed_url}, exc, target_url=url),
        ) from exc

    previews = {} if apple_show_id else _ir_article_previews(episodes, show_title)
    ir_feed_label = bool(_IR_FEED_RE.search(f"{show_title} {feed_url}"))
    is_ir = not apple_show_id and (
        expect_ir
        or (ir_feed_label and (not episodes or bool(previews)))
        or any("earnings_context" in item for item in previews.values())
    )
    feed_hash = sha256_bytes(feed_url.encode("utf-8"))[:8]
    items: list[dict[str, Any]] = []
    direct_links: set[str] = set()
    for ep in episodes:
        if len(items) >= limit:
            break
        if is_ir and not (ep["audio_url"] or ep["transcript_urls"]):
            if (preview := previews.get(ep["link"])) is not None and ep["link"] not in direct_links:
                items.append(preview)
                direct_links.add(ep["link"])
            continue
        if apple_show_id:
            guid_hash = sha256_bytes(ep["guid"].encode("utf-8"))[:10]
            source_id = f"apple-{apple_show_id}-{guid_hash}"
        else:
            source_id = _rss_entry_source_id(feed_hash, ep["guid"])
        item = {
            "source_id": source_id,
            "guid": ep["guid"],
            "title": ep["title"],
            "url": feed_url,
            "episode_hint": ep["title"],
            "published": ep["pub_date"],
            "duration_seconds": ep["duration_seconds"],
            "has_publisher_transcript": bool(ep["transcript_urls"]),
        }
        if is_ir:
            item.update(_ir_item_details(ep, show_title, ep["link"] or feed_url))
        items.append(item)
    return {
        "kind": "ir_rss" if is_ir else "podcast_rss",
        "name": show_title or "Podcast Feed",
        "target": url.strip(),
        "resolved_feed_url": feed_url,
        "items": items,
    }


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
        abs_m = _ARXIV_ABSTRACT_RE.search(block)
        abstract_preview = _strip_tags(abs_m.group(1)).removesuffix("▽ More").strip() if abs_m else ""
        sub_m = _ARXIV_SUBMITTED_RE.search(block)
        submitted = _strip_tags(sub_m.group(1)) if sub_m else ""
        items.append(
            {
                "source_id": f"arxiv-{base_id.replace('/', '-')}",
                "arxiv_id": base_id,
                "title": title,
                "url": f"https://arxiv.org/abs/{base_id}",
                "published": submitted,
                "categories": tags,
                "abstract_preview": abstract_preview[:240],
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
    try:
        raw_html = http_get(search_url, 25).decode("utf-8", errors="replace")
        items = _parse_arxiv_search_html(raw_html, categories=cats, limit=limit)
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
        "resolved_feed_url": search_url,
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


def _captured_source_ids(vault: Vault) -> set[str]:
    return {source_id for source_id, status in _source_capture_statuses(vault).items() if status == "captured"}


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
    return {
        **item,
        "index": index,
        "duration_display": format_duration_display(duration),
        "is_short_clip": is_short_clip_duration(duration),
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


def list_episodes(
    vault: Vault,
    url: str,
    *,
    limit: int = 10,
    fetcher: HttpFetcher | None = None,
) -> dict[str, Any]:
    """Inspect recent YouTube videos or public RSS/Atom entries without writing to the Vault."""
    existing_sub = find_matching_subscription(vault, target=url, resolved_feed_url=url)
    if is_youtube_channel_or_playlist_url(url):
        info = inspect_youtube_channel(url, limit=limit, fetcher=fetcher)
    else:
        info = inspect_podcast_feed(
            url,
            limit=limit,
            fetcher=fetcher,
            expect_ir=bool(existing_sub and existing_sub.get("kind") == "ir_rss"),
        )

    statuses = _source_capture_statuses(vault)
    existing_sub = existing_sub or find_matching_subscription(
        vault,
        target=info["target"],
        resolved_feed_url=info["resolved_feed_url"],
    )
    enriched_items = [
        episode_display_fields(item, idx, statuses.get(item["source_id"], "uncaptured"))
        for idx, item in enumerate(info["items"], start=1)
    ]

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
    }


def list_subscriptions(vault: Vault) -> list[dict[str, Any]]:
    """List all configured subscriptions (read-only)."""
    return [normalize_subscription_policy(sub) for sub in _load_subscriptions_raw(vault)]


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

    if query:
        info = inspect_research_topic(
            query, categories=categories, limit=limit, fetcher=fetcher
        )
        prefix = "topic"
        slug_base = query
    else:
        assert url is not None
        if is_youtube_channel_or_playlist_url(url):
            info = inspect_youtube_channel(url, limit=limit, fetcher=fetcher)
            prefix = "yt"
            slug_base = info["name"]
        else:
            info = inspect_podcast_feed(url, limit=limit, fetcher=fetcher)
            prefix = "ir" if info["kind"] == "ir_rss" else "pod"
            slug_base = info["name"]

    captured = _captured_source_ids(vault)
    now = utc_now_iso()

    with vault.write_lock():
        subs = _load_subscriptions_raw(vault)
        existing = find_matching_subscription(
            vault,
            target=info["target"],
            resolved_feed_url=info["resolved_feed_url"],
            query=info.get("query"),
        )
        if existing is not None:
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
            ):
                if value is not None:
                    existing[key] = value
            existing.update(normalize_subscription_policy(existing))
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
            sub_record = normalize_subscription_policy(sub_record)
            subs.append(sub_record)
            _save_subscriptions_raw(vault, subs)
            created = True

    recent_items = [
        {"index": idx, **item, "already_captured": item["source_id"] in captured}
        for idx, item in enumerate(info["items"][:limit], start=1)
    ]
    return {
        "created": created,
        "subscription": sub_record,
        "recent_items": recent_items,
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
        target.update(normalize_subscription_policy(target))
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
    results: list[dict[str, Any]] = []
    total_new = 0
    seen_updates: dict[str, list[str]] = {}
    checked_at = utc_now_iso()

    for sub in targets:
        sid = str(sub["sub_id"])
        kind = str(sub["kind"])
        seen_set = set(sub.get("seen_item_ids") or [])
        try:
            if kind == "youtube_channel":
                info = inspect_youtube_channel(sub["target"], limit=limit, fetcher=fetcher)
            elif kind in {"podcast_rss", "ir_rss"}:
                info = inspect_podcast_feed(
                    sub["resolved_feed_url"] or sub["target"],
                    limit=limit, fetcher=fetcher, expect_ir=kind == "ir_rss",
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
            for idx, item in enumerate(info["items"][:limit], start=1):
                src_id = item["source_id"]
                capture_status = statuses.get(src_id, "uncaptured")
                already_cap = capture_status == "captured"
                was_seen = src_id in seen_set or (
                    legacy_feed_hash and _rss_entry_source_id(legacy_feed_hash, item["guid"]) in seen_set
                )
                is_new = not (already_cap or was_seen)
                enriched = episode_display_fields(item, idx, capture_status)
                enriched["is_new"] = is_new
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
                    "new_count": len(new_items),
                    "new_items": new_items,
                    "items": items_out,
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
