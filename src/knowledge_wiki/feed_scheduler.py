"""Pluggable feed scheduling backends with platform-neutral audit metadata."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import plistlib
import re
import shlex
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from .errors import ErrorCode, WikiError
from .feed_sync import parse_time_window, read_sync_status
from .vault import Vault, atomic_write_json

_LAUNCHCTL_TIMEOUT_SECONDS = 15


@dataclass(frozen=True)
class ScheduleSpec:
    vault_path: Path
    job_id: str
    every_seconds: int | None
    daily_time: tuple[int, int] | None
    max_items: int
    max_asr_minutes: int
    asr_name: str
    python_executable: str
    src_dir: str
    log_path: Path
    window: str | None = None
    include_backfill: bool = False
    ac_only: bool = False
    prevent_sleep: bool = False
    with_digest: bool = False
    max_digests: int | None = None
    digest_backend: str | None = None
    build_briefing: bool = False

    def command_argv(self) -> list[str]:
        argv = [
            self.python_executable,
            "-m",
            "knowledge_wiki.cli",
            "--vault",
            str(self.vault_path),
            "feed",
            "sync",
            "--max-items",
            str(self.max_items),
            "--max-asr-minutes",
            str(self.max_asr_minutes),
            "--asr",
            self.asr_name,
        ]
        for flag, value in (
            ("--window", self.window),
            ("--max-digests", self.max_digests),
            ("--digest-backend", self.digest_backend),
        ):
            if value is not None:
                argv.extend([flag, str(value)])
        for enabled, flag in (
            (self.include_backfill, "--include-backfill"),
            (self.ac_only, "--ac-only"),
            (self.prevent_sleep, "--prevent-sleep"),
            (self.with_digest, "--with-digest"),
            (self.build_briefing, "--build-briefing"),
        ):
            if enabled:
                argv.append(flag)
        return argv


def parse_every_interval(expr: str) -> int:
    match = re.fullmatch(r"\s*(\d+)\s*([mhd])\s*", expr, re.I)
    if not match:
        raise WikiError(ErrorCode.INVALID_INPUT, f"Invalid interval: {expr}")
    seconds = (
        int(match.group(1)) * {"m": 60, "h": 3600, "d": 86400}[match.group(2).lower()]
    )
    if seconds < 300:
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            "Feed schedule interval must be at least 300 seconds",
        )
    return seconds


def parse_daily_time(expr: str) -> tuple[int, int]:
    match = (
        re.fullmatch(r"(\d{2}):(\d{2})", expr.strip())
        if isinstance(expr, str)
        else None
    )
    if not match or int(match.group(1)) > 23 or int(match.group(2)) > 59:
        raise WikiError(ErrorCode.INVALID_INPUT, f"Invalid daily time: {expr}")
    return int(match.group(1)), int(match.group(2))


class FeedSchedulerAdapter(Protocol):
    backend_name: str
    platform_name: str

    def install(
        self,
        vault: Vault,
        spec: ScheduleSpec,
        *,
        load: bool = True,
        artifact_dir: Path | None = None,
    ): ...
    def status(self, vault: Vault, *, artifact_dir: Path | None = None): ...
    def uninstall(
        self, vault: Vault, *, unload: bool = True, artifact_dir: Path | None = None
    ): ...


def _metadata_path(vault: Vault) -> Path:
    return vault.root / ".knowledge-wiki" / "schedule.json"


def _jsonable_spec(spec: ScheduleSpec) -> dict:
    value = asdict(spec)
    value["vault_path"] = str(spec.vault_path)
    value["log_path"] = str(spec.log_path)
    value["daily_time"] = list(spec.daily_time) if spec.daily_time else None
    if not spec.build_briefing:
        value.pop("build_briefing")
    return value


def _omlx_autostart() -> dict[str, Any]:
    hint = "Check that oMLX starts after login so scheduled capture can resume local model work."
    if platform.system() == "Darwin":
        try:
            disabled = subprocess.run(
                ["launchctl", "print-disabled", f"gui/{os.getuid()}"],
                capture_output=True, text=True, timeout=_LAUNCHCTL_TIMEOUT_SECONDS,
            )
            if disabled.returncode == 0:
                for folder in (Path.home() / "Library/LaunchAgents", Path("/Library/LaunchAgents")):
                    for path in folder.glob("*omlx*.plist"):
                        try:
                            spec = plistlib.loads(path.read_bytes())
                        except (OSError, ValueError, plistlib.InvalidFileException, OverflowError):
                            continue
                        label = spec.get("Label") if isinstance(spec, dict) else None
                        if isinstance(label, str) and (spec.get("RunAtLoad") is True or spec.get("KeepAlive") is True):
                            if not re.search(rf'"{re.escape(label)}"\s*=>\s*(?:disabled|true)\b', disabled.stdout):
                                return {"confirmed": True}
        except (OSError, subprocess.TimeoutExpired):
            pass
    return {"confirmed": False, "hint": hint}


class MacOSLaunchdScheduler:
    backend_name = "macos-launchd"
    platform_name = "Darwin"

    def _label(self, vault):
        return (
            "com.knowledge-wiki.feed-sync."
            + hashlib.sha256(str(vault.root.resolve()).encode()).hexdigest()[:8]
        )

    def _path(self, vault, artifact_dir):
        return (artifact_dir or Path.home() / "Library" / "LaunchAgents") / (
            self._label(vault) + ".plist"
        )

    def install(
        self,
        vault: Vault,
        spec: ScheduleSpec,
        *,
        load: bool = True,
        artifact_dir: Path | None = None,
    ):
        path = self._path(vault, artifact_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        item = {
            "Label": self._label(vault),
            "ProgramArguments": spec.command_argv(),
            "WorkingDirectory": str(vault.root),
            "EnvironmentVariables": {"PYTHONPATH": spec.src_dir, "PYTHONUTF8": "1"},
            "StandardOutPath": str(spec.log_path),
            "StandardErrorPath": str(spec.log_path),
            "RunAtLoad": False,
        }
        if spec.every_seconds is not None:
            item["StartInterval"] = spec.every_seconds
        else:
            item["StartCalendarInterval"] = {
                "Hour": spec.daily_time[0],
                "Minute": spec.daily_time[1],
            }
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_bytes(plistlib.dumps(item, fmt=plistlib.FMT_XML))
        os.replace(temp, path)
        if load and platform.system() == "Darwin":
            uid = str(os.getuid())
            try:
                subprocess.run(
                    ["launchctl", "bootout", f"gui/{uid}", str(path)],
                    check=False, capture_output=True, timeout=_LAUNCHCTL_TIMEOUT_SECONDS,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
            try:
                result = subprocess.run(
                    ["launchctl", "bootstrap", f"gui/{uid}", str(path)],
                    capture_output=True, text=True, timeout=_LAUNCHCTL_TIMEOUT_SECONDS,
                )
            except (OSError, subprocess.TimeoutExpired):
                result = None
            if result is None or result.returncode:
                try:
                    subprocess.run(["launchctl", "load", "-w", str(path)], check=False, timeout=_LAUNCHCTL_TIMEOUT_SECONDS)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        atomic_write_json(
            _metadata_path(vault),
            {
                "backend": self.backend_name,
                "platform": self.platform_name,
                "job_id": spec.job_id,
                "artifact_path": str(path),
                "spec": _jsonable_spec(spec),
                "installed_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        status = self.status(vault, artifact_dir=artifact_dir)
        if spec.window:
            status["wake_hint"] = (
                "For lid-closed MacBook scheduling, optionally configure sudo pmset repeat wakeorpoweron ...; this scheduler never runs pmset."
            )
        return status

    def status(self, vault: Vault, *, artifact_dir: Path | None = None):
        path = self._path(vault, artifact_dir)
        metadata = {}
        try:
            metadata = json.loads(_metadata_path(vault).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        running = None
        if platform.system() == "Darwin" and artifact_dir is None:
            try:
                running = (
                    subprocess.run(
                        ["launchctl", "list", self._label(vault)],
                        capture_output=True,
                        text=True,
                        timeout=_LAUNCHCTL_TIMEOUT_SECONDS,
                    ).returncode
                    == 0
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
        return {
            "supported": True,
            "backend": self.backend_name,
            "platform": self.platform_name,
            "installed": path.is_file(),
            "artifact_path": str(path),
            "metadata": metadata,
            "running": running,
            "sync_status": read_sync_status(vault),
        }

    def uninstall(
        self, vault: Vault, *, unload: bool = True, artifact_dir: Path | None = None
    ):
        path = self._path(vault, artifact_dir)
        if unload and platform.system() == "Darwin" and path.exists():
            try:
                subprocess.run(
                    ["launchctl", "bootout", f"gui/{os.getuid()}", str(path)],
                    capture_output=True, check=False, timeout=_LAUNCHCTL_TIMEOUT_SECONDS,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
            try:
                subprocess.run(
                    ["launchctl", "unload", str(path)], capture_output=True, check=False,
                    timeout=_LAUNCHCTL_TIMEOUT_SECONDS,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
        if path.exists():
            path.unlink()
        _metadata_path(vault).unlink(missing_ok=True)
        return {
            "backend": self.backend_name,
            "installed": False,
            "artifact_path": str(path),
        }


def _format_systemd_template(spec: ScheduleSpec) -> dict[str, Any]:
    """Render ready-to-use systemd user .service and .timer units for a ScheduleSpec."""
    service_name = f"{spec.job_id}.service"
    timer_name = f"{spec.job_id}.timer"
    service_path = f"~/.config/systemd/user/{service_name}"
    timer_path = f"~/.config/systemd/user/{timer_name}"
    escaped_src = spec.src_dir.replace("\\", "\\\\").replace('"', '\\"')
    cmd = shlex.join(spec.command_argv())

    service_unit = "\n".join(
        [
            "[Unit]",
            f"Description=TransFolio feed sync ({spec.job_id})",
            "",
            "[Service]",
            "Type=oneshot",
            f"WorkingDirectory={spec.vault_path}",
            f'Environment="PYTHONPATH={escaped_src}"',
            'Environment="PYTHONUTF8=1"',
            f"ExecStart={cmd}",
            f"StandardOutput=append:{spec.log_path}",
            f"StandardError=append:{spec.log_path}",
        ]
    )
    if spec.daily_time:
        hour, minute = spec.daily_time
        timer_triggers = [f"OnCalendar=*-*-* {hour:02d}:{minute:02d}:00"]
    else:
        timer_triggers = [
            "OnBootSec=5m",
            f"OnUnitActiveSec={spec.every_seconds or 21600}s",
        ]
    timer_unit = "\n".join(
        [
            "[Unit]",
            f"Description=TransFolio feed sync timer ({spec.job_id})",
            "",
            "[Timer]",
            *timer_triggers,
            "Persistent=true",
            "",
            "[Install]",
            "WantedBy=timers.target",
        ]
    )
    enable_command = f"systemctl --user daemon-reload && systemctl --user enable --now {timer_name}"
    snippet = "\n".join(
        [
            f"# {service_path}",
            service_unit,
            "",
            f"# {timer_path}",
            timer_unit,
            "",
            "# Enable and start the timer:",
            enable_command,
        ]
    )
    return {
        "service_path": service_path,
        "timer_path": timer_path,
        "service_unit": service_unit,
        "timer_unit": timer_unit,
        "enable_command": enable_command,
        "snippet": snippet,
    }


def _cron_schedule_expr(spec: ScheduleSpec) -> tuple[str, str | None]:
    """Convert ScheduleSpec timing into a standard 5-field crontab expression."""
    if spec.daily_time:
        hour, minute = spec.daily_time
        return f"{minute} {hour} * * *", None
    seconds = spec.every_seconds or 21600
    if seconds % 86400 == 0:
        days = seconds // 86400
        if days == 1:
            return "0 0 * * *", None
        if days <= 31:
            return f"0 0 */{days} * *", None
        return "0 0 1 * *", f"Interval {days}d exceeds standard cron day step; adjust manually."
    if seconds % 3600 == 0:
        hours = seconds // 3600
        if hours == 1:
            return "0 * * * *", None
        if hours < 24 and 24 % hours == 0:
            return f"0 */{hours} * * *", None
        if hours < 24:
            return (
                f"0 */{hours} * * *",
                f"Every {hours}h does not divide 24h evenly in cron; runs at multiples of {hours} from 00:00.",
            )
        rounded_days = max(1, round(hours / 24))
        return (
            f"0 0 */{rounded_days} * *",
            f"Cron approximates {hours}h as every {rounded_days}d; use systemd timers for exact multi-day intervals.",
        )
    minutes = max(5, round(seconds / 60))
    if minutes < 60 and 60 % minutes == 0:
        return f"*/{minutes} * * * *", None
    if minutes < 60:
        return (
            f"*/{minutes} * * * *",
            f"Every {minutes}m does not divide 60m evenly in cron; runs at multiples of {minutes} each hour.",
        )
    rounded_hours = max(1, round(minutes / 60))
    return (
        f"0 */{rounded_hours} * * *",
        f"Cron approximates {minutes}m as every {rounded_hours}h; use systemd timers for exact intervals.",
    )


class _UnsupportedScheduler:
    def __init__(self, platform_name):
        self.platform_name = platform_name
        self.backend_name = (
            "linux-systemd" if platform_name == "Linux" else "windows-task-scheduler"
        )

    def _hint(self, spec):
        if self.platform_name == "Linux":
            return _format_systemd_template(spec)["snippet"]
        cmd = " ".join(subprocess.list2cmdline([x]) for x in spec.command_argv())
        if spec.daily_time:
            hour, minute = spec.daily_time
            schedule = f"/SC DAILY /ST {hour:02d}:{minute:02d}"
        else:
            schedule = f"/SC MINUTE /MO {max(5, (spec.every_seconds or 21600) // 60)}"
        return f'schtasks /Create /F {schedule} /TN "{spec.job_id}" /TR "{cmd}"'

    def install(self, vault, spec, *, load=True, artifact_dir=None):
        raise WikiError(
            ErrorCode.ADAPTER_UNSUPPORTED,
            f"Scheduler backend {self.backend_name} is not implemented.",
            stage="feed_schedule",
            repair_hints={
                "manual_hint": self._hint(spec),
                "backend": self.backend_name,
            },
        )

    def status(self, vault, *, artifact_dir=None):
        return {
            "supported": False,
            "backend": self.backend_name,
            "platform": self.platform_name,
            "installed": False,
            "sync_status": read_sync_status(vault),
            "manual_hint": "Use feed sync directly until this scheduler adapter is implemented.",
        }

    def uninstall(self, vault, *, unload=True, artifact_dir=None):
        raise WikiError(
            ErrorCode.ADAPTER_UNSUPPORTED,
            f"Scheduler backend {self.backend_name} is not implemented.",
            stage="feed_schedule",
            repair_hints={
                "manual_hint": "No managed task was created by this adapter."
            },
        )


class LinuxSystemdScheduler(_UnsupportedScheduler):
    def __init__(self):
        super().__init__("Linux")


class WindowsTaskScheduler(_UnsupportedScheduler):
    def __init__(self):
        super().__init__("Windows")


def resolve_scheduler(system: str | None = None) -> FeedSchedulerAdapter:
    selected = system or platform.system()
    if selected == "Darwin":
        return MacOSLaunchdScheduler()
    if selected == "Linux":
        return LinuxSystemdScheduler()
    if selected == "Windows":
        return WindowsTaskScheduler()
    return _UnsupportedScheduler(selected)


def _spec(
    vault,
    *,
    every=None,
    at=None,
    max_items=3,
    max_asr_minutes=180,
    asr_name="auto",
    python_executable=None,
    src_dir=None,
    log_path=None,
    window=None,
    include_backfill=False,
    ac_only=False,
    prevent_sleep=False,
    with_digest=False,
    max_digests=None,
    digest_backend=None,
    build_briefing=False,
):
    if bool(every) == bool(at):
        raise WikiError(ErrorCode.INVALID_INPUT, "Specify exactly one of every or at")
    seconds = parse_every_interval(every) if every else None
    daily = parse_daily_time(at) if at else None
    if window is not None:
        parse_time_window(window)
    path = vault.root.resolve()
    vault_hash8 = hashlib.sha256(str(path).encode()).hexdigest()[:8]
    return ScheduleSpec(
        path,
        f"knowledge-wiki-feed-sync-{vault_hash8}",
        seconds,
        daily,
        max_items,
        max_asr_minutes,
        asr_name,
        python_executable or sys.executable,
        src_dir or str(Path(__file__).resolve().parents[1]),
        log_path or vault.root / ".knowledge-wiki" / "sync.log",
        window,
        include_backfill,
        ac_only,
        prevent_sleep,
        with_digest,
        max_digests,
        digest_backend,
        build_briefing,
    )


def install_feed_schedule(
    vault: Vault,
    *,
    every=None,
    at=None,
    max_items=3,
    max_asr_minutes=180,
    asr_name="auto",
    load=True,
    artifact_dir=None,
    window=None,
    include_backfill=False,
    ac_only=False,
    prevent_sleep=False,
    with_digest=False,
    max_digests=None,
    digest_backend=None,
    build_briefing=False,
):
    result = resolve_scheduler().install(
        vault,
        _spec(
            vault,
            every=every,
            at=at,
            max_items=max_items,
            max_asr_minutes=max_asr_minutes,
            asr_name=asr_name,
            window=window,
            include_backfill=include_backfill,
            ac_only=ac_only,
            prevent_sleep=prevent_sleep,
            with_digest=with_digest,
            max_digests=max_digests,
            digest_backend=digest_backend,
            build_briefing=build_briefing,
        ),
        load=load,
        artifact_dir=artifact_dir,
    )
    if build_briefing:
        result["omlx_autostart"] = _omlx_autostart()
    return result


def feed_schedule_status(vault: Vault, *, log_lines=10, artifact_dir=None):
    status = resolve_scheduler().status(vault, artifact_dir=artifact_dir)
    status["sync_status"] = read_sync_status(vault, log_lines=log_lines)
    return status


def render_feed_schedule_config(
    vault: Vault,
    *,
    target: str,
    every=None,
    at=None,
    max_items=3,
    max_asr_minutes=180,
    asr_name="auto",
    window=None,
    include_backfill=False,
    ac_only=False,
    prevent_sleep=False,
    with_digest=False,
    max_digests=None,
    digest_backend=None,
    build_briefing=False,
) -> dict[str, Any]:
    """Render a read-only systemd user unit or crontab schedule configuration without writing files."""
    if target not in {"systemd", "cron"}:
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            f"Unsupported schedule config target: {target}",
            repair_hints={"allowed_targets": ["systemd", "cron"]},
        )
    spec = _spec(
        vault,
        every=every,
        at=at,
        max_items=max_items,
        max_asr_minutes=max_asr_minutes,
        asr_name=asr_name,
        window=window,
        include_backfill=include_backfill,
        ac_only=ac_only,
        prevent_sleep=prevent_sleep,
        with_digest=with_digest,
        max_digests=max_digests,
        digest_backend=digest_backend,
        build_briefing=build_briefing,
    )
    if target == "systemd":
        tpl = _format_systemd_template(spec)
        return {
            "target": "systemd",
            "job_id": spec.job_id,
            "vault_path": str(spec.vault_path),
            "service_path": tpl["service_path"],
            "timer_path": tpl["timer_path"],
            "service_unit": tpl["service_unit"],
            "timer_unit": tpl["timer_unit"],
            "enable_command": tpl["enable_command"],
            "snippet": tpl["snippet"],
            "spec": _jsonable_spec(spec),
        }
    expr, note = _cron_schedule_expr(spec)
    env_prefix = f"PYTHONPATH={shlex.quote(spec.src_dir)} PYTHONUTF8=1"
    cmd_str = shlex.join(spec.command_argv())
    log_str = shlex.quote(str(spec.log_path))
    crontab_line = f"{expr} {env_prefix} {cmd_str} >> {log_str} 2>&1"
    snippet_lines = [f"# TransFolio feed sync ({spec.job_id}) for {spec.vault_path}"]
    if note:
        snippet_lines.append(f"# Note: {note}")
    snippet_lines.append(crontab_line)
    return {
        "target": "cron",
        "job_id": spec.job_id,
        "vault_path": str(spec.vault_path),
        "schedule_expression": expr,
        "crontab_line": crontab_line,
        "note": note,
        "snippet": "\n".join(snippet_lines),
        "spec": _jsonable_spec(spec),
    }


def uninstall_feed_schedule(vault: Vault, *, unload=True, artifact_dir=None):
    return resolve_scheduler().uninstall(
        vault, unload=unload, artifact_dir=artifact_dir
    )
