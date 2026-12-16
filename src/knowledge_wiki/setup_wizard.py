"""Zero-dependency interactive setup wizard with backtracking, TTY menus, and pre-apply review.

Inspired by Hermes Agent's step navigation and OpenClaw's replay-with-prefill and
workspace conflict guards, built strictly on the Python standard library so
TransFolio keeps zero UI package dependencies and degrades cleanly in non-TTY,
Windows, CI, and test environments.
"""

from __future__ import annotations

import os
import re
import select
import shutil
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

_BRACKETED_PASTE_RE = re.compile(r"\x1b\[\s*200~|\x1b\[\s*201~")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


class _WizardBack(BaseException):
    """Internal control flow raised when the user requests the previous step."""


class _WizardCancel(BaseException):
    """Internal control flow raised when the user cancels setup before apply."""


@dataclass
class SelectOption:
    """Single choice item for inline TTY / line-fallback selectors."""

    value: Any
    label: str
    hint: str = ""


@dataclass
class SetupPlan:
    """Validated user decisions collected before applying any filesystem mutations."""

    install_shim: bool
    selected_agent_indices: list[int]
    want_mcp: bool
    init_vault: bool
    vault_path: Path | None
    attachments_path: Path | None
    vault_already_initialized: bool
    git_author_name: str | None = None
    git_author_email: str | None = None


@dataclass
class _WizardDraft:
    """Mutable wizard state preserving previously entered choices across back-navigation."""

    install_shim: bool
    selected_agent_indices: list[int]
    want_mcp: bool
    init_vault: bool
    vault_path: Path
    attachments_path: Path | None = None
    attachments_customized: bool = False
    git_author_name: str = "Researcher"
    git_author_email: str = "researcher@local.invalid"
    visited: list[str] = field(default_factory=list)


def _use_color() -> bool:
    return sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _style(text: str, code: str) -> str:
    if not _use_color():
        return text
    return f"\033[{code}m{text}\033[0m"


def sanitize_pasted_input(value: str) -> str:
    """Strip terminal bracketed-paste markers from pasted text."""
    if not isinstance(value, str) or not value:
        return value
    return _BRACKETED_PASTE_RE.sub("", value)


def _char_display_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def visible_width(text: str) -> int:
    """Compute terminal column width ignoring ANSI SGR sequences."""
    plain = _ANSI_ESCAPE_RE.sub("", text)
    return sum(_char_display_width(ch) for ch in plain)


def clip_to_width(text: str, max_cols: int) -> str:
    """Clip a line (preserving ANSI SGR escapes) so it never wraps in a narrow terminal."""
    if max_cols <= 4 or visible_width(text) <= max_cols:
        return text
    budget = max_cols - 1
    out: list[str] = []
    used = 0
    idx = 0
    had_ansi = False
    while idx < len(text):
        match = _ANSI_ESCAPE_RE.match(text, idx)
        if match:
            out.append(match.group(0))
            had_ansi = True
            idx = match.end()
            continue
        ch = text[idx]
        w = _char_display_width(ch)
        if used + w > budget:
            break
        out.append(ch)
        used += w
        idx += 1
    out.append("…")
    if had_ansi:
        out.append("\033[0m")
    return "".join(out)


def _can_use_tty_menu(
    input_fn: Callable[[str], str],
    print_fn: Callable[[str], None],
    assume_yes: bool,
) -> bool:
    """Return True only when running directly in an interactive POSIX TTY."""
    if assume_yes or input_fn is not input or print_fn is not print:
        return False
    if os.environ.get("TRANSFOLIO_PLAIN_SETUP", "").strip().lower() in {"1", "true", "yes"}:
        return False
    if os.environ.get("TERM", "").strip().lower() in {"", "dumb"}:
        return False
    try:
        import termios  # noqa: F401
        import tty  # noqa: F401

        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except (ImportError, OSError, ValueError):
        return False


def decode_key_bytes(read_byte: Callable[[float | None], bytes]) -> str:
    """Decode a single keypress from raw terminal bytes.

    `read_byte(timeout)` blocks when timeout is None, or waits up to `timeout`
    seconds and returns b"" if no follow-up byte arrives (used to distinguish
    bare Escape from CSI arrow sequences like ESC [ A).
    """
    first = read_byte(None)
    if not first:
        return "EOF"
    if first == b"\x03":
        return "CTRL_C"
    if first == b"\x04":
        return "EOF"
    if first in (b"\r", b"\n"):
        return "ENTER"
    if first == b" ":
        return "SPACE"
    if first in (b"\x7f", b"\x08"):
        return "BACKSPACE"
    if first == b"\t":
        return "TAB"
    if first == b"\x1b":
        second = read_byte(0.05)
        if not second:
            return "ESC"
        if second in (b"[", b"O"):
            third = read_byte(0.05)
            if not third:
                return "ESC"
            mapping = {
                b"A": "UP",
                b"B": "DOWN",
                b"C": "RIGHT",
                b"D": "LEFT",
                b"Z": "SHIFT_TAB",
            }
            if third in mapping:
                return mapping[third]
            # Drain extended CSI sequence (e.g. Home/End/bracketed paste markers) cleanly.
            byte = third
            for _ in range(16):
                if 0x40 <= byte[0] <= 0x7E:
                    break
                nxt = read_byte(0.02)
                if not nxt:
                    break
                byte = nxt
            return "OTHER"
        return "ESC"
    try:
        ch = first.decode("utf-8", errors="ignore")
    except Exception:
        return "OTHER"
    return ch.lower() if ch else "OTHER"


