"""Cross-platform automated subscription synchronization."""

from __future__ import annotations

import contextlib
import ctypes
import glob
import json
import math
import os
import platform
import re
import shutil
import subprocess
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Iterator
from urllib.error import HTTPError

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None

from .asr import read_vault_asr_config, resolve_asr_adapter
from .capture import (
    _partial_failure_diagnostic,
    capture_url,
    ready_capture,
    record_alternate_url,
    safe_alternate_url,
)
from .clippings import scan_clippings
from .errors import ErrorCode, WikiError
from .feeds import (
    VALID_SUBSCRIPTION_MODES,
    check_subscriptions,
    list_subscriptions,
    normalize_subscription_policy,
)
from .privacy import effective_source_privacy_by_id
from .vault import (
    Vault,
    assert_no_plaintext_secrets,
    atomic_write_json,
    atomic_write_text,
    read_vault_config,
    sha256_bytes,
    utc_now_iso,
)

DEFAULT_MAX_ITEMS_PER_RUN = 3
DEFAULT_MAX_ASR_MINUTES = 180
DEFAULT_MAX_RETRIES = 3
BACKOFF_SECONDS = (1800, 7200, 28800)
STAGED_BACKOFF_SECONDS = (1800, 7200, 21600, 86400)
MAX_SYNC_LOG_BYTES = 5 * 1024 * 1024
MIN_FREE_DISK_BYTES = 15 * 1000**3
DEFAULT_LOCAL_TASKS = 30


def _timestamp(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
        except (ValueError, OSError, OverflowError):
            pass
    return None


def _disk_ready(vault: Vault) -> bool:
    paths = [vault.root]
    if vault.attachments_dir.exists():
        paths.append(vault.attachments_dir)
    try:
        return all(shutil.disk_usage(path).free >= MIN_FREE_DISK_BYTES for path in paths)
    except OSError:
        return False


def parse_time_window(expr: str) -> tuple[int, int]:
    match = (
        re.fullmatch(r"(\d{2}):(\d{2})-(\d{2}):(\d{2})", expr.strip())
        if isinstance(expr, str)
        else None
    )
    if not match:
        raise WikiError(ErrorCode.INVALID_INPUT, f"Invalid time window: {expr}")
    h1, m1, h2, m2 = map(int, match.groups())
    if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
        raise WikiError(ErrorCode.INVALID_INPUT, f"Invalid time window: {expr}")
    start, end = h1 * 60 + m1, h2 * 60 + m2
    if start == end:
        raise WikiError(
            ErrorCode.INVALID_INPUT, "Time window start and end must differ"
        )
    return start, end


def is_within_time_window(dt: datetime, window: tuple[int, int]) -> bool:
    minute = dt.hour * 60 + dt.minute
    start, end = window
    return start <= minute < end if start < end else minute >= start or minute < end


def is_on_ac_power(system: str | None = None) -> bool:
    selected = system or platform.system()
    try:
        if selected == "Darwin":
            result = subprocess.run(
                ["pmset", "-g", "batt"], capture_output=True, text=True, timeout=3
            )
            return not (
                "Battery Power" in result.stdout and "AC Power" not in result.stdout
            )
        if selected == "Linux":
            mains = []
            for type_path in glob.glob("/sys/class/power_supply/*/type"):
                if Path(type_path).read_text(encoding="utf-8").strip() == "Mains":
                    mains.append(Path(type_path).with_name("online"))
            return not mains or any(
                path.read_text(encoding="utf-8").strip() != "0" for path in mains
            )
        if selected == "Windows":

            class SystemPowerStatus(ctypes.Structure):
                _fields_ = [
                    ("ACLineStatus", ctypes.c_byte),
                    ("BatteryFlag", ctypes.c_byte),
                    ("BatteryLifePercent", ctypes.c_byte),
                    ("Reserved1", ctypes.c_byte),
                    ("BatteryLifeTime", ctypes.c_ulong),
                    ("BatteryFullLifeTime", ctypes.c_ulong),
                ]

            status = SystemPowerStatus()
            return (
                ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)) == 0
                or status.ACLineStatus != 0
            )
    except (OSError, subprocess.SubprocessError, AttributeError):
        return True
    return True


@contextlib.contextmanager
def prevent_idle_sleep(enabled: bool, *, system: str | None = None):
    proc = None
    if (
        enabled
        and (system or platform.system()) == "Darwin"
        and shutil.which("caffeinate")
    ):
        proc = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
    try:
        yield
    finally:
        if proc is not None:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=3)


def sync_lock_file(vault: Vault) -> Path:
    return vault.root / ".knowledge-wiki" / "sync.lock"


def sync_state_file(vault: Vault) -> Path:
    return vault.root / ".knowledge-wiki" / "sync-state.json"


def sync_log_file(vault: Vault) -> Path:
    return vault.root / ".knowledge-wiki" / "sync.log"


def inbox_updates_file(vault: Vault) -> Path:
    return vault.root / "inbox" / "feed-updates.md"


@contextlib.contextmanager
def acquire_sync_lock(lock_path: Path) -> Iterator[bool]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as fh:
        acquired = False
        try:
            if fcntl is not None:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except BlockingIOError:
                    pass
            elif msvcrt is not None:
                try:
                    fh.seek(0)
                    fh.write(b"0")
                    fh.flush()
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    acquired = True
                except OSError:
                    pass
            else:
                raise RuntimeError("No supported file-locking API is available")
            yield acquired
        finally:
            if acquired:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                elif msvcrt is not None:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


def rotate_sync_log_if_needed(
    log_path: Path, max_bytes: int = MAX_SYNC_LOG_BYTES
) -> bool:
    if not log_path.exists() or log_path.stat().st_size <= max_bytes:
        return False
    backup = log_path.with_name(log_path.name + ".1")
    with contextlib.suppress(FileNotFoundError):
        backup.unlink()
    os.replace(log_path, backup)
    return True


