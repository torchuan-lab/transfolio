"""Public RSS / Atom podcast and Apple Podcasts episode capture adapter."""

from __future__ import annotations

import html
import ipaddress
import json
import re
import xml.etree.ElementTree as ET
from contextlib import ExitStack
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import (
    SplitResult,
    parse_qs,
    urlencode,
    urljoin,
    urlparse,
    urlsplit,
)

from ..asr import (
    ASRAdapter,
    TranscriptDocument,
    parse_json3,
    parse_transcript_json,
    parse_vtt_or_srt,
    render_transcript_evidence_md,
    transcribe_audio,
)
from ..errors import ErrorCode, WikiError
from ..vault import atomic_write_bytes, sha256_bytes, sha256_file
from .base import (
    CapturePayload,
    HttpFetcher,
    enrich_network_repair_hints,
    lock_audio_cache,
    safe_http_download,
    safe_http_get,
    transcript_repair_hints,
)

_APPLE_PODCAST_PATH = re.compile(
    r"/(?:(?P<storefront>[a-z]{2})/)?podcast/(?:[^/]+/)?id(?P<show_id>[0-9]+)/?",
    re.IGNORECASE | re.ASCII,
)
_XIAOYUZHOU_RE = re.compile(r"xiaoyuzhoufm\.com/episode/(?P<eid>[a-zA-Z0-9]+)", re.IGNORECASE)
_XIAOYUZHOU_PODCAST_RE = re.compile(r"xiaoyuzhoufm\.com/podcast/(?P<pid>[a-zA-Z0-9]+)", re.IGNORECASE)
_RSS_HINT_RE = re.compile(
    r"(?:rss|feed|podcast|atom|\.xml(?:$|\?)|megaphone\.fm|simplecast\.com|transistor\.fm|omnycontent\.com|podbean\.com|fireside\.fm|captivate\.fm|acast\.com|buzzsprout\.com|anchor\.fm)",
    re.IGNORECASE,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_NEXT_DATA_RE = re.compile(r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', re.IGNORECASE | re.DOTALL)
_XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
_IMAGE_OR_PDF_SUFFIXES = {".gif", ".jpeg", ".jpg", ".pdf", ".png", ".svg", ".webp"}


def parse_xiaoyuzhou_url(url: str) -> str | None:
    """Return episode ID if URL is a Xiaoyuzhou FM episode link."""
    match = _XIAOYUZHOU_RE.search(url.strip())
    return match.group("eid") if match else None


def parse_xiaoyuzhou_podcast_url(url: str) -> str | None:
    """Return podcast ID if URL is a Xiaoyuzhou FM podcast show page link."""
    match = _XIAOYUZHOU_PODCAST_RE.search(url.strip())
    return match.group("pid") if match else None


def xiaoyuzhou_show_repair_hints(pid: str) -> dict[str, str]:
    return {
        "source_id": f"xyz-show-{pid}",
        "failure_category": "xiaoyuzhou_show_not_yet_supported",
        "action": "Open the Xiaoyuzhou show, copy a specific episode URL (https://www.xiaoyuzhoufm.com/episode/...), and capture that URL.",
        "fallback_command": "folio capture <xiaoyuzhou-episode-url>",
    }


def parse_xiaoyuzhou_podcast_show(raw_html: str, pid: str) -> dict[str, Any]:
    """Parse Xiaoyuzhou podcast show title and recent episodes list from __NEXT_DATA__."""
    next_match = _NEXT_DATA_RE.search(raw_html)
    if next_match:
        try:
            data = json.loads(next_match.group(1))
            pod = (((data.get("props") or {}).get("pageProps") or {}).get("podcast")) or {}
            if isinstance(pod, dict) and (pod.get("title") or pod.get("episodes")):
                show_title = str(pod.get("title") or f"小宇宙播客 {pid}").strip()
                raw_eps = pod.get("episodes") or []
                episodes: list[dict[str, Any]] = []
                for ep in raw_eps:
                    if not isinstance(ep, dict):
                        continue
                    eid = str(ep.get("eid") or "").strip()
                    if not eid:
                        continue
                    enclosure = ep.get("enclosure") or {}
                    media = ep.get("media") or {}
                    audio_url = str(enclosure.get("url") or ((media.get("source") or {}).get("url")) or "").strip()
                    dur = ep.get("duration")
                    episodes.append(
                        {
                            "eid": eid,
                            "source_id": f"xyz-{eid}",
                            "title": str(ep.get("title") or f"Episode {eid}").strip(),
                            "url": f"https://www.xiaoyuzhoufm.com/episode/{eid}",
                            "published": str(ep.get("pubDate") or "")[:10],
                            "duration_seconds": float(dur) if isinstance(dur, (int, float)) else None,
                            "audio_url": audio_url,
                            "has_publisher_transcript": False,
                        }
                    )
                return {"pid": pid, "show_title": show_title, "episodes": episodes}
        except ValueError:
            pass
    raise WikiError(
        ErrorCode.FETCH_FAILED,
        f"Unable to extract Xiaoyuzhou podcast show episodes for pid={pid}.",
        stage="parse_feed",
        repair_hints=xiaoyuzhou_show_repair_hints(pid),
    )


class _PodcastPageMetaParser(HTMLParser):
    """Extract alternate RSS <link>, OpenGraph meta tags, and <audio> source URLs from HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rss_links: list[str] = []
        self.og: dict[str, str] = {}
        self.audio_urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "").strip() for k, v in attrs}
        if t == "link":
            rel = amap.get("rel", "").lower()
            ltype = amap.get("type", "").lower()
            href = amap.get("href", "")
            if href and "alternate" in rel and ("rss" in ltype or "atom" in ltype or "xml" in ltype):
                self.rss_links.append(href)
        elif t == "meta":
            prop = (amap.get("property") or amap.get("name") or "").lower()
            content = amap.get("content", "")
            if prop and content:
                self.og.setdefault(prop, content)
        elif t in ("audio", "source") and amap.get("src"):
            self.audio_urls.append(amap["src"])


def _discover_rss_link(raw_html: str, base_url: str) -> str | None:
    parser = _PodcastPageMetaParser()
    parser.feed(raw_html)
    if parser.rss_links:
        try:
            resolved = urljoin(base_url, parser.rss_links[0])
            return resolved if urlsplit(resolved).scheme.lower() in {"http", "https"} else None
        except ValueError:
            return None
    return None


def _parse_xiaoyuzhou_episode(raw_html: str, eid: str) -> dict[str, Any]:
    """Parse Xiaoyuzhou episode metadata and audio URL from __NEXT_DATA__ or OG meta tags."""
    parser = _PodcastPageMetaParser()
    parser.feed(raw_html)
    cover_url = parser.og.get("og:image")
    next_match = _NEXT_DATA_RE.search(raw_html)
    if next_match:
        try:
            data = json.loads(next_match.group(1))
            ep = (((data.get("props") or {}).get("pageProps") or {}).get("episode")) or {}
            if isinstance(ep, dict) and (ep.get("title") or ep.get("enclosure")):
                podcast = ep.get("podcast") or {}
                enclosure = ep.get("enclosure") or {}
                media = ep.get("media") or {}
                audio_url = str(enclosure.get("url") or ((media.get("source") or {}).get("url")) or "").strip()
                dur = ep.get("duration")
                return {
                    "title": str(ep.get("title") or f"Xiaoyuzhou Episode {eid}").strip(),
                    "show_title": str(podcast.get("title") or "小宇宙播客").strip(),
                    "guid": str(ep.get("eid") or eid),
                    "pub_date": str(ep.get("pubDate") or "")[:19],
                    "duration_seconds": float(dur) if isinstance(dur, (int, float)) else None,
                    "description": _strip_html(str(ep.get("shownotes") or ep.get("description") or "")),
                    "shownotes": str(ep.get("shownotes") or ep.get("description") or ""),
                    "audio_url": audio_url,
                    "cover_url": cover_url,
                }
        except ValueError:
            pass

    audio_url = parser.og.get("og:audio") or (parser.audio_urls[0] if parser.audio_urls else "")
    title = parser.og.get("og:title") or f"Xiaoyuzhou Episode {eid}"
    return {
        "title": title,
        "show_title": parser.og.get("og:site_name") or "小宇宙播客",
        "guid": eid,
        "pub_date": "",
        "duration_seconds": None,
        "description": parser.og.get("og:description") or parser.og.get("description") or "",
        "shownotes": parser.og.get("og:description") or parser.og.get("description") or "",
        "audio_url": audio_url,
        "cover_url": cover_url,
    }


def default_http_get(url: str, timeout: int = 30) -> bytes:
    """HTTP GET with explicit timeout and user-agent."""

    return safe_http_get(url, timeout, headers={"User-Agent": "knowledge-wiki/0.1 (+local-research)"})


def _apple_podcast_link(url: str) -> tuple[re.Match[str], SplitResult] | None:
    try:
        parsed = urlsplit(url.strip())
        if (
            parsed.scheme not in {"http", "https"}
            or parsed.hostname != "podcasts.apple.com"
            or parsed.username is not None
            or parsed.port not in (None, 443 if parsed.scheme == "https" else 80)
        ):
            return None
    except ValueError:
        return None
    match = _APPLE_PODCAST_PATH.fullmatch(parsed.path)
    return (match, parsed) if match else None


def parse_apple_podcast_url(url: str) -> tuple[str, str | None] | None:
    """Return (show_id, episode_track_id) for an Apple Podcasts URL."""
    link = _apple_podcast_link(url)
    if link is None:
        return None
    match, parsed = link
    episode_ids = parse_qs(parsed.query, keep_blank_values=True).get("i")
    episode_id = episode_ids[0] if episode_ids else None
    if episode_ids and (
        len(set(episode_ids)) != 1 or re.fullmatch(r"[0-9]+", episode_ids[0]) is None
    ):
        return None
    return match.group("show_id"), episode_id


def parse_apple_storefront(url: str) -> str | None:
    """Return the country code encoded in an Apple Podcasts URL."""
    link = _apple_podcast_link(url)
    if link and (country := link[0].group("storefront")):
        return country.lower()
    return None


def _apple_feed_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    url = value.strip()
    if any(char.isspace() or ord(char) < 32 for char in url):
        return None
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").rstrip(".")
        if (
            parsed.scheme not in {"http", "https"}
            or not host
            or parsed.username is not None
            or host == "localhost"
            or host.endswith(".localhost")
            or parsed.port == 0
        ):
            return None
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return url
        return url if address.is_global and not address.is_multicast else None
    except ValueError:
        return None


def lookup_apple_podcast(
    url: str,
    *,
    fetcher: HttpFetcher,
    region: str | None = None,
    episodes: bool = False,
) -> dict[str, Any]:
    """Resolve a public Apple Podcasts feed without changing episode identity."""
    apple = parse_apple_podcast_url(url)
    if apple is None:
        raise WikiError(ErrorCode.INVALID_INPUT, "Not a valid Apple Podcasts URL.", stage="apple_lookup")
    show_id, episode_id = apple
    if region is not None:
        if not isinstance(region, str) or re.fullmatch(r"[A-Za-z]{2}", region.strip()) is None:
            raise WikiError(ErrorCode.INVALID_INPUT, "Apple Podcasts region must be a two-letter country code.")
        region = region.strip().lower()
    regions = dict.fromkeys(filter(None, (parse_apple_storefront(url), region, "us")))
    entity, limit = ("podcastEpisode", 200) if episodes else ("podcast", 1)
    found_feed = False
    for country in regions:
        query = urlencode({"id": show_id, "entity": entity, "limit": limit, "country": country})
        lookup_url = f"https://itunes.apple.com/lookup?{query}"
        try:
            payload = json.loads(fetcher(lookup_url, 25))
            results = payload.get("results") if isinstance(payload, dict) else None
            if not isinstance(results, list) or any(not isinstance(item, dict) for item in results):
                raise ValueError("Apple Podcasts lookup returned malformed results.")
        except Exception as exc:
            raise WikiError(
                ErrorCode.FETCH_FAILED,
                f"Failed to resolve Apple Podcasts show id={show_id}: {exc}",
                stage="apple_lookup",
                repair_hints=enrich_network_repair_hints({"lookup_url": lookup_url}, exc, target_url=url),
            ) from exc

        for show in results:
            if show.get("wrapperType") == "podcastEpisode" or show.get("kind") == "podcast-episode":
                continue
            identities = [
                str(show[key]) for key in ("collectionId", "trackId")
                if show.get(key) is not None
            ]
            if identities and show_id not in identities:
                continue
            feed_url = _apple_feed_url(show.get("feedUrl"))
            if feed_url is None:
                continue
            found_feed = True
            episode = None
            if episodes and episode_id:
                episode = next(
                    (
                        item for item in results
                        if str(item.get("trackId")) == episode_id
                        and str(item.get("collectionId", show_id)) == show_id
                        and any(
                            isinstance(item.get(key), str) and item[key].strip()
                            for key in ("episodeGuid", "trackName")
                        )
                    ),
                    None,
                )
                if episode is None:
                    break
            return {
                "show_id": show_id,
                "episode_id": episode_id,
                "resolved_feed_url": feed_url,
                "region": country,
                "results": results,
                "show": show,
                "episode": episode,
            }
    if found_feed and episodes and episode_id:
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            f"Apple Podcasts lookup did not return the requested episode id={episode_id}.",
            stage="apple_lookup",
            repair_hints={"action": "Use the publisher RSS feed and select the exact episode."},
        )
    raise WikiError(
        ErrorCode.FETCH_FAILED,
        f"Apple Podcasts show id={show_id} does not expose a public RSS feedUrl.",
        stage="apple_lookup",
        repair_hints={"action": "Provide the public RSS feed URL or import transcript via `folio import`."},
    )


def parse_apple_lookup_episodes(
    lookup: dict[str, Any],
    *,
    include_cover: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """Convert Apple iTunes Lookup podcastEpisode results into normalized episode dicts."""
    show = lookup.get("show") or {}
    show_id = str(lookup.get("show_id") or "")
    region = str(lookup.get("region") or "us").strip().lower() or "us"
    show_title = (
        str(show.get("collectionName") or show.get("trackName") or "").strip()
        or "Untitled Podcast"
    )
    show_cover = (
        _apple_feed_url(show.get("artworkUrl600") or show.get("artworkUrl100")) or ""
        if include_cover
        else ""
    )
    episodes: list[dict[str, Any]] = []
    for item in lookup.get("results") or []:
        if not isinstance(item, dict):
            continue
        if item.get("wrapperType") != "podcastEpisode" and item.get("kind") != "podcast-episode":
            continue
        if show_id and item.get("collectionId") is not None and str(item["collectionId"]) != show_id:
            continue
        title = str(item.get("trackName") or "").strip() or "(untitled)"
        raw_guid = item.get("episodeGuid")
        explicit_guid = isinstance(raw_guid, str) and bool(raw_guid.strip())
        raw_track_id = item.get("trackId")
        track_id = (
            str(raw_track_id).strip()
            if raw_track_id is not None and re.fullmatch(r"[0-9]+", str(raw_track_id).strip())
            else ""
        )
        guid = raw_guid.strip() if explicit_guid else (track_id or title)
        audio_url = _apple_feed_url(item.get("episodeUrl") or item.get("previewUrl")) or ""
        ext = str(item.get("episodeFileExtension") or "").strip().lower()
        audio_type = (
            "audio/mp4"
            if ext in {"m4a", "mp4"}
            else "audio/mpeg"
            if ext == "mp3"
            else "audio/ogg"
            if ext in {"ogg", "opus"}
            else ""
        )
        duration_ms = item.get("trackTimeMillis")
        duration_seconds = (
            round(float(duration_ms) / 1000.0, 3)
            if isinstance(duration_ms, (int, float))
            and not isinstance(duration_ms, bool)
            and duration_ms > 0
            else None
        )
        shownotes = str(item.get("description") or item.get("shortDescription") or "").strip()
        description = _strip_html(shownotes)
        pub_date = str(item.get("releaseDate") or "").strip()
        apple_ep_url = (
            f"https://podcasts.apple.com/{region}/podcast/id{show_id}?i={track_id}"
            if show_id and track_id
            else (_apple_feed_url(item.get("trackViewUrl")) or "")
        )
        entry: dict[str, Any] = {
            "title": title,
            "guid": guid,
            "explicit_guid": explicit_guid,
            "link": apple_ep_url,
            "pub_date": pub_date,
            "description": description,
            "shownotes": shownotes,
            "language": "",
            "duration_seconds": duration_seconds,
            "audio_url": audio_url,
            "audio_type": audio_type,
            "transcript_urls": [],
            "apple_track_id": track_id,
        }
        if include_cover:
            ep_cover = (
                _apple_feed_url(
                    item.get("artworkUrl600")
                    or item.get("artworkUrl160")
                    or item.get("artworkUrl100")
                )
                or ""
            )
            entry.update(episode_cover=ep_cover, show_cover=show_cover)
        episodes.append(entry)
    return show_title, episodes


def _strip_html(raw: str) -> str:
    return " ".join(html.unescape(_HTML_TAG_RE.sub(" ", raw)).split()).strip()


def _parse_duration_seconds(raw: str) -> float | None:
    text = raw.strip()
    if not text:
        return None
    if text.isdigit():
        return float(int(text))
    parts = text.split(":")
    try:
        if len(parts) == 3:
            return float(int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2]))
        if len(parts) == 2:
            return float(int(parts[0]) * 60 + float(parts[1]))
    except ValueError:
        return None
    return None


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _child_text(elem: ET.Element, *names: str) -> str:
    targets = {n.lower() for n in names}
    for child in elem:
        if _local_tag(child.tag) in targets and child.text:
            val = child.text.strip()
            if val:
                return val
    return ""


def _rss_url(base: str, reference: str) -> str:
    try:
        resolved = urljoin(base, reference)
        if urlsplit(resolved).scheme.lower() not in {"http", "https"}:
            return ""
    except ValueError:
        return ""
    return resolved


def _rss_cover_url(element: ET.Element, base_url: str) -> str:
    for child in element:
        name = _local_tag(child.tag)
        if name in {"image", "logo", "icon"}:
            reference = child.get("href") or _child_text(child, "url") or child.text or ""
            child_base = _rss_url(base_url, child.get(_XML_BASE, "")) or base_url
            if reference.strip() and (url := _rss_url(child_base, reference.strip())):
                return url
    return ""


def _parse_rss_episodes(
    xml_bytes: bytes, *, base_url: str = "", include_cover: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    """Parse RSS 2.0 or Atom feed into (show_title, episodes[])."""
    root = ET.fromstring(xml_bytes)
    if _local_tag(root.tag) not in {"rss", "rdf", "feed"}:
        raise ET.ParseError("Response is not an RSS or Atom feed.")
    channel = None
    for child in root:
        if _local_tag(child.tag) == "channel":
            channel = child
            break
    container = channel if channel is not None else root
    feed_base = _rss_url(base_url, root.get(_XML_BASE, "")) or base_url
    if channel is not None:
        feed_base = _rss_url(feed_base, channel.get(_XML_BASE, "")) or feed_base
    show_title = _child_text(container, "title") or "Untitled Podcast"
    feed_language = _child_text(container, "language") or container.attrib.get("{http://www.w3.org/XML/1998/namespace}lang", "")
    show_cover = _rss_cover_url(container, feed_base) if include_cover else ""

    episodes: list[dict[str, Any]] = []
    for elem in container:
        if _local_tag(elem.tag) not in ("item", "entry"):
            continue
        title = _child_text(elem, "title") or "(untitled)"
        guid = _child_text(elem, "guid", "id")
        entry_base = _rss_url(feed_base, elem.get(_XML_BASE, "")) or feed_base
        link = ""
        link_reference = ""
        pub_date = _child_text(elem, "pubdate", "published") or _child_text(elem, "date", "updated")
        shownotes = (_child_text(elem, "encoded") or _child_text(elem, "content")
                     or _child_text(elem, "description", "summary"))
        description = _strip_html(shownotes)
        duration_raw = _child_text(elem, "duration")
        duration_seconds = _parse_duration_seconds(duration_raw)

        audio_url = ""
        audio_type = ""
        audio_reference = ""
        pdf_url = ""
        transcript_urls: list[dict[str, str]] = []
        for child in elem:
            lt = _local_tag(child.tag)
            rel = child.get("rel", "alternate").lower()
            child_base = _rss_url(entry_base, child.get(_XML_BASE, "")) or entry_base
            if lt == "link" and rel == "alternate" and not link:
                link_reference = (child.get("href") or child.text or "").strip()
                if link_reference:
                    link = _rss_url(child_base, link_reference)
            if lt == "enclosure" or (lt == "link" and rel == "enclosure"):
                ref = (child.get("url") or child.get("href") or "").strip()
                resolved = _rss_url(child_base, ref) if ref else ""
                if not resolved:
                    continue
                media_type = child.get("type", "").strip()
                mime = media_type.partition(";")[0].strip().lower()
                suffix = Path(urlparse(resolved).path).suffix.lower()
                if mime == "application/pdf" or suffix == ".pdf":
                    pdf_url = pdf_url or resolved
                elif not audio_url and suffix not in _IMAGE_OR_PDF_SUFFIXES and (
                    mime.startswith(("audio/", "video/")) or mime in {"", "application/octet-stream", "application/ogg"}
                ):
                    audio_reference = ref
                    audio_url = resolved
                    audio_type = media_type
            elif lt == "transcript" and child.get("url") and (resolved := _rss_url(child_base, child.attrib["url"].strip())):
                transcript_urls.append(
                    {
                        "url": resolved,
                        "type": child.attrib.get("type", "").strip().lower(),
                        "language": child.attrib.get("language", "").strip(),
                    }
                )

        episodes.append(
            {
                "title": title,
                "guid": guid or (link_reference if link else "") or audio_reference or pdf_url or title,
                "explicit_guid": bool(guid),
                "link": link or pdf_url,
                "pub_date": pub_date,
                "description": description,
                "shownotes": shownotes,
                "language": feed_language,
                "duration_seconds": duration_seconds,
                "audio_url": audio_url,
                "audio_type": audio_type,
                "transcript_urls": transcript_urls,
            }
        )
        if include_cover:
            episodes[-1].update(episode_cover=_rss_cover_url(elem, entry_base), show_cover=show_cover)
    return show_title, episodes


def _select_episode(
    episodes: list[dict[str, Any]],
    *,
    episode_hint: str | None = None,
    episode_guid: str | None = None,
    apple_guid: str | None = None,
    apple_title: str | None = None,
) -> dict[str, Any]:
    guid = episode_guid if episode_guid is not None else apple_guid
    if guid:
        for ep in episodes:
            if ep["guid"] == guid:
                return ep
    if episode_guid is not None:
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            "The requested episode GUID is no longer in this feed.",
            stage="select_episode",
            repair_hints={"episode_guid": episode_guid},
        )
    if not episodes:
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            "RSS feed contains no episodes.",
            stage="parse_feed",
        )
    if apple_title:
        norm = apple_title.casefold().strip()
        matching = [ep for ep in episodes if ep["title"].casefold().strip() == norm]
        if len(matching) == 1 and (not apple_guid or not matching[0]["explicit_guid"]):
            return matching[0]
    if apple_guid or apple_title:
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            "The requested Apple Podcasts episode could not be matched uniquely in the RSS feed.",
            stage="select_episode",
        )
    if episode_hint:
        hint = episode_hint.strip()
        for ep in episodes:
            if ep["guid"] == hint:
                return ep
        hint = hint.lower()
        for ep in episodes:
            if hint in ep["guid"].lower() or hint in ep["title"].lower():
                return ep
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            f"No episode matched hint '{episode_hint}'.",
            stage="select_episode",
            repair_hints={"available_titles": [ep["title"] for ep in episodes[:5]]},
        )
    return episodes[0]


def _pick_best_transcript(transcripts: list[dict[str, str]]) -> dict[str, str] | None:
    if not transcripts:
        return None
    priority = ("text/vtt", "application/x-subrip", "application/srt", "application/json", "text/plain")
    for mime in priority:
        for item in transcripts:
            if mime in item.get("type", "") or item["url"].lower().endswith(
                (".vtt", ".srt", ".json", ".json3", ".txt")
            ):
                if mime == "text/vtt" and ".vtt" in item["url"].lower():
                    return item
                if mime in item.get("type", ""):
                    return item
    return transcripts[0]


def _parse_fetched_transcript(
    raw_bytes: bytes,
    *,
    transcript_url: str,
    mime_type: str,
    language: str,
    duration_seconds: float | None,
) -> TranscriptDocument:
    text = raw_bytes.decode("utf-8", errors="replace")
    lower_url = transcript_url.lower()
    if "json3" in lower_url:
        return parse_json3(text, language=language, duration_seconds=duration_seconds)
    if "json" in mime_type or lower_url.endswith(".json"):
        return parse_transcript_json(text)
    if "vtt" in mime_type or "srt" in mime_type or lower_url.endswith((".vtt", ".srt")) or "-->" in text:
        return parse_vtt_or_srt(
            text,
            backend="rss-transcript",
            language=language,
            duration_seconds=duration_seconds,
        )
    # Fallback plain-text transcript split by paragraph.
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    from ..asr import TranscriptSegment

    segments = [
        TranscriptSegment(id=idx, start=0.0, end=0.0, text=" ".join(p.split()))
        for idx, p in enumerate(paragraphs, start=1)
    ]
    return TranscriptDocument(
        backend="rss-transcript-text",
        model="publisher",
        language=language,
        segments=segments,
        duration_seconds=duration_seconds,
        warnings=["Publisher transcript lacked timestamps; line numbers remain addressable."],
    )


class RssPodcastAdapter:
    """Capture adapter for public podcast RSS/Atom feeds and Apple Podcasts URLs."""

    name = "rss-podcast"

    def matches(self, url: str) -> bool:
        if parse_apple_podcast_url(url) is not None or parse_xiaoyuzhou_url(url) is not None:
            return True
        parsed = urlparse(url)
        if parsed.scheme in ("http", "https") and _RSS_HINT_RE.search(url):
            return True
        return False

    def capture(
        self,
        url: str,
        *,
        attachments_dir: Path,
        asr_adapter: ASRAdapter | None = None,
        language: str = "auto",
        download_media: bool = False,
        episode_hint: str | None = None,
        episode_guid: str | None = None,
        fetcher: HttpFetcher | None = None,
        apple_region: str | None = None,
        progress_fn: Callable[[str], None] | None = None,
        media_leases: ExitStack | None = None,
    ) -> CapturePayload:
        http_get = fetcher or default_http_get
        xyz_pid = parse_xiaoyuzhou_podcast_url(url)
        if xyz_pid is not None:
            from ..feeds import inspect_podcast_feed

            show = inspect_podcast_feed(url, limit=15, fetcher=fetcher)
            items = show["items"]
            if episode_hint:
                hint = episode_hint.strip().lower()
                matched = next(
                    (it for it in items if hint in str(it.get("eid", "")).lower() or hint in it["title"].lower()),
                    None,
                )
                if matched is None:
                    raise WikiError(
                        ErrorCode.FETCH_FAILED,
                        f"No recent episode in Xiaoyuzhou show '{show['name']}' matched --episode '{episode_hint}'.",
                        stage="select_episode",
                        repair_hints={
                            **xiaoyuzhou_show_repair_hints(xyz_pid),
                            "container_kind": "podcast_rss",
                            "channel_name": show["name"],
                            "target": show["target"],
                            "resolved_feed_url": show["resolved_feed_url"],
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
                payload.metadata["show_target"] = show["target"]
                payload.metadata["show_title"] = show["name"]
                return payload

            raise WikiError(
                ErrorCode.INVALID_INPUT,
                f"'{show['name']}' is a Xiaoyuzhou podcast show page, not a single episode. Pick an episode to capture and ask whether to subscribe.",
                stage="select_episode",
                repair_hints={
                    **xiaoyuzhou_show_repair_hints(xyz_pid),
                    "container_kind": "podcast_rss",
                    "channel_name": show["name"],
                    "target": show["target"],
                    "resolved_feed_url": show["resolved_feed_url"],
                    "recent_episodes": items[:10],
                    "ask_subscribe": True,
                    "recommended_actions": [
                        "Show the user an interactive list of recent_episodes and let them pick one or more episodes.",
                        "Ask the user whether they want to subscribe and track this Xiaoyuzhou show via `folio feed add`.",
                        "Note: Xiaoyuzhou episodes do not include publisher transcripts; use `--asr qwen3-asr` or `folio import` once an episode is chosen.",
                    ],
                },
            )

        xyz_eid = parse_xiaoyuzhou_url(url)
        if xyz_eid is not None:
            try:
                xyz_html = http_get(url, 30).decode("utf-8", errors="replace")
            except Exception as exc:
                raise WikiError(
                    ErrorCode.FETCH_FAILED,
                    f"Failed to fetch Xiaoyuzhou episode {xyz_eid}: {exc}",
                    stage="fetch_episode",
                    partial_artifacts={"source_id": f"xyz-{xyz_eid}"},
                    repair_hints=enrich_network_repair_hints({**transcript_repair_hints(f"xyz-{xyz_eid}"), "episode_url": url}, exc, target_url=url),
                ) from exc
            ep_info = _parse_xiaoyuzhou_episode(xyz_html, xyz_eid)
            show_title = ep_info["show_title"]
            cover = ep_info.get("cover_url")
            episode = {
                "title": ep_info["title"],
                "guid": ep_info["guid"],
                "link": url,
                "pub_date": ep_info["pub_date"],
                "description": ep_info["description"],
                "shownotes": ep_info["shownotes"],
                "duration_seconds": ep_info["duration_seconds"],
                "audio_url": ep_info["audio_url"],
                "audio_type": "audio/mp4",
                "transcript_urls": [],
                "cover_url": _rss_url(url, cover) if cover else "",
            }
            feed_url = url
            source_id = f"xyz-{xyz_eid}"
            audio_url = ep_info["audio_url"]
            canonical_url = url
            return self._finalize_podcast_episode(
                url=url,
                feed_url=feed_url,
                show_title=show_title,
                episode=episode,
                source_id=source_id,
                audio_url=audio_url,
                canonical_url=canonical_url,
                attachments_dir=attachments_dir,
                asr_adapter=asr_adapter,
                language=language,
                download_media=download_media,
                http_get=http_get,
                fetcher=fetcher,
                progress_fn=progress_fn,
                media_leases=media_leases,
            )

        apple_info = parse_apple_podcast_url(url)
        if apple_info is None and _apple_podcast_link(url) is not None:
            raise WikiError(ErrorCode.INVALID_INPUT, "Invalid Apple Podcasts episode ID.", stage="route")
        feed_url = url
        apple_guid: str | None = None
        apple_title: str | None = None
        apple_episode_audio: str | None = None
        apple_episode_cover: str | None = None
        apple_show_cover: str | None = None
        apple_show_id: str | None = None
        apple_episode_id: str | None = None

        apple_lookup: dict[str, Any] | None = None
        rss_fallback_warning: str | None = None
        used_apple_fallback = False

        if apple_info is not None:
            apple_lookup = lookup_apple_podcast(url, fetcher=http_get, region=apple_region, episodes=True)
            apple_show_id, apple_episode_id = apple_lookup["show_id"], apple_lookup["episode_id"]
            feed_url = apple_lookup["resolved_feed_url"]
            show = apple_lookup["show"]
            apple_show_cover = show.get("artworkUrl600") or show.get("artworkUrl100")
            if item := apple_lookup["episode"]:
                guid, title = item.get("episodeGuid"), item.get("trackName")
                apple_guid = guid.strip() if isinstance(guid, str) else None
                apple_title = title.strip() if isinstance(title, str) else None
                apple_episode_audio = _apple_feed_url(item.get("episodeUrl"))
                apple_episode_cover = item.get("artworkUrl600") or item.get("artworkUrl160") or item.get("artworkUrl100")

        try:
            feed_bytes = http_get(feed_url, 30)
            try:
                show_title, episodes = _parse_rss_episodes(feed_bytes, base_url=feed_url, include_cover=True)
            except ET.ParseError:
                show_title, episodes = "", []
            if not episodes:
                # Auto-discover RSS feed if a podcast show HTML/XHTML page was provided.
                discovered = _discover_rss_link(feed_bytes.decode("utf-8", errors="replace"), feed_url)
                if discovered and discovered != feed_url:
                    feed_url = discovered
                    feed_bytes = http_get(feed_url, 30)
                    show_title, episodes = _parse_rss_episodes(feed_bytes, base_url=feed_url, include_cover=True)
                elif not show_title:
                    raise ET.ParseError("Response is not a valid RSS/Atom feed and has no discoverable RSS link.")
        except WikiError:
            raise
        except Exception as exc:
            if apple_lookup is not None:
                fb_title, fb_episodes = parse_apple_lookup_episodes(apple_lookup, include_cover=True)
                if fb_episodes:
                    show_title, episodes = fb_title, fb_episodes
                    used_apple_fallback = True
                    rss_fallback_warning = (
                        f"Publisher RSS feed ({feed_url}) was unavailable ({exc}); "
                        "used Apple Podcasts directory metadata instead."
                    )
                else:
                    raise WikiError(
                        ErrorCode.FETCH_FAILED,
                        f"Failed to fetch or parse RSS feed {feed_url}: {exc}",
                        stage="fetch_feed",
                        repair_hints=enrich_network_repair_hints({"feed_url": feed_url}, exc, target_url=url),
                    ) from exc
            else:
                raise WikiError(
                    ErrorCode.FETCH_FAILED,
                    f"Failed to fetch or parse RSS feed {feed_url}: {exc}",
                    stage="fetch_feed",
                    repair_hints=enrich_network_repair_hints({"feed_url": feed_url}, exc, target_url=url),
                ) from exc

        episode = _select_episode(
            episodes,
            episode_hint=None if apple_episode_id else episode_hint,
            episode_guid=None if apple_episode_id else episode_guid,
            apple_guid=apple_guid or (apple_episode_id if used_apple_fallback else None),
            apple_title=apple_title,
        )
        if apple_episode_id and episode_guid is not None and episode["guid"] != episode_guid:
            raise WikiError(ErrorCode.INVALID_INPUT, "Apple Podcasts episode and RSS GUID do not match.", stage="select_episode")
        episode["cover_url"] = (
            episode.get("episode_cover") or apple_episode_cover or episode.get("show_cover") or apple_show_cover
        )
        audio_url = episode["audio_url"] or apple_episode_audio or ""
        canonical_url = episode["link"] or audio_url or url

        if apple_show_id:
            fallback_track_id = str(episode.get("apple_track_id") or "").strip() if used_apple_fallback else ""
            ep_part = apple_episode_id or fallback_track_id or sha256_bytes(episode["guid"].encode("utf-8"))[:10]
            source_id = f"apple-{apple_show_id}-{ep_part}"
        else:
            feed_hash = sha256_bytes(feed_url.encode("utf-8"))[:8]
            guid_hash = sha256_bytes(episode["guid"].encode("utf-8"))[:10]
            source_id = f"rss-{feed_hash}-{guid_hash}"

        payload = self._finalize_podcast_episode(
            url=url,
            feed_url=feed_url,
            show_title=show_title,
            episode=episode,
            source_id=source_id,
            audio_url=audio_url,
            canonical_url=canonical_url,
            attachments_dir=attachments_dir,
            asr_adapter=asr_adapter,
            language=language,
            download_media=download_media,
            http_get=http_get,
            fetcher=fetcher,
            progress_fn=progress_fn,
            media_leases=media_leases,
        )
        if rss_fallback_warning:
            payload.warnings.insert(0, rss_fallback_warning)
        return payload

    def _finalize_podcast_episode(
        self,
        *,
        url: str,
        feed_url: str,
        show_title: str,
        episode: dict[str, Any],
        source_id: str,
        audio_url: str,
        canonical_url: str,
        attachments_dir: Path,
        asr_adapter: ASRAdapter | None,
        language: str,
        download_media: bool,
        http_get: HttpFetcher,
        fetcher: HttpFetcher | None,
        progress_fn: Callable[[str], None] | None,
        media_leases: ExitStack | None,
    ) -> CapturePayload:
        warnings: list[str] = []
        repair = transcript_repair_hints(source_id)
        partial = {
            "source_id": source_id, "show_title": show_title, "episode_title": episode["title"],
            "feed_url": feed_url, "audio_url": audio_url, "duration_seconds": episode["duration_seconds"],
            "description": episode["description"], "shownotes": episode.get("shownotes", ""),
        }
        attachments: list[dict[str, Any]] = []
        audio_local_path: Path | None = None
        transient_audio: Path | None = None
        audio_audit: dict[str, Any] = {}

        transcript: TranscriptDocument | None = None
        best_transcript = _pick_best_transcript(episode["transcript_urls"])
        if best_transcript is not None:
            try:
                t_bytes = http_get(best_transcript["url"], 30)
                transcript = _parse_fetched_transcript(
                    t_bytes,
                    transcript_url=best_transcript["url"],
                    mime_type=best_transcript.get("type", ""),
                    language=best_transcript.get("language") or episode.get("language") or language,
                    duration_seconds=episode["duration_seconds"],
                )
            except Exception as exc:
                warnings.append(f"Publisher transcript fetch failed ({exc}).")

        needs_asr = not (transcript and transcript.segments) and asr_adapter is not None
        if (download_media or needs_asr) and audio_url:
            ext = Path(urlparse(audio_url).path).suffix or ".mp3"
            if len(ext) > 6:
                ext = ".mp3"
            relative_path = Path("podcasts") / f"{source_id}{ext}"
            audio_local_path = attachments_dir / relative_path
            try:
                if media_leases is not None:
                    cache = lock_audio_cache(attachments_dir, "podcasts", source_id, media_leases)
                    cached = cache / relative_path
                    if cached.is_symlink():
                        raise OSError("ASR audio cache file is a symlink.")
                    if not audio_local_path.is_file():
                        if not download_media:
                            audio_local_path = transient_audio = cached
                        elif cached.is_file():
                            audio_local_path.parent.mkdir(parents=True, exist_ok=True)
                            cached.replace(audio_local_path)
                if not audio_local_path.is_file():
                    if fetcher is None:
                        safe_http_download(
                            audio_url, audio_local_path, progress_fn=progress_fn,
                            headers={"User-Agent": "knowledge-wiki/0.1 (+local-research)"},
                        )
                    else:
                        atomic_write_bytes(audio_local_path, fetcher(audio_url, 120))
                audio_record = {
                    "kind": "audio",
                    "sha256": sha256_file(audio_local_path), "size_bytes": audio_local_path.stat().st_size,
                }
                if transient_audio is None:
                    attachments.append({**audio_record, "url": audio_url, "relative_path": relative_path.as_posix()})
                else:
                    audio_audit["asr_input"] = {**audio_record, "retained": False}
            except WikiError:
                raise
            except Exception as exc:
                raise WikiError(
                    ErrorCode.FETCH_FAILED,
                    f"Failed to download podcast audio from {audio_url}: {exc}",
                    stage="download_audio",
                    partial_artifacts=partial,
                    repair_hints=enrich_network_repair_hints({**repair, "audio_url": audio_url}, exc, target_url=url),
                ) from exc

        if needs_asr and asr_adapter is not None and audio_local_path is not None:
            try:
                transcript = transcribe_audio(
                    asr_adapter, audio_local_path, language=language, duration_seconds=episode["duration_seconds"],
                    progress_fn=progress_fn,
                )
            except WikiError as exc:
                exc.partial_artifacts.update(partial, audio_local_path=str(audio_local_path))
                exc.repair_hints = {**repair, **exc.repair_hints}
                raise

        if transcript is None or not transcript.segments:
            raise WikiError(
                ErrorCode.ASR_UNAVAILABLE,
                f"Episode '{episode['title']}' has no usable publisher transcript or ASR transcript.",
                stage="transcribe",
                partial_artifacts={**partial, "audio_local_path": str(audio_local_path) if audio_local_path else None},
                repair_hints=repair,
            )

        evidence_md = render_transcript_evidence_md(
            title=f"{show_title} — {episode['title']}",
            source_id=source_id,
            canonical_url=canonical_url,
            transcript=transcript,
            extra_meta={
                "show_title": show_title,
                "episode_title": episode["title"],
                "published": episode["pub_date"],
                "feed_url": feed_url,
                "audio_url": audio_url,
            },
        )
        warnings.extend(transcript.computed_warnings())

        return CapturePayload(
            source_id=source_id,
            kind="transcript",
            title=f"{show_title} — {episode['title']}",
            original_url=url,
            canonical_url=canonical_url,
            evidence_md=evidence_md,
            public_safe=True,
            source_revision=episode["guid"],
            transcript=transcript,
            attachments=attachments,
            metadata={
                "show_title": show_title,
                "episode_title": episode["title"],
                "guid": episode["guid"],
                "published": episode["pub_date"],
                "description": episode["description"],
                "shownotes": episode.get("shownotes", ""),
                "language": episode.get("language"),
                "duration_seconds": episode["duration_seconds"],
                "feed_url": feed_url,
                "audio_url": audio_url,
                "asr_backend": transcript.backend,
                "asr_model": transcript.model,
                "_cover_url": episode.get("cover_url"),
                **audio_audit,
            },
            warnings=warnings,
            transient_audio=transient_audio,
        )