def _read_tty_key(fd: int) -> str:
    def _read_byte(timeout: float | None) -> bytes:
        if timeout is not None:
            ready, _, _ = select.select([fd], [], [], timeout)
            if not ready:
                return b""
        try:
            return os.read(fd, 1)
        except OSError:
            return b""

    return decode_key_bytes(_read_byte)


def _tty_render_lines(lines: list[str], prev_count: int) -> int:
    cols = shutil.get_terminal_size((80, 24)).columns
    clipped = [clip_to_width(line, max(20, cols - 1)) for line in lines]
    buf: list[str] = []
    if prev_count > 0:
        buf.append(f"\033[{prev_count}A")
    for line in clipped:
        buf.append(f"\r\033[2K{line}\n")
    extra = prev_count - len(clipped)
    if extra > 0:
        for _ in range(extra):
            buf.append("\r\033[2K\n")
        buf.append(f"\033[{extra}A")
    sys.stdout.write("".join(buf))
    sys.stdout.flush()
    return len(clipped)


def _tty_clear_and_finish(prev_count: int, final_line: str) -> None:
    cols = shutil.get_terminal_size((80, 24)).columns
    clipped = clip_to_width(final_line, max(20, cols - 1))
    buf: list[str] = []
    if prev_count > 0:
        buf.append(f"\033[{prev_count}A")
        for _ in range(prev_count):
            buf.append("\r\033[2K\n")
        buf.append(f"\033[{prev_count}A")
    buf.append(f"\r\033[2K{clipped}\n")
    sys.stdout.write("".join(buf))
    sys.stdout.flush()


def _tty_select(
    title: str,
    options: list[SelectOption],
    *,
    default_index: int = 0,
    allow_back: bool = False,
    allow_yn_shortcuts: bool = False,
    subtitle: str | None = None,
) -> Any:
    import termios
    import tty

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    cursor = max(0, min(default_index, len(options) - 1))
    prev_lines = 0
    hint_parts = ["↑/↓ 选择", "Enter 确认"]
    if allow_back:
        hint_parts.append("←/b 返回")
    hint_parts.append("Esc 取消")
    footer = _style("  " + " · ".join(hint_parts), "90")

    def _build_lines() -> list[str]:
        rows = [_style(f"? {title}", "1")]
        if subtitle:
            rows.append(_style(f"  {subtitle}", "90"))
        for idx, opt in enumerate(options):
            active = idx == cursor
            pointer = _style("❯", "36") if active else " "
            bullet = _style("●", "32") if active else _style("○", "90")
            label = _style(opt.label, "1") if active else opt.label
            hint = f"  {_style(opt.hint, '90')}" if opt.hint else ""
            rows.append(f"  {pointer} {bullet} {label}{hint}")
        rows.append(footer)
        return rows

    try:
        sys.stdout.write("\033[?25l")
        sys.stdout.flush()
        tty.setcbreak(fd)
        prev_lines = _tty_render_lines(_build_lines(), 0)
        while True:
            key = _read_tty_key(fd)
            if key in ("UP", "k"):
                cursor = (cursor - 1) % len(options)
            elif key in ("DOWN", "j"):
                cursor = (cursor + 1) % len(options)
            elif key == "ENTER":
                chosen = options[cursor]
                _tty_clear_and_finish(prev_lines, f"  {_style('✓', '32')} {title}: {_style(chosen.label, '36')}")
                return chosen.value
            elif key in ("LEFT", "SHIFT_TAB", "b") and allow_back:
                _tty_clear_and_finish(prev_lines, f"  {_style('↩', '33')} 返回上一步")
                raise _WizardBack()
            elif key in ("ESC", "CTRL_C", "EOF", "q"):
                _tty_clear_and_finish(prev_lines, f"  {_style('✕', '33')} 已取消")
                raise _WizardCancel()
            elif allow_yn_shortcuts and key == "y" and len(options) == 2:
                chosen = options[0]
                _tty_clear_and_finish(prev_lines, f"  {_style('✓', '32')} {title}: {_style(chosen.label, '36')}")
                return chosen.value
            elif allow_yn_shortcuts and key == "n" and len(options) == 2:
                chosen = options[1]
                _tty_clear_and_finish(prev_lines, f"  {_style('✓', '32')} {title}: {_style(chosen.label, '36')}")
                return chosen.value
            elif key.isdigit() and 1 <= int(key) <= len(options):
                cursor = int(key) - 1
            prev_lines = _tty_render_lines(_build_lines(), prev_lines)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()


