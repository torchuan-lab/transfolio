"""Cross-platform automated subscription synchronization."""

from __future__ import annotations

import contextlib
import ctypes
import glob
import json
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

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None
try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None

from .asr import resolve_asr_adapter
from .capture import (
    capture_url,
    ready_capture,
    record_alternate_url,
    safe_alternate_url,
)
from .clippings import scan_clippings
from .errors import ErrorCode, WikiError
from .feeds import (
    check_subscriptions,
    list_subscriptions,
    normalize_subscription_policy,
)
from .privacy import effective_source_privacy_by_id
from .vault import (
    Vault,
    atomic_write_json,
    atomic_write_text,
    sha256_bytes,
    utc_now_iso,
)

DEFAULT_MAX_ITEMS_PER_RUN = 3
DEFAULT_MAX_ASR_MINUTES = 180
DEFAULT_MAX_RETRIES = 3
BACKOFF_SECONDS = (1800, 7200, 28800)
MAX_SYNC_LOG_BYTES = 5 * 1024 * 1024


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
        preferred = item if item["mode"] == "digest" and current["mode"] != "digest" else current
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


def _screen_arxiv(vault, item, archive, now, skipped):
    from .triage import (
        interests_fingerprint,
        read_interests_config,
        run_arxiv_abstract_triage,
    )

    source_id = item["source_id"]
    if not item.get("abstract_complete") or not item.get("abstract"):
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
    try:
        verdict = run_arxiv_abstract_triage(vault, item, matched_sub_ids=item["matched_sub_ids"])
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
    power_check_fn=None,
    clock_fn=None,
) -> dict[str, Any]:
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
    entry_dt = now_dt if now_iso is not None else window_clock()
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
    if ac_only and not dry_run and not (power_check_fn or is_on_ac_power)():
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
        if clippings_only or (include_clippings and sub_id is None):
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
                **({key: result[key] for key in ("error_code", "message") if key in result}),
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
                if not reason and not retry_failed and retry:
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