def _extract_item_date(published: str) -> str | None:
    raw = str(published or "").strip()
    match = re.match(r"^(\d{4}-\d{2}-\d{2})", raw)
    if match:
        try:
            return date.fromisoformat(match.group(1)).isoformat()
        except ValueError:
            return None
    try:
        return parsedate_to_datetime(raw).date().isoformat()
    except (TypeError, ValueError, OverflowError):
        pass
    for fmt in ("%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else default.copy()
    except (OSError, ValueError):
        return default.copy()


def _tail(path: Path, lines: int) -> list[str]:
    try:
        with path.open("rb") as handle:
            handle.seek(max(0, path.stat().st_size - 65536))
            content = handle.read().decode("utf-8", errors="replace")
        return content.splitlines()[-max(0, lines) :]
    except OSError:
        return []


def read_sync_status(vault: Vault, *, log_lines: int = 10) -> dict[str, Any]:
    state = _read_json(sync_state_file(vault), {"retries": {}, "last_run": {}})
    return {
        "last_run": state.get("last_run", {}),
        "retries": state.get("retries", {}),
        "log_tail": _tail(sync_log_file(vault), log_lines),
    }


def subscription_health(vault: Vault, state=None, *, now: datetime | None = None) -> list[dict[str, Any]]:
    if state is None:
        state = _read_json(vault.checked_path(sync_state_file(vault)), {})
    now = now or datetime.now(timezone.utc)
    health = state.get("subscription_health", {})
    warnings = []
    for sub in list_subscriptions(vault):
        sid = sub["sub_id"]
        entry = health.get(sid, {})
        last_success = entry.get("last_success")
        reference = _timestamp(last_success) or _timestamp(sub.get("created_at"))
        failures = entry.get("consecutive_failures", 0)
        stale = reference is not None and now - reference > timedelta(hours=48)
        if failures >= 3 or stale:
            warnings.append({
                "sub_id": sid, "consecutive_failures": failures,
                "last_success": last_success, "stale": stale,
            })
    return warnings


def _render_report(
    synced_at: str,
    captured: list[dict[str, Any]],
    notify: list[dict[str, Any]],
    failed: list[dict[str, Any]],
    digest_summary: dict[str, Any] | None = None,
) -> str:
    digest_line = ""
    if digest_summary is not None:
        if not digest_summary.get("enabled"):
            digest_line = " · 自动精读已关闭"
        else:
            digest_line = f" · 今日自动精读 {digest_summary.get('daily_used', 0)}/{digest_summary.get('daily_limit', 0)}"
    lines = [
        f"# Feed Updates — {synced_at}",
        "",
        f"自动采集 {len(captured)} · 仅通知 {len(notify)} · 失败 {len(failed)}{digest_line}",
        "",
        "## 已完成精读稿（可直接阅读）",
        "",
    ]
    completed = (digest_summary or {}).get("digested", [])
    if completed:
        for item in completed:
            quality = item.get("quality_metrics") or {}
            quality_text = (
                f" — retention={quality.get('retention_ratio')}" if quality else ""
            )
            digest_link = str(item.get("digest_path", "")).removesuffix(".md")
            lines.append(
                f"- [[{digest_link}|{item.get('title', 'Untitled')}]]{quality_text}"
            )
    else:
        lines.append("- 无")
    lines += [
        "",
        "## 已自动采集（可直接阅读 / 生成精读）",
        "",
    ]
    if captured:
        for item in captured:
            status = "待精读" if item.get("pending_digest") else "已采集"
            lines.append(
                f"- [[{item.get('evidence_path', '')}|{item.get('title', 'Untitled')}]] — {item.get('sub_name', '')}（{status}）"
            )
    else:
        lines.append("- 无")
    lines += ["", "## 仅通知订阅的新发现（mode=notify）", ""]
    if notify:
        lines += [
            "订阅："
            + ", ".join(dict.fromkeys(str(i.get("sub_name", "")) for i in notify)),
            "",
            "| 编号 | 标题 | 发布日期 | 时长 | 采集状态 |",
            "|---:|---|---|---|---|",
        ]
        for i, item in enumerate(notify, 1):
            lines.append(
                f"| {i} | {item.get('title','')} | {item.get('published','')} | {item.get('duration_display','-')} | 仅通知 |"
            )
    else:
        lines.append("- 无")
    lines += ["", "## 采集失败 / 重试状态", ""]
    if failed:
        for item in failed:
            lines.append(
                f"- {item.get('title','')}: {item.get('error_code','ERROR')}；attempts={item.get('attempts', 1)}。手动重试：`folio --vault \"{item.get('vault_path','')}\" feed sync {item.get('sub_id','')} --retry-failed`"
            )
    else:
        lines.append("- 无")
    for item in (digest_summary or {}).get("failed", []):
        lines.append(
            f"- 精读 {item.get('title', item.get('source_id', '未知来源'))}: "
            f"{item.get('error_code', 'DIGEST_FAILED')}；attempts={item.get('attempts', 1)}。"
        )
    return "\n".join(lines) + "\n"


def ready_mirror_primary(vault: Vault, aliases: dict[str, Any], source_id: str) -> str | None:
    """Resolve a saved mirror only when its final primary is ready and acyclic."""
    seen = set()
    current = source_id
    while current in aliases:
        seen.add(current)
        target = aliases[current]
        if not isinstance(target, str) or target in seen:
            return None
        current = target
    return current if seen and ready_capture(vault, current) else None


def _show_pairs(results: list[dict[str, Any]], subscriptions: dict[str, dict[str, Any]]):
    groups: dict[str, dict[str, dict[str, Any]]] = {}
    for result in results:
        sid = result["sub_id"]
        group = subscriptions[sid].get("canonical_show_group")
        kind = result["kind"]
        if not group or kind not in {"youtube_channel", "bilibili_channel", "podcast_rss"}:
            continue
        members = groups.setdefault(group, {})
        for item in result.get("items", []):
            member = {**item, "sub_id": sid, "kind": kind}
            members.setdefault(item["source_id"], member)
    if not groups:
        return
    from .feeds import same_show_episode

    for members in groups.values():
        videos = [x for x in members.values() if x["kind"] != "podcast_rss"]
        audios = [x for x in members.values() if x["kind"] == "podcast_rss"]
        edges = [(video, audio) for video in videos for audio in audios if same_show_episode(video, audio)]
        degree = Counter(x["source_id"] for edge in edges for x in edge)
        for video, audio in edges:
            if degree[video["source_id"]] == degree[audio["source_id"]] == 1:
                yield video, audio


def _paper_revision(item):
    revision = re.search(r"v([0-9]+)$", str(item.get("resolved_id", "")))
    return bool(item.get("abstract_complete")), int(revision[1]) if revision else 0


def _plan_grouped_captures(vault, candidates, results, subscriptions, aliases, skipped, dry_run):
    positions: dict[str, int] = {}
    available: list[tuple[int, dict[str, Any]]] = []
    matches: dict[str, set[str]] = {}
    for result in results:
        if result["kind"] == "research_topic":
            for item in result.get("items", []):
                matches.setdefault(item["source_id"], set()).add(result["sub_id"])
    for priority, item in candidates:
        sid = item["source_id"]
        if ready_mirror_primary(vault, aliases, sid):
            skipped.append({**item, "reason": "already_captured_mirror"})
            continue
        if item["kind"] != "research_topic":
            available.append((priority, item))
            continue
        matched = sorted(matches.get(sid, set()) | {item["sub_id"]})
        if sid not in positions:
            positions[sid] = len(available)
            available.append((priority, {**item, "matched_sub_ids": matched}))
            continue
        index = positions[sid]
        _, current = available[index]
        preferred = max((current, item), key=lambda candidate: VALID_SUBSCRIPTION_MODES.index(candidate["mode"]))
        metadata = max(current, item, key=_paper_revision)
        available[index] = (priority, {
            **metadata, **{key: preferred[key] for key in ("sub_id", "sub_name", "mode")},
            "matched_sub_ids": matched,
        })

    by_id = {item["source_id"]: item for _, item in available}
    replace = {}
    reused = []
    for video, audio in _show_pairs(results, subscriptions):
        if all(subscriptions[member["sub_id"]]["mode"] == "notify" for member in (video, audio)):
            continue
        if not safe_alternate_url(video["url"]) or not safe_alternate_url(audio.get("episode_url") or audio["url"]):
            continue
        ready = []
        for member in (video, audio):
            source_id = member.get("captured_source_id") or member["source_id"]
            established = ready_mirror_primary(vault, aliases, source_id)
            primary = established or source_id
            if member.get("already_captured") or established:
                if status := ready_capture(vault, primary):
                    ready.append((established is None, status[1], primary))
        if ready:
            primary = min(ready)[2]
            for member in (video, audio):
                alternate = member.get("captured_source_id") or member["source_id"]
                if alternate == primary:
                    continue
                linked = _link_mirror(vault, primary, member, aliases, dry_run=dry_run)
                if linked and member["source_id"] in by_id:
                    replace[member["source_id"]] = None
                    item = by_id[member["source_id"]]
                    skipped.append({**item, "reason": "already_captured_mirror"})
                    reused.append(item)
            continue

        vi, au = by_id.get(video["source_id"]), by_id.get(audio["source_id"])
        if vi and au and au.get("guid") and au.get("episode_hint"):
            replace[vi["source_id"]] = {**vi, "_mirror": au}
            replace[au["source_id"]] = None
    plan = [(priority, replace.get(item["source_id"], item)) for priority, item in available]
    return [(priority, item) for priority, item in plan if item is not None], reused


def _link_mirror(vault, primary, member, aliases, *, dry_run=False):
    alternate = member.get("captured_source_id") or member["source_id"]
    primary = ready_mirror_primary(vault, aliases, primary) or primary
    established = ready_mirror_primary(vault, aliases, alternate)
    if alternate == primary or (established and established != primary):
        return False
    url = member.get("episode_url") or member["url"]
    if dry_run:
        linked = bool(safe_alternate_url(url)) and (
            effective_source_privacy_by_id(vault, alternate) != "local_only"
            or effective_source_privacy_by_id(vault, primary) == "local_only"
        )
    else:
        try:
            linked = record_alternate_url(vault, primary, alternate, url)
        except (OSError, ValueError, WikiError):
            return False
    if linked:
        aliases.pop(primary, None)
        for source_id in {alternate, member["source_id"]} - {primary}:
            aliases[source_id] = primary
    return linked


def _screen_arxiv(vault, item, archive, now, skipped, *, client=None, cached_only=False):
    from .triage import (
        interests_fingerprint,
        read_interests_config,
        run_arxiv_abstract_triage,
    )

    source_id = item["source_id"]
    if not item.get("abstract_complete") or not item.get("abstract"):
        if not cached_only:
            skipped.append({**item, "reason": "arxiv_abstract_unavailable"})
        return None
    inputs = [item.get(key) for key in ("resolved_id", "title", "abstract", "authors", "categories")]
    inputs.append(interests_fingerprint(*read_interests_config(vault)))
    fingerprint = sha256_bytes(json.dumps(inputs, ensure_ascii=False).encode("utf-8"))
    saved = archive.get(source_id, {})
    if isinstance(saved, dict) and saved.get("fingerprint") == fingerprint:
        verdict = saved.get("verdict")
        if isinstance(verdict, dict) and verdict.get("decision") in {"skip", "skim_only", "recommend_deep"}:
            return verdict
    if cached_only:
        return None
    try:
        options = {"client": client} if client is not None else {}
        verdict = run_arxiv_abstract_triage(vault, item, matched_sub_ids=item["matched_sub_ids"], **options)
    except WikiError as exc:
        skipped.append({**item, "reason": "arxiv_triage_deferred", "error_code": exc.error_code})
        return None
    rejected = verdict["decision"] == "skip"
    archive[source_id] = {
        "fingerprint": fingerprint,
        "verdict": {key: verdict.get(key) for key in ("decision", "archive_reason")} if rejected else verdict,
        "reviewed_at": now,
        "title": item["title"],
        "privacy_scope": effective_source_privacy_by_id(vault, source_id),
    }
    return verdict


def _resume_arxiv_triage(vault, results, subscriptions, archive, skipped):
    from .triage import persist_arxiv_abstract_triage

    matched: dict[str, set[str]] = {}
    digest_items = {}
    for result in results:
        if result["kind"] != "research_topic":
            continue
        sid = result["sub_id"]
        for item in result.get("items", []):
            source_id = item["source_id"]
            matched.setdefault(source_id, set()).add(sid)
            if subscriptions[sid]["mode"] == "digest" and item.get("already_captured"):
                digest_items[source_id] = item
    for source_id, item in digest_items.items():
        saved = archive.get(source_id)
        verdict = saved.get("verdict") if isinstance(saved, dict) else None
        if not isinstance(verdict, dict) or verdict.get("decision") not in {"skim_only", "recommend_deep"}:
            continue
        if primary := ready_capture(vault, source_id):
            try:
                persist_arxiv_abstract_triage(
                    vault, source_id, primary[0], verdict, matched_sub_ids=sorted(matched[source_id]),
                )
            except (OSError, ValueError, WikiError) as exc:
                entry = {**item, "reason": "arxiv_triage_deferred"}
                if isinstance(exc, WikiError):
                    entry["error_code"] = exc.error_code
                skipped.append(entry)
            else:
                archive.pop(source_id, None)


def _capture_candidate(vault, item, *, asr_adapter, fetcher, capture_fn, screened=False, captions_only=False):
    options = {"episode_hint": item.get("episode_hint"), "fetcher": fetcher}
    if item["kind"] in {"podcast_rss", "ir_rss"} and item.get("episode_hint") and item.get("guid"):
        options["episode_guid"] = item["guid"]
    url = item["url"]
    if screened and item.get("resolved_id"):
        url = f"https://arxiv.org/abs/{item['resolved_id']}"
    if capture_fn:
        if captions_only:
            options["asr_adapter"] = None
        data = capture_fn(vault, url, **options)
    else:
        if screened:
            options["arxiv_metadata"] = item
        data = capture_url(vault, url, asr_adapter=asr_adapter, **options)
    if ("episode_guid" in options or screened or captions_only) and data.get("source_id") != item["source_id"]:
        raise WikiError(
            ErrorCode.FETCH_FAILED,
            f"Capture returned a different source for the requested item: {item['source_id']}.",
            stage="select_episode",
        )
    return data


def _public_audio_allowed(exc):
    return (
        isinstance(exc, WikiError)
        and exc.error_code == ErrorCode.ASR_UNAVAILABLE
        and not exc.repair_hints.get("caption_failure_category")
        and exc.repair_hints.get("failure_category") in (None, "subtitle_unavailable")
    )


def _capture_show_pair(vault, video, audio, *, asr_adapter, fetcher, capture_fn):
    try:
        data = _capture_candidate(vault, video, asr_adapter=None, fetcher=fetcher,
                                  capture_fn=capture_fn, captions_only=True)
        return data, video, audio
    except (OSError, WikiError) as exc:
        if isinstance(exc, WikiError) and exc.error_code not in {ErrorCode.FETCH_FAILED, ErrorCode.ASR_UNAVAILABLE}:
            raise
        video_failure = exc
    try:
        data = _capture_candidate(vault, audio, asr_adapter=asr_adapter, fetcher=fetcher, capture_fn=capture_fn)
        return data, audio, video
    except (OSError, WikiError) as exc:
        if not (asr_adapter is not None or capture_fn) or not _public_audio_allowed(video_failure):
            raise
        if isinstance(exc, WikiError) and exc.error_code in (ErrorCode.ASR_FAILED, ErrorCode.PRIVACY_BLOCKED):
            raise
    data = _capture_candidate(vault, video, asr_adapter=asr_adapter, fetcher=fetcher, capture_fn=capture_fn)
    if data.get("source_id") != video["source_id"]:
        raise WikiError(ErrorCode.FETCH_FAILED, "Video fallback returned an unexpected source.", stage="select_episode")
    return data, video, audio



def _feed_failure(hints, exc=None):
    categories = {hints.get(key) for key in (
        "failure_category", "caption_failure_category", "subtitle_failure_category",
    )}
    status = hints.get("http_status")
    while exc is not None:
        if isinstance(exc, HTTPError):
            status = exc.code
            break
        exc = exc.__cause__
    if status == 429 or hints.get("caption_failure_category") == "http_blocked":
        return "transient"
    if status in {401, 403, 451} or categories.intersection({
        "blocked_access", "platform_anti_crawl", "http_blocked",
        "login_required", "paywall", "region_restricted", "subtitle_blocked", "subtitle_login_required",
    }):
        return "blocked_access"
    return "transient"


def _retry_record(previous, now, *, state="transient", code=None):
    attempts = previous.get("attempts", 0) + 1
    exhausted = attempts > len(STAGED_BACKOFF_SECONDS) or state == "blocked_access"
    return {
        "attempts": attempts, "last_error_code": code, "last_attempt_at": now.isoformat(),
        "exhausted": exhausted, "reason": state,
        **({} if exhausted else {
            "next_retry_after": (now + timedelta(seconds=STAGED_BACKOFF_SECONDS[attempts - 1])).isoformat(),
        }),
    }


def _public_feed_url(url):
    from .feeds import _public_rss_option

    try:
        return _public_rss_option(url)
    except WikiError:
        return None


def _checkpoint_item(item):
    # Keep exact selectors and public media references for feeds with rolling histories.
    saved = {key: item[key] for key in (
        "source_id", "sub_id", "sub_name", "kind", "mode", "matched_sub_ids",
        "title", "published", "updated", "duration_seconds", "episode_hint", "guid",
        "abstract", "abstract_complete", "resolved_id", "authors", "categories",
    ) if key in item}
    saved["url"] = _public_feed_url(item.get("url"))
    saved["origin_sub_id"] = item["sub_id"]
    if url := safe_alternate_url(item.get("episode_url")):
        saved["episode_url"] = url
    guid = saved.get("guid")
    if isinstance(guid, str) and ("://" in guid or "?" in guid) and _public_feed_url(guid) is None:
        return None
    if not saved["url"]:
        return None
    if episode := item.get("_episode"):
        saved["_episode"] = {key: episode[key] for key in (
            "title", "guid", "pub_date", "duration_seconds", "language", "audio_type",
        )}
        saved["_episode"].update({
            key: _public_feed_url(episode.get(key)) or ""
            for key in ("link", "audio_url", "episode_cover", "show_cover")
        })
        saved["_episode"]["transcript_urls"] = [
            {**row, "url": url} for row in episode["transcript_urls"] if (url := _public_feed_url(row["url"]))
        ]
        saved["_episode"]["description"] = episode["description"][:6000]
        saved["_episode"]["shownotes"] = ""
    try:
        assert_no_plaintext_secrets(saved)
    except WikiError:
        return None
    return saved


def _capture_staged_item(vault, item, *, adapter, fetcher, capture_fn, screened=False):
    try:
        data = _capture_candidate(
            vault, item, asr_adapter=adapter, fetcher=fetcher, capture_fn=capture_fn,
            screened=screened, captions_only=adapter is None and not screened,
        )
    except WikiError as exc:
        episode = item.get("_episode")
        if not episode or exc.stage != "select_episode" or exc.error_code != ErrorCode.FETCH_FAILED or capture_fn:
            raise
    else:
        if data.get("source_id") != item["source_id"]:
            raise WikiError(ErrorCode.FETCH_FAILED, "Capture returned an unexpected source.", stage="select_episode")
        return data

    from .adapters.rss_podcast import RssPodcastAdapter, default_http_get
    from .capture import _capture_cover, _persist_capture_payload
    from .feeds import _rss_entry_source_id

    url = item["url"]
    expected = _rss_entry_source_id(sha256_bytes(url.encode())[:8], episode["guid"])
    if expected != item["source_id"] or episode["guid"] != item["guid"]:
        raise WikiError(ErrorCode.FETCH_FAILED, "Saved RSS item does not match the exact source selector.", stage="select_episode")
    episode = dict(episode, cover_url=episode.get("episode_cover") or episode.get("show_cover"))
    with contextlib.ExitStack() as leases:
        payload = RssPodcastAdapter()._finalize_podcast_episode(
            url=url, feed_url=url, show_title=item["sub_name"], episode=episode,
            source_id=item["source_id"], audio_url=episode["audio_url"],
            canonical_url=episode["link"] or episode["audio_url"] or url,
            attachments_dir=vault.attachments_dir, asr_adapter=adapter, language="auto",
            download_media=False, http_get=fetcher or default_http_get, fetcher=fetcher,
            progress_fn=None, media_leases=leases,
        )
        cover_url = payload.metadata.pop("_cover_url", None)
        result = _persist_capture_payload(vault, payload, language="auto")
        if payload.transient_audio is not None:
            with contextlib.suppress(OSError):
                payload.transient_audio.unlink(missing_ok=True)
    if cover_url and effective_source_privacy_by_id(vault, result["source_id"], version=result["version"]) == "public":
        _capture_cover(vault, result["source_id"], result["version"], cover_url, fetcher)
    return result


def _staged_engine_error(exc):
    return isinstance(exc, WikiError) and exc.error_code in {
        ErrorCode.ASR_UNAVAILABLE, ErrorCode.ASR_FAILED, ErrorCode.MODEL_UNAVAILABLE,
        ErrorCode.MODEL_FAILED, ErrorCode.PRIVACY_BLOCKED,
    } and exc.repair_hints.get("failure_category") != "audio_fetch_failed"


def _safe_media_description(value):
    if not isinstance(value, str):
        return ""
    try:
        assert_no_plaintext_secrets(value)
    except WikiError:
        return ""
    return value


def _redact_blocked_partial(vault, item, exc):
    if not isinstance(exc, WikiError) or exc.partial_artifacts.get("source_id") != item["source_id"]:
        return
    path = vault.checked_path(vault.source_registry_dir / f"{item['source_id']}.json")
    with vault.write_lock():
        record = _read_json(path, {})
        if record.get("last_error") != _partial_failure_diagnostic(exc):
            return
        record["last_error"] = {"error_code": exc.error_code, "stage": exc.stage, "reason": "blocked_access"}
        if not record.get("current_version"):
            record.pop("original_url", None)
            if url := safe_alternate_url(item.get("episode_url") or item.get("url")):
                record["original_url"] = url
        atomic_write_json(path, record)


def _job_members(job, *, asr=False):
    members = [job["item"], job["mirror"]] if job.get("mirror") else [job["item"]]
    if not asr:
        return members
    allowed = set(job.get("asr_members", ()))
    return [member for member in reversed(members) if member["source_id"] in allowed]


def _staged_capture_group(vault, job, *, adapter, fetcher, capture_fn, blocked_sub_ids, screened=False):
    failures = []
    missing = []
    for item in _job_members(job, asr=adapter is not None):
        if item.get("origin_sub_id", item["sub_id"]) in blocked_sub_ids:
            failures.append(("blocked_access", WikiError(ErrorCode.FETCH_FAILED, "Subscription access is restricted.")))
            continue
        try:
            data = _capture_staged_item(
                vault, item, adapter=adapter, fetcher=fetcher, capture_fn=capture_fn, screened=screened,
            )
            return data, item, missing, failures
        except (WikiError, OSError, ValueError) as exc:
            hints = exc.repair_hints if isinstance(exc, WikiError) else {}
            reason = _feed_failure(hints, exc)
            if reason == "blocked_access":
                _redact_blocked_partial(vault, item, exc)
            if (
                adapter is None and reason != "blocked_access" and isinstance(exc, WikiError)
                and exc.error_code == ErrorCode.ASR_UNAVAILABLE
                and not hints.get("caption_failure_category")
                and hints.get("failure_category") != "audio_fetch_failed"
            ):
                detail = exc.partial_artifacts
                duration = detail.get("duration_seconds") or item.get("duration_seconds")
                episode = item.get("_episode") or {}
                description = detail.get("description") or detail.get("shownotes") or episode.get("description")
                missing.append({"source_id": item["source_id"], "duration_seconds": duration,
                                "description": _safe_media_description(description)[:6000]})
                continue
            if adapter is not None and _staged_engine_error(exc) and reason != "blocked_access":
                return None, item, [], [("engine_deferred", exc)]
            failures.append((reason, exc))
    return None, job["item"], missing, failures


def _staged_discovery(vault, state, now, check=None, *, retry_failed=False):
    health = state.setdefault("subscription_health", {})
    if check is None:
        return {
            sid for sid, previous in health.items()
            if not retry_failed and (
                previous.get("reason") == "blocked_access"
                or ((until := _timestamp(previous.get("next_retry_after"))) is not None and until > now)
            )
        }
    for result in check["results"]:
        sid = result["sub_id"]
        previous = health.get(sid, {})
        if result["ok"]:
            health[sid] = {"last_success": now.isoformat(), "consecutive_failures": 0}
        else:
            reason = _feed_failure(result.get("repair_hints", {}))
            failures = previous.get("consecutive_failures", 0) + 1
            health[sid] = {
                "last_success": previous.get("last_success"),
                "consecutive_failures": failures, "reason": reason,
                **({
                    "next_retry_after": (now + timedelta(seconds=STAGED_BACKOFF_SECONDS[min(failures - 1, len(STAGED_BACKOFF_SECONDS) - 1)])).isoformat(),
                } if reason != "blocked_access" else {}),
            }
    return subscription_health(vault, state, now=now)


def _sync_stages(
    vault, state, state_path, now, subscriptions, candidates, notify, skipped, *,
    check, aliases, reused, sub_id, additional_results, dry_run, build_briefing,
    max_items, max_asr_minutes, asr_name, with_digest, max_digests, digest_backend,
    digest_fn, retry_failed, fetcher, capture_fn, can_start, stopped, clock,
    run_dream=False, dream_max_topics=None, dream_backend=None, dream_ai_router=False, dream_fn=None,
):
    from .auto_digest import read_auto_digest_config
    from .local_ops import run_skim
    from .model_client import ModelClient, probe_loopback_slot
    from .triage import (
        persist_arxiv_abstract_triage,
        pre_triage_media,
        run_triage,
    )

    queue = state.setdefault("feed_queue", {})
    prior_jobs = tuple(queue)
    entries = state.setdefault("feed_entries", {})
    dirty = state.setdefault("briefing_dirty_days", {})
    retries = state.setdefault("retries", {})
    archive = state.setdefault("arxiv_triage", {})
    source_sub_map = state.setdefault("source_sub_map", {})
    observed_at = now.isoformat()
    local_day = now.astimezone().date()
    health = _staged_discovery(vault, state, clock(), check)
    blocked_sub_ids = {
        sid for sid, row in state["subscription_health"].items() if row.get("reason") == "blocked_access"
    }
    settings = read_vault_config(vault)
    runtime = settings.get("runtime")
    max_local = runtime.get("max_local_llm_tasks_per_run", DEFAULT_LOCAL_TASKS) if isinstance(runtime, dict) else DEFAULT_LOCAL_TASKS
    if type(max_local) is not int or max_local < 0:
        max_local = DEFAULT_LOCAL_TASKS
    models = settings.get("models")
    llm = models.get("llm_local") if isinstance(models, dict) else None
    llm = llm if isinstance(llm, dict) else {}
    engines = {}
    local_used = 0
    client = None

    def local_engine():
        nonlocal client
        if "llm_local" not in engines:
            engines["llm_local"] = probe_loopback_slot(
                "llm_local", llm.get("endpoint"), llm.get("model"), llm.get("api_key_env"),
            )
            if engines["llm_local"] == "ready":
                client = ModelClient(
                    llm["endpoint"], llm["model"], api_key_env=llm.get("api_key_env"),
                    disable_thinking=llm.get("disable_thinking", True), timeout_seconds=300,
                )
        return client

    def local_task():
        nonlocal local_used
        if local_used < max_local and can_start() and local_engine() is not None and can_start():
            local_used += 1
            return client
        return None

    def checkpoint():
        atomic_write_json(state_path, state)

    def report(job, status):
        item = job["item"]
        source_id = item["source_id"]
        privacy = effective_source_privacy_by_id(vault, source_id, version=job.get("version"))
        title = " ".join(str(item.get("title") or source_id).split())[:180]
        try:
            assert_no_plaintext_secrets(title)
        except WikiError:
            title = source_id
        row = {
            "source_id": source_id, "sub_id": job["item"].get("sub_id"),
            "title": title, "privacy_scope": privacy,
            "observed_at": job["observed_at"], "status": status, "mode": job["item"]["mode"],
            **({"version": job["version"]} if job.get("version") else {}),
        }
        if privacy == "public":
            original = item.get("episode_url") or (item.get("url") if not item.get("episode_hint") else None)
            if not original and job.get("version"):
                meta = _read_json(vault.checked_path(vault.sources_dir / source_id / job["version"] / "metadata.json"), {})
                original = meta.get("canonical_url")
            if url := safe_alternate_url(original):
                row["url"] = url
        if entries.get(source_id) != row:
            entries[source_id] = row
            dirty[_timestamp(job["observed_at"]).astimezone().date().isoformat()] = True
        return row

    def relevant(item):
        return sub_id is None or sub_id in (item.get("sub_id"), *(item.get("matched_sub_ids") or []))

    def remember(item, *, ready=None):
        sid = item["source_id"]
        previous = entries.get(sid, {})
        if previous.get("status") == "blocked_access" and not retry_failed:
            return
        if ready and previous.get("status") in {"ready", "filtered"} and previous.get("version") == ready[0]:
            if VALID_SUBSCRIPTION_MODES.index(previous["mode"]) >= VALID_SUBSCRIPTION_MODES.index(item["mode"]):
                return
        job = queue.get(sid) or next((job for job in queue.values() if job["item"]["source_id"] == sid), None)
        if not job:
            if ready is None and (found := ready_capture(vault, sid)):
                ready = found
            if previous.get("status") == "filtered" and not retry_failed and item["kind"] != "research_topic":
                return
            job = queue[sid] = {"item": item, "stage": "capture", "observed_at": previous.get("observed_at") or observed_at}
            if ready:
                job.update(version=ready[0], stage="triage", observed_at=previous.get("observed_at") or ready[1] or observed_at)
            elif item["kind"] == "research_topic" and item["mode"] in {"skim", "digest"}:
                job["stage"] = "paper"
        elif job["stage"] in {"paper", "capture"} and _paper_revision(item) > _paper_revision(job["item"]):
            job["item"] = {**job["item"], **item}
        job["item"]["matched_sub_ids"] = sorted({
            sid for sid in [
                job["item"].get("sub_id"), item.get("sub_id"),
                *(job["item"].get("matched_sub_ids") or []), *(item.get("matched_sub_ids") or []),
            ] if sid
        })
        return job

    # Checkpoint the planned batch before starting any evidence or model operator.
    for _, raw in sorted(candidates, key=lambda pair: pair[0]):
        if item := _checkpoint_item(raw):
            job = remember(item)
            if job is not None and "mirror" not in job and raw.get("_mirror"):
                if mirror := _checkpoint_item(raw["_mirror"]):
                    job["mirror"] = mirror
                    item["matched_sub_ids"] = sorted(set(item.get("matched_sub_ids", [])) | {mirror["sub_id"]})
                    queue.pop(mirror["source_id"], None)
        else:
            skipped.append({"source_id": raw["source_id"], "reason": "unsafe_source_selector"})
    ready_items = {(item["source_id"], item["sub_id"]): item for item in reused}
    for result in check["results"]:
        for raw in result.get("items", []):
            if raw.get("already_captured"):
                sid = raw.get("captured_source_id") or raw["source_id"]
                ready_items[sid, result["sub_id"]] = {
                    **raw, "source_id": sid, "kind": result["kind"],
                    "sub_id": result["sub_id"], "title": raw["title"],
                }
    for sid, owner in source_sub_map.items():
        if owner:
            ready_items.setdefault((sid, owner), {"source_id": sid, "sub_id": owner, "kind": "legacy", "title": sid})
    for (sid, _), raw in ready_items.items():
        policy = subscriptions.get(raw["sub_id"], {})
        if policy.get("mode") not in {"skim", "digest"} or not relevant(raw):
            continue
        sid = ready_mirror_primary(vault, aliases, sid) or sid
        if ready := ready_capture(vault, sid):
            item = {"source_id": sid, "sub_id": raw["sub_id"], "kind": raw["kind"],
                    "mode": policy["mode"], "title": raw["title"]}
            remember(item, ready=ready)
    clippings = additional_results.get("clippings", {})
    for item in [*clippings.get("imported", []), *clippings.get("skipped", [])]:
        if (sid := item.get("source_id")) and (ready := ready_capture(vault, sid)):
            remember({"source_id": sid, "sub_id": None, "kind": "clipping",
                      "mode": "skim", "title": Path(item["path"]).stem}, ready=ready)

    paired_notifications = set()
    notified_ids = {item["source_id"] for item in notify}
    for video, audio in _show_pairs(check["results"], subscriptions):
        if video["source_id"] in notified_ids and audio["source_id"] in notified_ids:
            paired_notifications.add(audio["source_id"] if audio["source_id"] not in entries else video["source_id"])
    notifications = []
    for item in notify:
        sid = item["source_id"]
        if sid not in paired_notifications and sid not in entries and sid not in queue and not ready_mirror_primary(vault, aliases, sid):
            notifications.append(report({"item": item, "observed_at": observed_at}, "notify"))
            if not dry_run:
                checkpoint()
    for result in check["results"]:
        if health_entry := state["subscription_health"].get(result["sub_id"]):
            if health_entry.get("reason") == "blocked_access":
                item = {"source_id": result["sub_id"], "sub_id": result["sub_id"], "mode": "notify",
                        "title": result["name"], "url": subscriptions[result["sub_id"]].get("target")}
                if item["source_id"] not in entries:
                    report({"item": item, "observed_at": observed_at}, "blocked_access")

    active = {}
    for sid, job in queue.items():
        item = job["item"]
        owners = [item.get("sub_id"), *(item.get("matched_sub_ids") or [])]
        policies = [subscriptions[owner] for owner in dict.fromkeys(owners) if owner in subscriptions]
        matching = [policy for policy in policies if not sub_id or policy["sub_id"] == sub_id]
        if item["kind"] == "clipping" and sub_id is None:
            active[sid] = job
        elif matching:
            policy = max(matching, key=lambda policy: VALID_SUBSCRIPTION_MODES.index(policy["mode"]))
            if policy["mode"] != "notify":
                item.update(mode=policy["mode"], sub_id=policy["sub_id"], sub_name=policy["name"])
                if job["stage"] == "paper" and item["mode"] == "capture":
                    job["stage"] = "capture"
                active[sid] = job

    config = read_auto_digest_config(vault) if with_digest else {}
    planned = [job["item"] for job in active.values() if job["stage"] in {"capture", "asr", "paper"}][:max(0, max_items)]
    budgets = {"max_items": max_items, "max_asr_minutes": max_asr_minutes, "max_local_llm_tasks": max_local}
    base = {
        "skipped_locked": False, "dry_run": dry_run, "synced_at": observed_at, "notify_items": notifications,
        "skipped": [{key: row[key] for key in ("source_id", "reason", "error_code") if key in row} for row in skipped],
        "budgets": budgets, **additional_results,
    }

    def dreaming():
        from .auto_dream import run_auto_dream

        try:
            if dream_fn is not None and not dry_run:
                return dream_fn(vault)
            return run_auto_dream(
                vault,
                max_topics=dream_max_topics,
                backend=dream_backend,
                use_ai_router=dream_ai_router,
                dry_run=dry_run,
                now=clock(),
            )
        except (WikiError, OSError, ValueError) as exc:
            return {
                "executed": [],
                "failed": [{"error_code": exc.error_code if isinstance(exc, WikiError) else "DREAM_FAILED", "message": str(exc)}],
            }

    if dry_run:
        eligible = [job["item"] for job in active.values() if job["stage"] == "digest" and job["item"]["mode"] == "digest"]
        dream_preview = {"dream": dreaming()} if run_dream and can_start() else {}
        return {**base, "captured": [], "failed": [], "planned_captures": [
            {key: value for key, value in item.items() if not key.startswith("_")} for item in planned
        ], "planned_digests": eligible if config.get("enabled") is True else [],
                "planned_briefing": build_briefing, "pending_tasks": dict(Counter(job["stage"] for job in active.values())),
                **dream_preview, **({"skipped_on_battery": True} if "battery" in stopped else {})}

    checkpoint()
    admitted = set()
    captured, failed, artifacts = [], [], []
    asr_minutes = 0.0
    adapter = None

    def asr_engine():
        nonlocal adapter
        if "asr" not in engines:
            if capture_fn and asr_name != "none":
                engines["asr"] = "ready"
                adapter = object()
            else:
                adapter = resolve_asr_adapter(asr_name, vault=vault)
                if adapter is None:
                    engines["asr"] = "disabled" if asr_name == "none" else "unconfigured"
                else:
                    args = ("asr", adapter.endpoint, adapter.model, adapter.api_key_env)
                    engines["asr"] = probe_loopback_slot(*args)
                    if (start := getattr(adapter, "_auto_start_hook", None)) is not None:
                        # Own startup here so a later audio request cannot retry the launch.
                        adapter._auto_start_hook = None
                        if engines["asr"] == "offline":
                            asr_config = read_vault_asr_config(vault) or {}
                            if asr_config.get("managed_local") is True and asr_config.get("auto_start") is True and can_start():
                                with contextlib.suppress(WikiError, OSError, ValueError, subprocess.SubprocessError):
                                    start()
                                engines["asr"] = probe_loopback_slot(*args)
        return adapter if engines["asr"] == "ready" else None

    def retry_ready(sid):
        if retry_failed:
            retries.pop(sid, None)
            return True
        retry = retries.get(sid, {})
        until = _timestamp(retry.get("next_retry_after"))
        return not retry.get("exhausted") and (until is None or until <= now)

    def complete(sid, job, status):
        report(job, status)
        queue.pop(sid, None)
        checkpoint()

    def audio_minutes(job):
        durations = [row.get("duration_seconds") for row in job.get("media_metadata", [])]
        return max((d if isinstance(d, (int, float)) and math.isfinite(d) and d > 0 else 1800
                    for d in durations), default=1800) / 60

    for sid, job in active.items():
        members = _job_members(job, asr=job["stage"] == "asr")
        if job["stage"] in {"capture", "asr", "paper"} and members and all(
            member.get("origin_sub_id", member.get("sub_id")) in blocked_sub_ids for member in members
        ):
            retries[sid] = _retry_record(retries.get(sid, {}), clock(), state="blocked_access", code=ErrorCode.FETCH_FAILED)
            complete(sid, job, "blocked_access")

    # Reserve the shared item slots for old work that can actually run.
    reserved_minutes = 0.0
    for sid in prior_jobs:
        if len(admitted) >= max_items or not can_start():
            break
        if sid not in queue or (job := active.get(sid)) is None or not retry_ready(sid):
            continue
        if job["stage"] == "asr":
            estimate = audio_minutes(job)
            if max_asr_minutes > 0 and reserved_minutes + estimate > max_asr_minutes:
                continue
            if any(ready_capture(vault, member["source_id"]) for member in _job_members(job)):
                continue
            if asr_engine() is not None:
                admitted.add(sid)
                reserved_minutes += estimate
        elif job["stage"] == "paper" and job["item"].get("abstract_complete"):
            saved = _screen_arxiv(vault, job["item"], archive, observed_at, skipped, cached_only=True)
            if saved is not None or (max_local > 0 and local_engine() is not None):
                admitted.add(sid)

    for phase in ("capture", "asr", "paper", "triage", "skim"):
        for sid, job in active.items():
            if sid not in queue or job["stage"] != phase:
                continue
            if not can_start():
                break
            item = job["item"]
            if phase in {"capture", "asr", "paper"}:
                members = _job_members(job)
                existing = next(((member, ready) for member in members if (ready := ready_capture(vault, member["source_id"]))), None)
                if existing is None:
                    if (sid not in admitted and len(admitted) >= max_items) or not retry_ready(sid):
                        continue
                    if phase == "capture" and item["kind"] == "research_topic" and item["mode"] in {"skim", "digest"}:
                        job["stage"] = "paper"
                        checkpoint()
                        continue
                    if phase == "asr":
                        metadata = job.get("media_metadata", [])
                        estimate = audio_minutes(job)
                        if max_asr_minutes > 0 and asr_minutes + estimate > max_asr_minutes:
                            skipped.append({"source_id": sid, "reason": "budget_max_asr_minutes"})
                            continue
                        if asr_engine() is None or not can_start():
                            continue
                        if not job.get("pre_triage_done") and subscriptions.get(item["sub_id"], {}).get("pre_triage_before_asr"):
                            preview = max(metadata, default={}, key=lambda row: len(row.get("description", "")))
                            duration = preview.get("duration_seconds")
                            if isinstance(duration, (int, float)) and duration >= 900 and len(" ".join(preview.get("description", "").split())) >= 120:
                                if (model := local_task()) and pre_triage_media(vault, {**item, **preview}, client=model):
                                    complete(sid, job, "filtered")
                                    continue
                            job["pre_triage_done"] = True
                            checkpoint()
                        if not can_start():
                            break
                        asr_minutes += estimate
                    if job["stage"] == "paper":
                        verdict = _screen_arxiv(vault, item, archive, observed_at, skipped, cached_only=True)
                        if verdict is None and item.get("abstract_complete") and item.get("abstract") and (model := local_task()):
                            verdict = _screen_arxiv(vault, item, archive, observed_at, skipped, client=model)
                        if verdict is None:
                            continue
                        checkpoint()
                        if verdict["decision"] == "skip":
                            skipped.append({"source_id": item["source_id"], "reason": "arxiv_triage_skip"})
                            complete(sid, job, "filtered")
                            continue
                        if not can_start():
                            break
                    admitted.add(sid)
                    data, primary, missing, errors = _staged_capture_group(
                        vault, job, adapter=adapter if phase == "asr" else None,
                        fetcher=fetcher, capture_fn=capture_fn, blocked_sub_ids=blocked_sub_ids,
                        screened=job["stage"] == "paper",
                    )
                    if data is None:
                        if missing:
                            job.update(stage="asr", asr_members=[row["source_id"] for row in missing], media_metadata=missing)
                            report(job, "pending_asr")
                        elif errors:
                            reason, exc = next((entry for entry in errors if entry[0] != "blocked_access"), errors[0])
                            code = exc.error_code if isinstance(exc, WikiError) else "CAPTURE_FAILED"
                            if reason == "engine_deferred":
                                engines["asr"] = "failed"
                            else:
                                retries[sid] = _retry_record(retries.get(sid, {}), clock(), state=reason, code=code)
                            failed.append({"source_id": sid, "error_code": code, "reason": reason})
                            if reason == "blocked_access":
                                complete(sid, job, reason)
                        checkpoint()
                        continue
                    job["version"] = data["version"]
                    captured.append({
                        "source_id": primary["source_id"], "version": job["version"],
                        "evidence_path": data.get("evidence_path"), "mode": item["mode"], "sub_id": item["sub_id"],
                    })
                else:
                    primary, ready = existing
                    job["version"] = ready[0]
                for member in members:
                    if member is not primary and _link_mirror(vault, primary["source_id"], member, aliases):
                        state["deduped_to"] = aliases
                        entries.pop(member["source_id"], None)
                job["item"] = {**primary, "mode": item["mode"], "sub_id": item["sub_id"],
                               "matched_sub_ids": item.get("matched_sub_ids", [])}
                retries.pop(sid, None)
                source_sub_map[primary["source_id"]] = item["sub_id"]
                if item["mode"] == "capture":
                    complete(sid, job, "ready")
                else:
                    job["stage"] = "triage"
                    report(job, "pending_triage")
                    checkpoint()
                continue

            source_id = item["source_id"]
            if item["mode"] == "capture":
                complete(sid, job, "ready")
                continue
            version = job["version"]
            saved = archive.get(source_id, {}).get("verdict")
            try:
                if phase == "triage" and saved and saved.get("decision") in {"skim_only", "recommend_deep"}:
                    try:
                        result = persist_arxiv_abstract_triage(
                            vault, source_id, version, saved, matched_sub_ids=item["matched_sub_ids"],
                        )
                    except WikiError as exc:
                        if exc.error_code != ErrorCode.INVALID_INPUT:
                            raise
                        archive.pop(source_id, None)
                        checkpoint()
                        continue
                    archive.pop(source_id, None)
                else:
                    model = local_task()
                    if model is None:
                        continue
                    if phase == "triage":
                        result = run_triage(
                            vault, source_id, version=version, client=model, matched_sub_ids=item.get("matched_sub_ids"),
                        )
                    else:
                        result = run_skim(vault, source_id, version=version, local=True, client=model)
            except (WikiError, OSError, ValueError) as exc:
                failed.append({"source_id": source_id, "reason": phase + "_deferred",
                               "error_code": exc.error_code if isinstance(exc, WikiError) else "PROCESSING_FAILED"})
                continue
            if not result.get("ok"):
                failed.append({"source_id": source_id, "reason": phase + "_deferred"})
                continue
            artifacts.append({"stage": phase, "source_id": source_id, "path": result.get("path")})
            if phase == "triage" and result["decision"] in {"skim_only", "recommend_deep"}:
                job.update(stage="skim", decision=result["decision"])
                report(job, "pending_skim")
                checkpoint()
            elif phase == "skim" and job["decision"] == "recommend_deep" and item["mode"] == "digest":
                job["stage"] = "digest"
                report(job, "ready")
                checkpoint()
            else:
                complete(sid, job, "filtered" if phase == "triage" else "ready")

    can_start()
    history = state.setdefault("runs", [])
    state["last_run"] = {
        "synced_at": observed_at, "captured": len(captured), "failed": len(failed),
        "notified": len(notifications), "skipped": len(skipped),
    }
    cutoff = now - timedelta(days=14)
    state["runs"] = [
        run for run in history if (started := _timestamp(run.get("synced_at"))) is not None and started >= cutoff
    ] + [{**state["last_run"], "subscription_warnings": health, "engines": engines}]
    checkpoint()

    briefings = []
    if build_briefing and "low_disk" not in stopped:
        from .briefing import build_feed_briefings

        briefings = build_feed_briefings(vault, local_day, clock(), dirty)
        checkpoint()
    digest_summary = _stage_digests(
        vault, state, active, config, now, checkpoint, local_task, can_start,
        digest_backend=digest_backend, max_digests=max_digests, digest_fn=digest_fn,
        retry_failed=retry_failed, clock=clock,
    )
    dream_summary = None
    if run_dream and "low_disk" not in stopped and can_start():
        dream_summary = dreaming()
        if (
            build_briefing
            and isinstance(dream_summary, dict)
            and any(r.get("auto_published") for r in (dream_summary.get("executed") or []))
        ):
            from .briefing import build_feed_briefings

            dirty[local_day.isoformat()] = True
            briefings = build_feed_briefings(vault, local_day, clock(), dirty)
            checkpoint()
    with sync_log_file(vault).open("a", encoding="utf-8") as log:
        log.write(json.dumps(state["last_run"], ensure_ascii=False) + "\n")
    budgets.update(selected_items=len(admitted), used_asr_minutes=asr_minutes, used_local_llm_tasks=local_used)
    return {
        **base, "captured": captured, "failed": failed, "artifacts": artifacts,
        "skipped": [{key: row[key] for key in ("source_id", "reason", "error_code") if key in row} for row in skipped],
        "briefings": briefings, "engines": engines, "subscription_warnings": health,
        "pending_tasks": dict(Counter(job["stage"] for job in queue.values())),
        "stopped_window_end": "window_end" in stopped, "skipped_outside_window": False,
        "skipped_on_battery": "battery" in stopped, "skipped_low_disk": "low_disk" in stopped,
        "sync_state_path": str(state_path), **digest_summary,
        **({"dream": dream_summary} if dream_summary is not None else {}),
    }


def _stage_digests(
    vault, state, active, config, now, checkpoint, local_task, can_start, *,
    digest_backend, max_digests, digest_fn, retry_failed, clock,
):
    from .auto_digest import (
        find_pending_digest_sources,
        read_auto_digest_config,
        run_auto_digest,
    )
    from .local_ops import _context, run_local_digest
    from .triage import _read_triage, _visuals_hash

    digested, failed, skipped = [], [], []
    summary = {"digested": digested, "digest_failed": failed, "digest_skipped": skipped, "digest_budget": {}}
    if config.get("enabled") is not True:
        if config:
            summary["digest_budget"] = {"enabled": False, "skipped_reason": "auto_digest_disabled"}
        return summary
    pending = {job["item"]["source_id"]: job["item"]["sub_id"] for job in active.values()
               if job["stage"] == "digest" and job["item"]["mode"] == "digest"}
    unfinished = {row["source_id"] for row in find_pending_digest_sources(
        vault, source_sub_map=pending, digest_sub_ids=set(pending.values()),
    )}
    daily = state.setdefault("daily_digest_counts", {})
    day_key = now.strftime("%Y-%m-%d")
    daily_used = daily.get(day_key, 0)
    remaining = max(0, config["max_digests_per_day"] - daily_used)
    run_limit = min(remaining, max(0, max_digests if max_digests is not None else config["max_digests_per_run"]))
    attempted = 0
    retries = state.setdefault("digest_retries", {})
    queue = state["feed_queue"]
    for sid, job in active.items():
        if sid not in queue or job["stage"] != "digest":
            continue
        item = job["item"]
        source_id = item["source_id"]
        if source_id not in pending:
            continue
        if not can_start():
            break
        version = job["version"]
        if source_id not in unfinished and (ready := ready_capture(vault, source_id)) and version == ready[0]:
            queue.pop(sid)
            checkpoint()
            continue
        if attempted >= run_limit or daily_used >= config["max_digests_per_day"]:
            reason = "budget_daily_digests" if daily_used >= config["max_digests_per_day"] else "budget_max_digests_per_run"
            skipped.append({"source_id": source_id, "reason": reason})
            continue
        if retry_failed:
            retries.pop(source_id, None)
        retry = retries.get(source_id, {})
        until = _timestamp(retry.get("next_retry_after"))
        if retry.get("exhausted") or (until is not None and until > now):
            continue
        policy = next((sub for sub in list_subscriptions(vault) if sub["sub_id"] == item["sub_id"]), None)
        if not policy or policy["mode"] != "digest" or read_auto_digest_config(vault).get("enabled") is not True:
            continue
        try:
            ctx = _context(vault, source_id, version)
            path = vault.checked_path(ctx["out_dir"] / "triage.json")
            verdict = _read_triage(path, ctx["evidence_hash"], _visuals_hash(ctx))
            if not verdict or verdict.get("decision") != "recommend_deep":
                job["stage"] = "triage"
                checkpoint()
                continue
            private = effective_source_privacy_by_id(vault, source_id, version=version) == "local_only"
            backend = "local" if private else digest_backend or config["backend"]
            if len(ctx["evidence_text"]) > config["max_source_chars"]:
                skipped.append({"source_id": source_id, "reason": "exceeds_max_source_chars"})
                queue.pop(sid)
                checkpoint()
                continue
            model = local_task() if backend == "local" else None
            if backend == "local" and model is None:
                skipped.append({"source_id": source_id, "reason": "local_digest_deferred"})
                continue
            if not can_start():
                break
            attempted += 1
            daily_used += 1
            daily[day_key] = daily_used
            checkpoint()
            if backend == "local":
                outcome = run_local_digest(vault, source_id, version=version, client=model)
            elif digest_fn:
                outcome = digest_fn(vault, source_id)
            else:
                outcome = run_auto_digest(
                    vault, source_id, version=version, backend=backend,
                    command_template=config.get("command_template"), max_source_chars=config["max_source_chars"],
                )
            if outcome.get("ok"):
                digested.append({"source_id": source_id, **outcome})
                if outcome.get("reused"):
                    daily_used -= 1
                    daily[day_key] = daily_used
                retries.pop(source_id, None)
                queue.pop(sid)
            elif outcome.get("skipped"):
                skipped.append({"source_id": source_id, "reason": outcome.get("reason")})
                daily_used -= 1
                daily[day_key] = daily_used
            else:
                failed.append({"source_id": source_id, "reason": "digest_validation_failed"})
                if backend != "local":
                    retries[source_id] = _retry_record(retry, clock())
        except (WikiError, OSError, ValueError) as exc:
            failed.append({"source_id": source_id, "error_code": exc.error_code if isinstance(exc, WikiError) else "DIGEST_FAILED"})
            if not _staged_engine_error(exc):
                retries[source_id] = _retry_record(retry, clock())
        checkpoint()
    summary["digest_budget"] = {
        "enabled": True, "daily_used": daily_used, "daily_limit": config["max_digests_per_day"], "run_limit": run_limit,
    }
    return summary


def sync_subscriptions(
    vault: Vault,
    *,
    sub_id: str | None = None,
    limit: int = 10,
    max_items: int = DEFAULT_MAX_ITEMS_PER_RUN,
    max_asr_minutes: int = DEFAULT_MAX_ASR_MINUTES,
    asr_name: str = "auto",
    dry_run: bool = False,
    clippings_only: bool = False,
    include_clippings: bool = False,
    staged: bool = False,
    build_briefing: bool = False,
    retry_failed: bool = False,
    fetcher=None,
    capture_fn=None,
    now_iso: str | None = None,
    window: str | None = None,
    include_backfill: bool = False,
    ac_only: bool = False,
    prevent_sleep: bool = False,
    with_digest: bool = False,
    max_digests: int | None = None,
    digest_backend: str | None = None,
    digest_fn=None,
    run_dream: bool = False,
    dream_max_topics: int | None = None,
    dream_backend: str | None = None,
    dream_ai_router: bool = False,
    dream_fn=None,
    power_check_fn=None,
    clock_fn=None,
) -> dict[str, Any]:
    if dream_ai_router and (not staged or not run_dream or clippings_only):
        raise WikiError(ErrorCode.INVALID_INPUT, "--dream-ai-router requires staged --dream sync without --clippings-only.")
    if clippings_only and (sub_id is not None or with_digest):
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            "--clippings-only cannot be combined with a subscription ID or --with-digest.",
        )
    now = now_iso or utc_now_iso()
    now_dt = datetime.fromisoformat(now.replace("Z", "+00:00"))
    parsed_window = parse_time_window(window) if window is not None else None
    window_clock = clock_fn or (
        (lambda: now_dt)
        if now_iso is not None
        else (lambda: datetime.now().astimezone())
    )
    entry_dt = now_dt if now_iso is not None and not staged else window_clock()
    if parsed_window and not is_within_time_window(entry_dt, parsed_window):
        return {
            "ok_sync": True,
            "skipped_outside_window": True,
            "skipped_on_battery": False,
            "stopped_window_end": False,
            "captured": [],
            "failed": [],
            "notify_items": [],
            "skipped": [],
            "digested": [],
            "digest_failed": [],
            "digest_skipped": [],
            "digest_budget": {},
            "budgets": {},
        }
    check_power = ac_only and (not dry_run or dream_ai_router)
    on_ac_power = power_check_fn or is_on_ac_power
    if check_power and not on_ac_power():
        return {
            "ok_sync": True,
            "skipped_outside_window": False,
            "skipped_on_battery": True,
            "stopped_window_end": False,
            "captured": [],
            "failed": [],
            "notify_items": [],
            "skipped": [],
            "digested": [],
            "digest_failed": [],
            "digest_skipped": [],
            "digest_budget": {},
            "budgets": {},
        }
    if staged and not dry_run and not _disk_ready(vault):
        return {"skipped_low_disk": True, "captured": [], "failed": [], "budgets": {}}
    stopped = set()

    def can_start():
        if parsed_window and not is_within_time_window(window_clock(), parsed_window):
            stopped.add("window_end")
        if not stopped:
            if check_power and not on_ac_power():
                stopped.add("battery")
            elif not dry_run and not _disk_ready(vault):
                stopped.add("low_disk")
        return not stopped
    lock_context = (
        contextlib.nullcontext(True)
        if dry_run
        else acquire_sync_lock(vault.checked_path(sync_lock_file(vault)))
    )
    with contextlib.ExitStack() as stack:
        locked = stack.enter_context(lock_context)
        stack.enter_context(prevent_idle_sleep(prevent_sleep and not dry_run))
        if not locked:
            return {
                "ok_sync": True,
                "skipped_locked": True,
                "reason": "Another feed sync is already running.",
                "captured": [],
                "failed": [],
                "notify_items": [],
                "skipped": [],
                "budgets": {},
                "skipped_outside_window": False,
                "skipped_on_battery": False,
                "stopped_window_end": False,
                "digested": [],
                "digest_failed": [],
                "digest_skipped": [],
                "digest_budget": {},
            }
        additional_results = {}
        # The CLI opts in; legacy MCP sync must never expose local clipping details.
        if clippings_only or (not staged and include_clippings and sub_id is None):
            additional_results["clippings"] = scan_clippings(vault, dry_run=dry_run)
        if clippings_only:
            return {
                "clippings_only": True,
                "dry_run": dry_run,
                "synced_at": now,
                "captured": [],
                "failed": [],
                **additional_results,
            }

        if not dry_run:
            rotate_sync_log_if_needed(sync_log_file(vault))
        state_path = vault.checked_path(sync_state_file(vault))
        state = _read_json(state_path, {"retries": {}, "last_run": {}})
        retries = state.setdefault("retries", {})
        subscriptions = {
            s["sub_id"]: normalize_subscription_policy(s)
            for s in list_subscriptions(vault)
        }
        check_limit = (
            max(
                [limit]
                + [
                    int(policy.get("backfill_limit", 0))
                    for policy in subscriptions.values()
                ]
            )
            if include_backfill
            else limit
        )
        saved_cooldowns = state.get("discovery_cooldowns")
        cooldowns = dict(saved_cooldowns) if isinstance(saved_cooldowns, dict) else {}
        check = check_subscriptions(
            vault, sub_id=sub_id, limit=check_limit, mark_seen=False, fetcher=fetcher,
            discovery_cooldowns=cooldowns, now_iso=now,
            **({
                "staged": True, "can_start": can_start,
                "deferred_sub_ids": _staged_discovery(vault, state, now_dt, retry_failed=retry_failed),
            } if staged else {}),
        )
        discovery = []
        cooldowns_changed = False
        for result in check["results"]:
            if result.get("kind") != "bilibili_channel":
                continue
            sid = result["sub_id"]
            until = result.get("cooldown_until")
            if result.get("bilibili_blocked"):
                detected_at = now_dt if now_iso is not None else datetime.now(timezone.utc)
                until = (detected_at + timedelta(seconds=BACKOFF_SECONDS[0])).isoformat()
                cooldowns[sid] = until
                cooldowns_changed = True
            elif until is None and sid in cooldowns:
                del cooldowns[sid]
                cooldowns_changed = True
            discovery.append({
                "sub_id": sid,
                "ok": result["ok"],
                "discovery_route": result.get("discovery_route"),
                **({"cooldown_until": until} if until else {}),
                **({key: result[key] for key in (("error_code",) if staged else ("error_code", "message")) if key in result}),
            })
        if discovery:
            additional_results["discovery"] = discovery
        if cooldowns_changed and not dry_run:
            state["discovery_cooldowns"] = cooldowns
            atomic_write_json(state_path, state)
        if retry_failed:
            for result in check.get("results", []):
                for item in result.get("new_items", []):
                    retries.pop(item["source_id"], None)
        notify: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        candidates = []
        backfill_eligible: dict[str, int] = {}
        for result in check["results"]:
            if not result.get("ok"):
                continue
            policy = subscriptions[result["sub_id"]]
            for item in result["new_items"]:
                enriched = {
                    **item,
                    "sub_id": result["sub_id"],
                    "sub_name": result["name"],
                    "kind": result["kind"],
                    "mode": policy["mode"],
                }
                if policy["mode"] == "notify":
                    notify.append(enriched)
                    continue
                if include_backfill:
                    used = backfill_eligible.get(result["sub_id"], 0)
                    if used >= policy["backfill_limit"]:
                        skipped.append({**enriched, "reason": "backfill_limit"})
                        continue
                    backfill_eligible[result["sub_id"]] = used + 1
                reason = None
                published = _extract_item_date(item.get("published", ""))
                if (
                    not include_backfill
                    and policy.get("auto_since")
                    and published
                    and published < policy["auto_since"]
                ):
                    reason = "before_auto_since"
                duration = item.get("duration_seconds")
                min_dur = policy["min_duration_seconds"]
                if (
                    not reason
                    and min_dur > 0
                    and duration is not None
                    and duration < min_dur
                ):
                    reason = "below_min_duration"
                for word in policy["exclude_keywords"]:
                    if (
                        not reason
                        and word.casefold() in str(item.get("title", "")).casefold()
                    ):
                        reason = "excluded_keyword"
                retry = retries.get(item["source_id"], {})
                if not staged and not reason and not retry_failed and retry:
                    if retry.get("exhausted"):
                        reason = "retry_exhausted"
                    elif (
                        retry.get("next_retry_after")
                        and datetime.fromisoformat(
                            retry["next_retry_after"].replace("Z", "+00:00")
                        )
                        > now_dt
                    ):
                        reason = "retry_backoff"
                if reason:
                    skipped.append({**enriched, "reason": reason})
                    continue
                fast = (
                    result["kind"] == "research_topic"
                    or item.get("has_publisher_transcript")
                    or result["kind"] == "youtube_channel"
                    or (result["kind"] == "ir_rss" and "episode_hint" not in item)
                )
                candidates.append((0 if fast else 1, enriched))
        aliases = state.get("deduped_to")
        aliases = dict(aliases) if isinstance(aliases, dict) else {}
        candidates, reused = _plan_grouped_captures(
            vault, candidates, check["results"], subscriptions, aliases, skipped, dry_run
        )
        if aliases and not dry_run:
            state["deduped_to"] = aliases
        if staged:
            if include_clippings and sub_id is None and can_start():
                additional_results["clippings"] = scan_clippings(vault, dry_run=dry_run)
            return _sync_stages(
                vault, state, state_path, now_dt, subscriptions, candidates, notify, skipped,
                check=check, aliases=aliases, reused=reused, sub_id=sub_id,
                additional_results=additional_results, dry_run=dry_run, build_briefing=build_briefing,
                max_items=max_items, max_asr_minutes=max_asr_minutes, asr_name=asr_name,
                with_digest=with_digest, max_digests=max_digests, digest_backend=digest_backend,
                digest_fn=digest_fn, retry_failed=retry_failed, fetcher=fetcher, capture_fn=capture_fn,
                can_start=can_start, stopped=stopped, clock=window_clock,
                run_dream=run_dream, dream_max_topics=dream_max_topics,
                dream_backend=dream_backend, dream_ai_router=dream_ai_router, dream_fn=dream_fn,
            )
        digest_config = {}
        if with_digest:
            from .auto_digest import read_auto_digest_config

            digest_config = read_auto_digest_config(vault)
        archive = state.get("arxiv_triage")
        archive = dict(archive) if isinstance(archive, dict) else {}
        if archive and not dry_run and digest_config.get("enabled") is True:
            _resume_arxiv_triage(vault, check["results"], subscriptions, archive, skipped)
        screenings = {}
        candidates.sort(key=lambda pair: pair[0])
        plan = []
        asr_minutes = 0.0
        for priority, item in candidates:
            if len(plan) >= max_items:
                skipped.append({**{key: value for key, value in item.items() if key != "_mirror"}, "reason": "budget_max_items"})
                continue
            if item["kind"] == "research_topic" and item["mode"] == "digest" and digest_config.get("enabled") is True:
                if dry_run:
                    item["arxiv_triage_pending"] = True
                else:
                    if parsed_window and not is_within_time_window(window_clock(), parsed_window):
                        continue
                    verdict = _screen_arxiv(vault, item, archive, now, skipped)
                    if verdict is None:
                        continue
                    if verdict["decision"] == "skip":
                        skipped.append({**item, "reason": "arxiv_triage_skip"})
                        continue
                    screenings[item["source_id"]] = verdict
            mirror = item.get("_mirror")
            if mirror:
                durations = [entry.get("duration_seconds") or 1800 for entry in (item, mirror)]
                estimate = max(durations) / 60.0
                priority = int(asr_name != "none")
            else:
                estimate = (item.get("duration_seconds") or 1800) / 60.0
            if (
                priority
                and max_asr_minutes > 0
                and asr_minutes + estimate > max_asr_minutes
            ):
                skipped.append({**{key: value for key, value in item.items() if key != "_mirror"}, "reason": "budget_max_asr_minutes"})
                continue
            plan.append(item)
            if priority:
                asr_minutes += estimate
        budgets = {
            "max_items": max_items,
            "selected_items": len(plan),
            "max_asr_minutes": max_asr_minutes,
            "planned_asr_minutes": asr_minutes,
        }
        if dry_run:
            plan = [{k: v for k, v in item.items() if not k.startswith("_")} for item in plan]
            digest_summary = None
            if with_digest:
                cfg = digest_config
                daily = state.get("daily_digest_counts", {})
                used = int(daily.get(now_dt.strftime("%Y-%m-%d"), 0))
                candidates = (
                    [item for item in plan if item.get("mode") == "digest"]
                    if cfg.get("enabled") is True
                    else []
                )
                source_sub_map = dict(state.get("source_sub_map", {}))
                digest_sub_ids = {
                    sid
                    for sid, policy in subscriptions.items()
                    if policy.get("mode") == "digest"
                }
                for result in check.get("results", []):
                    if result.get("sub_id") in digest_sub_ids:
                        for item in result.get("items", []):
                            source_id = item.get("captured_source_id") or item["source_id"]
                            if item.get("already_captured") and not ready_mirror_primary(vault, aliases, source_id):
                                source_sub_map[source_id] = result["sub_id"]
                if cfg.get("enabled") is True:
                    from .auto_digest import find_pending_digest_sources

                    known_ids = {item["source_id"] for item in candidates}
                    candidates.extend(
                        item
                        for item in find_pending_digest_sources(
                            vault,
                            source_sub_map=source_sub_map,
                            digest_sub_ids=digest_sub_ids,
                        )
                        if item["source_id"] not in known_ids
                        and not ready_mirror_primary(vault, aliases, item["source_id"])
                    )
                remaining = max(0, cfg["max_digests_per_day"] - used)
                requested_run_limit = (
                    max_digests
                    if max_digests is not None
                    else cfg["max_digests_per_run"]
                )
                run_limit = min(max(0, requested_run_limit), remaining)
                planned_digests = candidates[:run_limit]
                planned_skipped = [
                    {
                        **item,
                        "reason": (
                            "budget_daily_digests"
                            if remaining <= 0
                            else "budget_max_digests_per_run"
                        ),
                    }
                    for item in candidates[run_limit:]
                ]
                digest_summary = {
                    "enabled": bool(cfg.get("enabled")),
                    "daily_used": used,
                    "daily_limit": cfg["max_digests_per_day"],
                    "run_limit": run_limit,
                    "planned_digests": planned_digests,
                    "digested": [],
                    "failed": [],
                    "skipped": planned_skipped,
                }
                if cfg.get("enabled") is not True:
                    digest_summary["skipped_reason"] = "auto_digest_disabled"
            return {
                "skipped_locked": False,
                "dry_run": True,
                "synced_at": now,
                "planned_captures": plan,
                "captured": [],
                "failed": [],
                "notify_items": notify,
                "skipped": skipped,
                "budgets": budgets,
                "planned_digests": (digest_summary or {}).get("planned_digests", []),
                "digest_skipped": (digest_summary or {}).get("skipped", []),
                "digest_budget": digest_summary,
                "skipped_outside_window": False,
                "skipped_on_battery": False,
                "stopped_window_end": False,
                **additional_results,
            }
        if archive or "arxiv_triage" in state:
            state["arxiv_triage"] = archive
            atomic_write_json(state_path, state)
        captured = []
        failed = []
        seen = {}
        for item in reused:
            seen.setdefault(item["sub_id"], []).append(item["source_id"])
        stopped_window_end = False
        for planned in plan:
            if parsed_window and not is_within_time_window(
                window_clock(), parsed_window
            ):
                stopped_window_end = True
                break
            item = {key: value for key, value in planned.items() if not key.startswith("_")}
            mirror = planned.get("_mirror")
            verdict = screenings.get(item["source_id"])
            try:
                adapter = resolve_asr_adapter(asr_name, vault=vault) if capture_fn is None else None
                if mirror:
                    data, item, alternate = _capture_show_pair(
                        vault, item, mirror, asr_adapter=adapter, fetcher=fetcher, capture_fn=capture_fn
                    )
                    if _link_mirror(vault, item["source_id"], alternate, aliases):
                        state["deduped_to"] = aliases
                        seen.setdefault(alternate["sub_id"], []).append(alternate["source_id"])
                        retries.pop(alternate["source_id"], None)
                else:
                    data = _capture_candidate(
                        vault, item, asr_adapter=adapter, fetcher=fetcher, capture_fn=capture_fn,
                        screened=verdict is not None,
                    )
                entry = {
                    "source_id": item["source_id"],
                    "version": data.get("version"),
                    "evidence_path": data.get("evidence_path"),
                    "title": item.get("title"),
                    "sub_id": item["sub_id"],
                    "sub_name": item["sub_name"],
                    "mode": item["mode"],
                    "pending_digest": item["mode"] == "digest" and (
                        verdict is None or verdict["decision"] == "recommend_deep"
                    ),
                }
                if item.get("matched_sub_ids"):
                    entry["matched_sub_ids"] = item["matched_sub_ids"]
                if verdict is not None:
                    from .triage import persist_arxiv_abstract_triage

                    persist_arxiv_abstract_triage(
                        vault, item["source_id"], data["version"], verdict,
                        matched_sub_ids=item["matched_sub_ids"],
                    )
                    archive.pop(item["source_id"], None)
                captured.append(entry)
                state.setdefault("source_sub_map", {})[item["source_id"]] = item["sub_id"]
                retries.pop(item["source_id"], None)
                seen.setdefault(item["sub_id"], []).append(item["source_id"])
            except Exception as exc:
                code = (
                    exc.error_code if isinstance(exc, WikiError) else "CAPTURE_FAILED"
                )
                prev = retries.get(item["source_id"], {})
                attempts = int(prev.get("attempts", 0)) + 1
                retry = {
                    "attempts": attempts,
                    "max_retries": DEFAULT_MAX_RETRIES,
                    "last_error_code": code,
                    "last_error": str(exc),
                    "last_attempt_at": now,
                    "exhausted": attempts >= DEFAULT_MAX_RETRIES,
                }
                if not retry["exhausted"]:
                    retry["next_retry_after"] = datetime.fromtimestamp(
                        now_dt.timestamp()
                        + BACKOFF_SECONDS[min(attempts - 1, len(BACKOFF_SECONDS) - 1)],
                        tz=timezone.utc,
                    ).isoformat()
                retries[item["source_id"]] = retry
                failed.append(
                    {
                        **item,
                        "error_code": code,
                        "attempts": attempts,
                        "vault_path": str(vault.root),
                    }
                )
        if seen:
            from .feeds import _load_subscriptions_raw, _save_subscriptions_raw

            with vault.write_lock():
                raw = _load_subscriptions_raw(vault)
                for sub in raw:
                    sid = sub.get("sub_id")
                    if sid in seen:
                        sub["seen_item_ids"] = list(
                            dict.fromkeys(
                                [*(sub.get("seen_item_ids") or []), *seen[sid]]
                            )
                        )[-200:]
                _save_subscriptions_raw(vault, raw)
        digest_summary = None
        digested, digest_failed, digest_skipped = [], [], []
        if with_digest and not stopped_window_end:
            from .auto_digest import (
                find_pending_digest_sources,
                run_auto_digest,
            )

            cfg = digest_config
            digest_sub_ids = {
                sid for sid, sub in subscriptions.items() if sub.get("mode") == "digest"
            }
            source_sub_map = state.setdefault("source_sub_map", {})
            for result in check.get("results", []):
                if result.get("sub_id") in digest_sub_ids:
                    for item in result.get("items", []):
                        source_id = item.get("captured_source_id") or item["source_id"]
                        if item.get("already_captured") and not ready_mirror_primary(vault, aliases, source_id):
                            source_sub_map[source_id] = result["sub_id"]
            today_key = now_dt.strftime("%Y-%m-%d")
            daily = state.setdefault("daily_digest_counts", {})
            daily_used = int(daily.get(today_key, 0))
            digest_summary = {
                "enabled": bool(cfg.get("enabled")),
                "daily_used": daily_used,
                "daily_limit": cfg["max_digests_per_day"],
                "digested": digested,
                "failed": digest_failed,
                "skipped": digest_skipped,
            }
            if cfg.get("enabled") is not True:
                digest_summary["skipped_reason"] = "auto_digest_disabled"
            else:
                pending = [
                    dict(item, sub_id=item.get("sub_id"))
                    for item in captured
                    if item.get("pending_digest")
                ]
                known = {item["source_id"] for item in captured}
                for item in find_pending_digest_sources(
                    vault, source_sub_map=source_sub_map, digest_sub_ids=digest_sub_ids
                ):
                    if item["source_id"] not in known and not ready_mirror_primary(vault, aliases, item["source_id"]):
                        pending.append(item)
                run_limit = (
                    max_digests
                    if max_digests is not None
                    else cfg["max_digests_per_run"]
                )
                run_limit = min(
                    max(0, run_limit), max(0, cfg["max_digests_per_day"] - daily_used)
                )
                for item in pending:
                    source_id = item["source_id"]
                    if source_id.startswith("arxiv-") and item.get("version"):
                        if source_id in archive:
                            digest_skipped.append({**item, "reason": "arxiv_triage_deferred"})
                            continue
                        path = vault.library_dir / source_id / item["version"] / "triage.json"
                        try:
                            triage = _read_json(vault.checked_path(path), {})
                        except WikiError as exc:
                            digest_skipped.append({**item, "reason": "arxiv_triage_deferred", "error_code": exc.error_code})
                            continue
                        if triage.get("decision") in {"skip", "skim_only"}:
                            digest_skipped.append({**item, "reason": "arxiv_triage_not_deep"})
                            continue
                    if parsed_window and not is_within_time_window(
                        window_clock(), parsed_window
                    ):
                        stopped_window_end = True
                        break
                    if daily_used >= cfg["max_digests_per_day"]:
                        digest_skipped.append(
                            {**item, "reason": "budget_daily_digests"}
                        )
                        continue
                    if len(digested) + len(digest_failed) >= run_limit:
                        digest_skipped.append(
                            {**item, "reason": "budget_max_digests_per_run"}
                        )
                        continue
                    digest_retries = state.setdefault("digest_retries", {})
                    if retry_failed:
                        digest_retries.pop(item["source_id"], None)
                    retry = digest_retries.get(item["source_id"], {})
                    if not retry_failed:
                        next_retry = retry.get("next_retry_after")
                        retry_waiting = False
                        if next_retry:
                            try:
                                retry_waiting = (
                                    datetime.fromisoformat(
                                        next_retry.replace("Z", "+00:00")
                                    )
                                    > now_dt
                                )
                            except ValueError:
                                retry_waiting = False
                        if retry.get("exhausted") or retry_waiting:
                            digest_skipped.append(
                                {
                                    **item,
                                    "reason": (
                                        "retry_exhausted"
                                        if retry.get("exhausted")
                                        else "retry_backoff"
                                    ),
                                }
                            )
                            continue
                    try:
                        outcome = (
                            digest_fn(vault, item["source_id"])
                            if digest_fn
                            else run_auto_digest(
                                vault,
                                item["source_id"],
                                version=item.get("version"),
                                backend=digest_backend or cfg["backend"],
                                command_template=cfg.get("command_template"),
                                max_source_chars=cfg["max_source_chars"],
                            )
                        )
                        if outcome.get("ok"):
                            digested.append({**item, **outcome})
                            daily_used += 1
                            daily[today_key] = daily_used
                            digest_retries.pop(
                                item["source_id"], None
                            )
                        elif outcome.get("skipped"):
                            digest_skipped.append(
                                {**item, "reason": outcome.get("reason")}
                            )
                        else:
                            previous = digest_retries.get(item["source_id"], {})
                            attempts = int(previous.get("attempts", 0)) + 1
                            failure = {
                                "attempts": attempts,
                                "exhausted": attempts >= DEFAULT_MAX_RETRIES,
                                "last_error": outcome.get(
                                    "message", "Digest validation failed"
                                ),
                                "last_attempt_at": now,
                            }
                            if attempts < DEFAULT_MAX_RETRIES:
                                failure["next_retry_after"] = datetime.fromtimestamp(
                                    now_dt.timestamp()
                                    + BACKOFF_SECONDS[
                                        min(attempts - 1, len(BACKOFF_SECONDS) - 1)
                                    ],
                                    tz=timezone.utc,
                                ).isoformat()
                            digest_retries[item["source_id"]] = failure
                            digest_failed.append(
                                {**item, **outcome, "attempts": attempts}
                            )
                    except Exception as exc:
                        previous = digest_retries.get(item["source_id"], {})
                        attempts = int(previous.get("attempts", 0)) + 1
                        failure = {
                            "attempts": attempts,
                            "exhausted": attempts >= DEFAULT_MAX_RETRIES,
                            "last_error": str(exc),
                            "last_attempt_at": now,
                        }
                        if attempts < DEFAULT_MAX_RETRIES:
                            failure["next_retry_after"] = datetime.fromtimestamp(
                                now_dt.timestamp()
                                + BACKOFF_SECONDS[
                                    min(attempts - 1, len(BACKOFF_SECONDS) - 1)
                                ],
                                tz=timezone.utc,
                            ).isoformat()
                        digest_retries[item["source_id"]] = failure
                        digest_failed.append(
                            {**item, "message": str(exc), "attempts": attempts}
                        )
                digest_summary.update(
                    {"daily_used": daily_used, "run_limit": run_limit}
                )
        state["last_run"] = {
            "synced_at": now,
            "captured": len(captured),
            "failed": len(failed),
            "notified": len(notify),
            "skipped": len(skipped),
        }
        atomic_write_json(state_path, state)
        report_path = inbox_updates_file(vault)
        atomic_write_text(
            report_path, _render_report(now, captured, notify, failed, digest_summary)
        )
        with sync_log_file(vault).open("a", encoding="utf-8") as log:
            log.write(json.dumps(state["last_run"], ensure_ascii=False) + "\n")
        return {
            "skipped_locked": False,
            "dry_run": False,
            "synced_at": now,
            "captured": captured,
            "failed": failed,
            "notify_items": notify,
            "skipped": skipped,
            "budgets": budgets,
            "skipped_outside_window": False,
            "skipped_on_battery": False,
            "stopped_window_end": stopped_window_end,
            "digested": digested,
            "digest_failed": digest_failed,
            "digest_skipped": digest_skipped,
            "digest_budget": digest_summary,
            "inbox_report_path": str(report_path),
            "sync_state_path": str(state_path),
            **additional_results,
        }