def _tty_multiselect(
    title: str,
    options: list[SelectOption],
    *,
    initial_indices: list[int],
    allow_back: bool = False,
) -> list[int]:
    import termios
    import tty

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    cursor = 0
    selected = {idx for idx in initial_indices if 0 <= idx < len(options)}
    prev_lines = 0
    hint_parts = ["↑/↓ 移动", "Space 勾选", "a 全选", "Enter 确认"]
    if allow_back:
        hint_parts.append("← 返回")
    hint_parts.append("Esc 取消")
    footer = _style("  " + " · ".join(hint_parts), "90")

    def _summary_text() -> str:
        ordered = sorted(selected)
        if not ordered:
            return "跳过（none）"
        if len(ordered) == len(options):
            return f"全部 {len(options)} 个（all）"
        return ", ".join(options[i].label.split(" (")[0] for i in ordered)

    def _build_lines() -> list[str]:
        rows = [_style(f"? {title}", "1")]
        for idx, opt in enumerate(options):
            active = idx == cursor
            checked = idx in selected
            pointer = _style("❯", "36") if active else " "
            box = _style("[✓]", "32") if checked else _style("[ ]", "90")
            label = _style(opt.label, "1") if active else opt.label
            hint = f"  {opt.hint}" if opt.hint else ""
            rows.append(f"  {pointer} {box} {idx + 1}. {label}{hint}")
        rows.append(footer)
        return rows

    try:
        sys.stdout.write("\033[?25l")
        sys.stdout.flush()
        tty.setcbreak(fd)
        prev_lines = _tty_render_lines(_build_lines(), 0)
        while True:
            key = _read_tty_key(fd)
            if key in ("UP", "k"):
                cursor = (cursor - 1) % len(options)
            elif key in ("DOWN", "j"):
                cursor = (cursor + 1) % len(options)
            elif key == "SPACE":
                if cursor in selected:
                    selected.remove(cursor)
                else:
                    selected.add(cursor)
            elif key == "a":
                if len(selected) == len(options):
                    selected.clear()
                else:
                    selected = set(range(len(options)))
            elif key == "n":
                selected.clear()
            elif key.isdigit() and 1 <= int(key) <= len(options):
                idx = int(key) - 1
                if idx in selected:
                    selected.remove(idx)
                else:
                    selected.add(idx)
                cursor = idx
            elif key == "ENTER":
                result = sorted(selected)
                _tty_clear_and_finish(prev_lines, f"  {_style('✓', '32')} {title}: {_style(_summary_text(), '36')}")
                return result
            elif key in ("LEFT", "SHIFT_TAB", "b") and allow_back:
                _tty_clear_and_finish(prev_lines, f"  {_style('↩', '33')} 返回上一步")
                raise _WizardBack()
            elif key in ("ESC", "CTRL_C", "EOF", "q"):
                _tty_clear_and_finish(prev_lines, f"  {_style('✕', '33')} 已取消")
                raise _WizardCancel()
            prev_lines = _tty_render_lines(_build_lines(), prev_lines)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()


def _line_text(
    message: str,
    *,
    default: str | None = None,
    allow_back: bool = False,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], None] = print,
) -> str:
    suffix = f" [{default}]" if default is not None else ""
    while True:
        try:
            raw = sanitize_pasted_input(input_fn(f"{message}{suffix}: ")).strip()
        except EOFError:
            return default or ""
        except KeyboardInterrupt:
            raise _WizardCancel() from None
        lowered = raw.lower()
        if lowered in ("q", "quit"):
            raise _WizardCancel()
        if lowered in ("b", "back"):
            if allow_back:
                raise _WizardBack()
            print_fn(_style("  已经是第一步了；如需退出请输入 q 或按 Ctrl+C。", "90"))
            continue
        return raw if raw else (default or "")


