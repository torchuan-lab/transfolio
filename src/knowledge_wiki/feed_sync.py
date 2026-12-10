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
from .capture import capture_url
from .clippings import scan_clippings
from .errors import ErrorCode, WikiError
from .feeds import (
    check_subscriptions,
    list_subscriptions,
    normalize_subscription_policy,
)
from .vault import Vault, atomic_write_json, atomic_write_text, utc_now_iso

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
        candidates.sort(key=lambda pair: pair[0])
        plan = []
        asr_minutes = 0.0
        for priority, item in candidates:
            if len(plan) >= max_items:
                skipped.append({**item, "reason": "budget_max_items"})
                continue
            estimate = (item.get("duration_seconds") or 1800) / 60.0
            if (
                priority
                and max_asr_minutes > 0
                and asr_minutes + estimate > max_asr_minutes
            ):
                skipped.append({**item, "reason": "budget_max_asr_minutes"})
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
            digest_summary = None
            if with_digest:
                from .auto_digest import read_auto_digest_config

                cfg = read_auto_digest_config(vault)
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
                            if item.get("already_captured"):
                                source_sub_map[item.get("captured_source_id") or item["source_id"]] = result["sub_id"]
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
        captured = []
        failed = []
        seen = {}
        stopped_window_end = False
        for item in plan:
            if parsed_window and not is_within_time_window(
                window_clock(), parsed_window
            ):
                stopped_window_end = True
                break
            try:
                capture_options = {"episode_hint": item.get("episode_hint"), "fetcher": fetcher}
                if (
                    item["kind"] in {"podcast_rss", "ir_rss"}
                    and item.get("episode_hint")
                    and item.get("guid")
                ):
                    capture_options["episode_guid"] = item["guid"]
                if capture_fn:
                    data = capture_fn(vault, item["url"], **capture_options)
                else:
                    adapter = resolve_asr_adapter(asr_name, vault=vault)
                    data = capture_url(vault, item["url"], asr_adapter=adapter, **capture_options)
                if "episode_guid" in capture_options and data.get("source_id") != item["source_id"]:
                    raise WikiError(
                        ErrorCode.FETCH_FAILED,
                        f"Capture returned a different source for the requested episode: {item['source_id']}.",
                        stage="select_episode",
                    )
                entry = {
                    "source_id": item["source_id"],
                    "version": data.get("version"),
                    "evidence_path": data.get("evidence_path"),
                    "title": item.get("title"),
                    "sub_id": item["sub_id"],
                    "sub_name": item["sub_name"],
                    "mode": item["mode"],
                    "pending_digest": item["mode"] == "digest",
                }
                captured.append(entry)
                state.setdefault("source_sub_map", {})[item["source_id"]] = item[
                    "sub_id"
                ]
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
                read_auto_digest_config,
                run_auto_digest,
            )

            cfg = read_auto_digest_config(vault)
            digest_sub_ids = {
                sid for sid, sub in subscriptions.items() if sub.get("mode") == "digest"
            }
            source_sub_map = state.setdefault("source_sub_map", {})
            for result in check.get("results", []):
                if result.get("sub_id") in digest_sub_ids:
                    for item in result.get("items", []):
                        if item.get("already_captured"):
                            source_sub_map[item.get("captured_source_id") or item["source_id"]] = result["sub_id"]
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
                    if item.get("mode") == "digest"
                ]
                known = {item["source_id"] for item in pending}
                for item in find_pending_digest_sources(
                    vault, source_sub_map=source_sub_map, digest_sub_ids=digest_sub_ids
                ):
                    if item["source_id"] not in known:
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