def _line_confirm(
    message: str,
    *,
    default: bool = True,
    allow_back: bool = False,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[[str], None] = print,
) -> bool:
    hint = "Y/n" if default else "y/N"
    nav = "/b" if allow_back else ""
    while True:
        try:
            raw = sanitize_pasted_input(input_fn(f"{message} [{hint}{nav}]: ")).strip().lower()
        except EOFError:
            return default
        except KeyboardInterrupt:
            raise _WizardCancel() from None
        if not raw:
            return default
        if raw in ("q", "quit"):
            raise _WizardCancel()
        if raw in ("b", "back"):
            if allow_back:
                raise _WizardBack()
            print_fn(_style("  已经是第一步了；如需退出请输入 q 或按 Ctrl+C。", "90"))
            continue
        if raw in ("y", "yes", "1", "true"):
            return True
        if raw in ("n", "no", "0", "false"):
            return False
        print_fn(_style("  请输入 y / n（或输入 b 返回上一步、q 取消）。", "33"))


def parse_agent_selection(raw: str, count: int) -> list[int]:
    """Parse user agent-index input such as 'all', 'none', or '1,2,3' into 0-based indices."""
    cleaned = raw.strip().lower()
    if cleaned in ("none", "skip", "0", "-"):
        return []
    if cleaned in ("all", "*"):
        return list(range(count))
    chosen: list[int] = []
    for part in cleaned.replace(" ", ",").split(","):
        if not part:
            continue
        if part.isdigit():
            idx = int(part) - 1
            if 0 <= idx < count and idx not in chosen:
                chosen.append(idx)
    return chosen


def format_agent_selection_default(indices: list[int], total: int) -> str:
    """Format 0-based selected indices as 'all', 'none', or '1,2'."""
    valid = sorted({i for i in indices if 0 <= i < total})
    if total > 0 and len(valid) == total:
        return "all"
    if valid:
        return ",".join(str(i + 1) for i in valid)
    return "none"


def _is_non_empty_non_vault_dir(path: Path) -> bool:
    """Return True if path exists as a non-empty directory that is NOT already a TransFolio Vault."""
    if not path.is_dir():
        return False
    if (path / ".knowledge-wiki" / "config.json").is_file():
        return False
    try:
        next(path.iterdir())
        return True
    except StopIteration:
        return False
    except OSError:
        return False


def _read_existing_vault_attachments(vault_path: Path) -> Path | None:
    """Read attachments_dir from an existing initialized Vault config when available."""
    cfg_path = vault_path / ".knowledge-wiki" / "config.json"
    if not cfg_path.is_file():
        return None
    try:
        import json

        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        raw = data.get("attachments_dir")
        if isinstance(raw, str) and raw.strip():
            return Path(raw).expanduser().resolve()
    except (OSError, ValueError):
        return None
    return None


def _extract_vault_from_mcp_args(entry: dict[str, Any] | None) -> Path | None:
    if not isinstance(entry, dict):
        return None
    args = entry.get("args")
    if not isinstance(args, list):
        return None
    for idx, item in enumerate(args):
        if item == "--vault" and idx + 1 < len(args):
            candidate = Path(str(args[idx + 1])).expanduser().resolve()
            if (candidate / ".knowledge-wiki" / "config.json").is_file():
                return candidate
        elif isinstance(item, str) and item.startswith("--vault="):
            candidate = Path(item.split("=", 1)[1]).expanduser().resolve()
            if (candidate / ".knowledge-wiki" / "config.json").is_file():
                return candidate
    return None


def detect_existing_vault(
    *,
    home_dir: Path,
    work_dir: Path,
    mcp_entries: list[dict[str, Any] | None],
) -> tuple[Path | None, str | None]:
    """Detect an already-initialized TransFolio Vault and its discovery source."""
    for env_name in ("TRANSFOLIO_VAULT", "KW_VAULT"):
        raw = os.environ.get(env_name, "").strip()
        if raw:
            candidate = Path(raw).expanduser().resolve()
            if (candidate / ".knowledge-wiki" / "config.json").is_file():
                return candidate, f"环境变量 {env_name}"

    for entry in mcp_entries:
        candidate = _extract_vault_from_mcp_args(entry)
        if candidate is not None:
            return candidate, "已注册的本地 MCP 配置"

    cwd_vault = (work_dir / "vault").expanduser().resolve()
    if (cwd_vault / ".knowledge-wiki" / "config.json").is_file():
        return cwd_vault, "当前目录"

    home_vault = (home_dir / ".transfolio" / "vault").expanduser().resolve()
    if (home_vault / ".knowledge-wiki" / "config.json").is_file():
        return home_vault, "~/.transfolio/vault"

    return None, None


def _summarize_agents(agent_dirs: list[dict[str, Any]], selected_indices: list[int]) -> str:
    if not selected_indices:
        return "跳过（不创建 Skill 软链）"
    if len(selected_indices) == len(agent_dirs):
        names = " / ".join(item["label"].split(" (")[0] for item in agent_dirs)
        return f"全部 {len(agent_dirs)} 个（{names}）"
    names = " / ".join(agent_dirs[i]["label"].split(" (")[0] for i in selected_indices)
    return f"{len(selected_indices)} 个（{names}）"


def collect_setup_plan(
    *,
    doctor: dict[str, Any],
    work_dir: Path,
    target_bin: Path,
    console_launcher: Path | None,
    available_mcp: list[dict[str, Any]],
    default_vault: Path,
    detected_vault_source: str | None,
    explicit_vault_path: Path | None,
    explicit_attachments_dir: Path | None,
    default_attachments_fn: Callable[[Path], Path],
    configure_mcp: bool | None,
    assume_yes: bool,
    input_fn: Callable[[str], str],
    print_fn: Callable[[str], None],
) -> SetupPlan | None:
    """Collect and confirm all setup decisions before executing any mutations.

    Returns a `SetupPlan` when confirmed (or when `assume_yes=True`), or `None`
    when the user cancels before apply (guaranteeing zero side effects).
    """
    agent_dirs: list[dict[str, Any]] = doctor["agent_skill_dirs"]
    default_agent_indices = [
        i
        for i, item in enumerate(agent_dirs)
        if item["exists"] or item.get("auto_create")
    ]

    initial_vault = (explicit_vault_path or default_vault).expanduser().resolve()
    draft = _WizardDraft(
        install_shim=True,
        selected_agent_indices=list(default_agent_indices),
        want_mcp=configure_mcp if configure_mcp is not None else bool(available_mcp),
        init_vault=True,
        vault_path=initial_vault,
        attachments_path=(
            explicit_attachments_dir.expanduser().resolve()
            if explicit_attachments_dir is not None
            else None
        ),
        attachments_customized=explicit_attachments_dir is not None,
    )

    if assume_yes:
        already_init = (draft.vault_path / ".knowledge-wiki" / "config.json").is_file()
        resolved_attach = (
            draft.attachments_path
            or _read_existing_vault_attachments(draft.vault_path)
            or default_attachments_fn(draft.vault_path)
        )
        return SetupPlan(
            install_shim=True if console_launcher is None else False,
            selected_agent_indices=draft.selected_agent_indices,
            want_mcp=draft.want_mcp,
            init_vault=True,
            vault_path=draft.vault_path,
            attachments_path=resolved_attach,
            vault_already_initialized=already_init,
            git_author_name=draft.git_author_name if not doctor["git_author_configured"] else None,
            git_author_email=draft.git_author_email if not doctor["git_author_configured"] else None,
        )

    use_tty = _can_use_tty_menu(input_fn, print_fn, assume_yes)
    mcp_names = ", ".join(c["label"] for c in available_mcp)
    needs_shim_step = console_launcher is None
    needs_mcp_step = bool(available_mcp) and configure_mcp is None
    needs_vault_confirm = explicit_vault_path is None

    def _next_step_after(step: str) -> str:
        if step == "shim":
            return "skills"
        if step == "skills":
            if needs_mcp_step:
                return "mcp"
            return "vault_confirm" if needs_vault_confirm else "vault_path"
        if step == "mcp":
            return "vault_confirm" if needs_vault_confirm else "vault_path"
        if step == "vault_confirm":
            return "vault_path" if draft.init_vault else "review"
        if step == "vault_path":
            if (draft.vault_path / ".knowledge-wiki" / "config.json").is_file():
                return "review"
            return "attachments"
        if step == "attachments":
            if not doctor["git_author_configured"]:
                return "git_author"
            return "review"
        if step == "git_author":
            return "review"
        return "done"

    first_step = "shim" if needs_shim_step else "skills"
    if not needs_shim_step:
        print_fn(_style("\n[2/4] 全局 `folio` 命令", "1;33"))
        print_fn(f"  {_style('✓', '32')} 已检测到安装包命令: {console_launcher}")

    current = first_step
    single_edit_return = False

    def _go_back() -> str:
        nonlocal single_edit_return
        if single_edit_return:
            single_edit_return = False
            return "review"
        if draft.visited:
            return draft.visited.pop()
        return first_step

    def _record_and_advance(step: str) -> str:
        nonlocal single_edit_return
        if single_edit_return and step in ("shim", "skills", "mcp"):
            single_edit_return = False
            return "review"
        if not draft.visited or draft.visited[-1] != step:
            draft.visited.append(step)
        return _next_step_after(step)

    try:
        while current != "done":
            allow_back = bool(draft.visited) or single_edit_return

            if current == "shim":
                print_fn(_style("\n[2/4] 安装全局 `folio` 命令", "1;33"))
                try:
                    if use_tty:
                        draft.install_shim = bool(
                            _tty_select(
                                f"将 `folio` 命令安装到 {target_bin}？",
                                [
                                    SelectOption(True, "是，安装全局 `folio` 启动器", "推荐 · 零依赖可编辑启动器"),
                                    SelectOption(False, "否，跳过（仅保留源码方式运行）"),
                                ],
                                default_index=0 if draft.install_shim else 1,
                                allow_back=allow_back,
                                allow_yn_shortcuts=True,
                            )
                        )
                    else:
                        draft.install_shim = _line_confirm(
                            f"是否将 `folio` 命令安装到 {target_bin}？（零依赖可编辑启动器）",
                            default=draft.install_shim,
                            allow_back=allow_back,
                            input_fn=input_fn,
                            print_fn=print_fn,
                        )
                except _WizardBack:
                    current = _go_back()
                    continue
                current = _record_and_advance("shim")
                continue

            if current == "skills":
                print_fn(_style("\n[3/4] 接入 Coding Agent（Skills + 本地 MCP 采集服务）", "1;33"))
                try:
                    if use_tty:
                        opts: list[SelectOption] = []
                        for item in agent_dirs:
                            linked_n = len(item.get("installed_skills") or [])
                            if item["exists"] and linked_n:
                                badge = _style(f"[已存在 · {linked_n} 个已软链]", "32")
                            elif item["exists"]:
                                badge = _style("[已存在]", "32")
                            elif item.get("auto_create"):
                                badge = _style("[检测到 Agent，将自动创建目录]", "36")
                            else:
                                badge = _style("[不存在]", "90")
                            opts.append(SelectOption(item["path"], item["label"], badge))
                        draft.selected_agent_indices = _tty_multiselect(
                            "选择要接入的 Coding Agent（默认已勾选检测到项，直接回车确认）",
                            opts,
                            initial_indices=draft.selected_agent_indices,
                            allow_back=allow_back,
                        )
                    else:
                        for i, item in enumerate(agent_dirs, start=1):
                            if item["exists"]:
                                status = _style("已存在", "32")
                            elif item.get("auto_create"):
                                status = _style("检测到 Agent，将自动创建目录", "36")
                            else:
                                status = _style("不存在", "90")
                            print_fn(f"  {i}. {item['label']}  [{status}]")
                        default_sel = format_agent_selection_default(
                            draft.selected_agent_indices, len(agent_dirs)
                        )
                        raw_sel = _line_text(
                            "选择要接入的 Agent 编号（逗号分隔 / all / none，回车默认）",
                            default=default_sel,
                            allow_back=allow_back,
                            input_fn=input_fn,
                            print_fn=print_fn,
                        )
                        draft.selected_agent_indices = parse_agent_selection(raw_sel, len(agent_dirs))
                except _WizardBack:
                    current = _go_back()
                    continue
                current = _record_and_advance("skills")
                continue

            if current == "mcp":
                try:
                    if use_tty:
                        draft.want_mcp = bool(
                            _tty_select(
                                f"为 {mcp_names} 注册本地 MCP 服务 `knowledge-wiki`？",
                                [
                                    SelectOption(True, "是，自动注册本地 MCP", "推荐 · 让 Agent 沙盒内直接联网采集论文/播客"),
                                    SelectOption(False, "否，稍后自行配置"),
                                ],
                                default_index=0 if draft.want_mcp else 1,
                                allow_back=allow_back,
                                allow_yn_shortcuts=True,
                            )
                        )
                    else:
                        draft.want_mcp = _line_confirm(
                            f"是否为 {mcp_names} 注册本地 MCP 服务 `knowledge-wiki`？（推荐：让 Agent 在默认沙盒内也能直接联网采集论文/播客）",
                            default=draft.want_mcp,
                            allow_back=allow_back,
                            input_fn=input_fn,
                            print_fn=print_fn,
                        )
                except _WizardBack:
                    current = _go_back()
                    continue
                current = _record_and_advance("mcp")
                continue

            if current == "vault_confirm":
                print_fn(_style("\n[4/4] 初始化个人研究 Vault", "1;33"))
                if detected_vault_source is not None:
                    print_fn(
                        f"  {_style('i', '36')} 检测到已有 TransFolio Vault（来自{detected_vault_source}）: {default_vault}"
                    )
                try:
                    if use_tty:
                        draft.init_vault = bool(
                            _tty_select(
                                "是否现在初始化（或复用）一个专用 TransFolio Vault？",
                                [
                                    SelectOption(True, "是，配置 Vault 目录", f"默认：{draft.vault_path}"),
                                    SelectOption(False, "否，暂不初始化 Vault"),
                                ],
                                default_index=0 if draft.init_vault else 1,
                                allow_back=allow_back,
                                allow_yn_shortcuts=True,
                            )
                        )
                    else:
                        draft.init_vault = _line_confirm(
                            "是否现在初始化（或检查）一个专用 TransFolio Vault？",
                            default=draft.init_vault,
                            allow_back=allow_back,
                            input_fn=input_fn,
                            print_fn=print_fn,
                        )
                except _WizardBack:
                    current = _go_back()
                    continue
                current = _record_and_advance("vault_confirm")
                continue

            if current == "vault_path":
                if not needs_vault_confirm:
                    print_fn(_style("\n[4/4] 初始化个人研究 Vault", "1;33"))
                try:
                    chosen_str = _line_text(
                        "Vault 目录路径（不存在时自动新建；输入 b 返回上一步）",
                        default=str(draft.vault_path),
                        allow_back=allow_back,
                        input_fn=input_fn,
                        print_fn=print_fn,
                    )
                    candidate = Path(chosen_str).expanduser().resolve()
                    if candidate.is_file():
                        print_fn(
                            f"  {_style('!', '31')} 路径是普通文件而非目录：{candidate}，请重新输入目录路径。"
                        )
                        continue
                    if _is_non_empty_non_vault_dir(candidate):
                        print_fn(
                            f"  {_style('!', '33')} 警告：目录 {candidate} 已存在且非空，但不是 TransFolio Vault。"
                        )
                        print_fn(
                            "    在此初始化会在该目录下写入 `.knowledge-wiki/` 与 `wiki/` 文件。"
                        )
                        if use_tty:
                            proceed_non_empty = bool(
                                _tty_select(
                                    "确认在这个非空目录中初始化 TransFolio Vault 吗？",
                                    [
                                        SelectOption(False, "否，重新输入一个干净的 Vault 路径", "推荐"),
                                        SelectOption(True, "是，仍在此目录初始化"),
                                    ],
                                    default_index=0,
                                    allow_back=True,
                                    allow_yn_shortcuts=False,
                                )
                            )
                        else:
                            proceed_non_empty = _line_confirm(
                                "确认在这个非空目录中初始化 TransFolio Vault 吗？",
                                default=False,
                                allow_back=True,
                                input_fn=input_fn,
                                print_fn=print_fn,
                            )
                        if not proceed_non_empty:
                            continue
                except _WizardBack:
                    current = _go_back()
                    continue

                if candidate != draft.vault_path and not draft.attachments_customized:
                    draft.attachments_path = None
                draft.vault_path = candidate
                if (candidate / ".knowledge-wiki" / "config.json").is_file():
                    existing_attach = _read_existing_vault_attachments(candidate)
                    if existing_attach is not None:
                        draft.attachments_path = existing_attach
                    print_fn(f"  {_style('✓', '32')} 检测到已有 TransFolio Vault，将直接复用不覆盖: {candidate}")
                current = _record_and_advance("vault_path")
                continue

            if current == "attachments":
                default_attach = draft.attachments_path or default_attachments_fn(draft.vault_path)
                try:
                    chosen_attach_str = _line_text(
                        "外置附件目录（存放原始 PDF/音频；输入 b 返回上一步）",
                        default=str(default_attach),
                        allow_back=allow_back,
                        input_fn=input_fn,
                        print_fn=print_fn,
                    )
                    candidate_attach = Path(chosen_attach_str).expanduser().resolve()
                    if candidate_attach.is_file():
                        print_fn(
                            f"  {_style('!', '31')} 路径是普通文件而非目录：{candidate_attach}，请重新输入。"
                        )
                        continue
                except _WizardBack:
                    current = _go_back()
                    continue
                draft.attachments_path = candidate_attach
                draft.attachments_customized = True
                current = _record_and_advance("attachments")
                continue

            if current == "git_author":
                print_fn("  未检测到全局 Git 作者信息，请为本 Vault 设置提交作者（输入 b 返回上一步）：")
                sub = 0
                go_prev_step = False
                while sub < 2:
                    try:
                        if sub == 0:
                            draft.git_author_name = _line_text(
                                "Git 用户名",
                                default=draft.git_author_name,
                                allow_back=allow_back,
                                input_fn=input_fn,
                                print_fn=print_fn,
                            )
                            sub = 1
                        else:
                            draft.git_author_email = _line_text(
                                "Git 邮箱",
                                default=draft.git_author_email,
                                allow_back=True,
                                input_fn=input_fn,
                                print_fn=print_fn,
                            )
                            sub = 2
                    except _WizardBack:
                        if sub == 1:
                            sub = 0
                        else:
                            go_prev_step = True
                            break
                if go_prev_step:
                    current = _go_back()
                    continue
                current = _record_and_advance("git_author")
                continue

            if current == "review":
                already_init = draft.init_vault and (draft.vault_path / ".knowledge-wiki" / "config.json").is_file()
                resolved_attach = (
                    draft.attachments_path
                    or _read_existing_vault_attachments(draft.vault_path)
                    or default_attachments_fn(draft.vault_path)
                )
                if console_launcher is not None:
                    cmd_summary = f"{console_launcher}（复用已安装包命令）"
                elif draft.install_shim:
                    cmd_summary = f"安装到 {target_bin / 'folio'}"
                else:
                    cmd_summary = "跳过（保留源码启动方式）"

                skills_summary = _summarize_agents(agent_dirs, draft.selected_agent_indices)
                if not available_mcp:
                    mcp_summary = "未检测到 Codex / Claude Code CLI（跳过）"
                elif draft.want_mcp:
                    mcp_summary = f"注册 `knowledge-wiki` 到 {mcp_names}"
                else:
                    mcp_summary = "跳过"

                if not draft.init_vault:
                    vault_summary = "跳过（暂不初始化 Vault）"
                elif already_init:
                    vault_summary = f"{draft.vault_path}（复用已有 Vault，不覆盖）"
                else:
                    vault_summary = f"{draft.vault_path}（新建 Vault）"

                print_fn(_style("\n╭─ 确认安装配置（确认前不会修改任何文件）─────────────", "1;36"))
                print_fn(f"│  [1] 全局命令：   {cmd_summary}")
                print_fn(f"│  [2] Agent Skills：{skills_summary}")
                print_fn(f"│  [3] 本地 MCP：   {mcp_summary}")
                print_fn(f"│  [4] 研究 Vault： {vault_summary}")
                if draft.init_vault:
                    print_fn(f"│      附件目录：   {resolved_attach}")
                print_fn(_style("╰──────────────────────────────────────────────────────", "1;36"))

                try:
                    if use_tty:
                        review_opts: list[SelectOption] = [
                            SelectOption("apply", "确认并开始安装", "Enter 立即执行"),
                        ]
                        if needs_shim_step:
                            review_opts.append(SelectOption("edit:shim", "修改 [1] 全局命令"))
                        review_opts.append(SelectOption("edit:skills", "修改 [2] Agent Skills"))
                        if needs_mcp_step:
                            review_opts.append(SelectOption("edit:mcp", "修改 [3] 本地 MCP"))
                        review_opts.append(SelectOption("edit:vault", "修改 [4] 研究 Vault"))
                        review_opts.append(SelectOption("cancel", "取消安装（不做任何修改）"))
                        choice = _tty_select(
                            "下一步操作",
                            review_opts,
                            default_index=0,
                            allow_back=allow_back,
                        )
                    else:
                        raw_review = _line_text(
                            "确认按以上配置执行？（Y 执行 / 1-4 修改对应项 / b 返回上一步 / q 取消）",
                            default="Y",
                            allow_back=allow_back,
                            input_fn=input_fn,
                            print_fn=print_fn,
                        ).strip().lower()
                        if raw_review in ("", "y", "yes"):
                            choice = "apply"
                        elif raw_review in ("n", "no", "q", "quit"):
                            choice = "cancel"
                        elif raw_review == "1" and needs_shim_step:
                            choice = "edit:shim"
                        elif raw_review == "2":
                            choice = "edit:skills"
                        elif raw_review == "3" and needs_mcp_step:
                            choice = "edit:mcp"
                        elif raw_review == "4":
                            choice = "edit:vault"
                        else:
                            print_fn(_style("  未识别选项：请输入 Y 确认、1-4 修改对应项、b 返回或 q 取消。", "33"))
                            continue
                except _WizardBack:
                    current = _go_back()
                    continue

                if choice == "apply":
                    return SetupPlan(
                        install_shim=draft.install_shim if needs_shim_step else False,
                        selected_agent_indices=list(draft.selected_agent_indices),
                        want_mcp=draft.want_mcp,
                        init_vault=draft.init_vault,
                        vault_path=draft.vault_path if draft.init_vault else None,
                        attachments_path=resolved_attach if draft.init_vault else None,
                        vault_already_initialized=already_init,
                        git_author_name=(
                            draft.git_author_name
                            if (draft.init_vault and not already_init and not doctor["git_author_configured"])
                            else None
                        ),
                        git_author_email=(
                            draft.git_author_email
                            if (draft.init_vault and not already_init and not doctor["git_author_configured"])
                            else None
                        ),
                    )
                if choice == "cancel":
                    raise _WizardCancel()
                if choice == "edit:shim":
                    single_edit_return = True
                    current = "shim"
                    continue
                if choice == "edit:skills":
                    single_edit_return = True
                    current = "skills"
                    continue
                if choice == "edit:mcp":
                    single_edit_return = True
                    current = "mcp"
                    continue
                if choice == "edit:vault":
                    single_edit_return = False
                    draft.visited = ["review"]
                    current = "vault_confirm" if needs_vault_confirm else "vault_path"
                    continue
    except _WizardCancel:
        print_fn(_style("\n已取消安装，未修改任何文件。", "33"))
        return None

    return None
