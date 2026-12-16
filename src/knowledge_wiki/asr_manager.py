"""Managed local ASR runtime (.venv-asr/), preset setup, Vault config, and daemon lifecycle."""

from __future__ import annotations

import fcntl
import json
import os
import platform
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable
from urllib.error import URLError
from urllib.parse import urlparse

from .adapters.base import build_safe_http_opener
from .asr import (
    DEFAULT_ASR_ENDPOINT,
    DEFAULT_QWEN_ASR_MODEL,
    DEFAULT_WHISPER_ASR_MODEL,
    read_vault_asr_config,
    write_vault_asr_config,
)
from .errors import ErrorCode, WikiError
from .installer import package_root
from .vault import Vault, atomic_write_json, utc_now_iso

DEFAULT_ASR_IDLE_TIMEOUT = 900
MAX_ASR_LOG_BYTES = 5 * 1024 * 1024


def is_apple_silicon() -> bool:
    return platform.system() == "Darwin" and platform.machine().lower() in ("arm64", "aarch64")


def _default_asr_base_dir() -> Path:
    root = package_root()
    if (root / "pyproject.toml").is_file() and (root / "src" / "knowledge_wiki").is_dir():
        return root
    return Path.home() / ".local" / "share" / "transfolio"


def asr_venv_dir(*, pkg_root: Path | None = None) -> Path:
    return (pkg_root or _default_asr_base_dir()) / ".venv-asr"


def asr_venv_python(*, pkg_root: Path | None = None) -> Path:
    return asr_venv_dir(pkg_root=pkg_root) / "bin" / "python"


def asr_runtime_dir(*, pkg_root: Path | None = None) -> Path:
    return (pkg_root or _default_asr_base_dir()) / ".asr-runtime"


def asr_state_file(*, pkg_root: Path | None = None) -> Path:
    return asr_runtime_dir(pkg_root=pkg_root) / "server.json"


def asr_lock_file(*, pkg_root: Path | None = None) -> Path:
    return asr_runtime_dir(pkg_root=pkg_root) / "server.lock"


def asr_log_file(*, pkg_root: Path | None = None) -> Path:
    return asr_runtime_dir(pkg_root=pkg_root) / "server.log"


def asr_status_file(*, pkg_root: Path | None = None) -> Path:
    return asr_runtime_dir(pkg_root=pkg_root) / "status.json"


def read_asr_log_tail(log_path: Path, *, lines: int = 8) -> list[str]:
    if lines <= 0:
        return []
    try:
        with log_path.open("rb") as log_file:
            log_file.seek(max(0, log_path.stat().st_size - 65536))
            content = log_file.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    cleaned = []
    for line in content.split("\n"):
        if "\r" in line:
            line = next((part for part in reversed(line.split("\r")) if part.strip()), "")
        if line.strip():
            cleaned.append(line.rstrip())
    return cleaned[-lines:]


def rotate_asr_log_if_needed(log_path: Path, *, max_bytes: int = MAX_ASR_LOG_BYTES) -> bool:
    if not log_path.is_file() or log_path.stat().st_size <= max_bytes:
        return False
    rotated = log_path.with_suffix(log_path.suffix + ".1")
    os.replace(log_path, rotated)
    return True


def preset_spec(engine: str) -> dict[str, Any]:
    """Return platform-appropriate packages and default model for an ASR preset."""
    apple_arm = is_apple_silicon()
    if engine == "qwen3-asr":
        if apple_arm:
            return {
                "engine": "qwen3-asr",
                "packages": ["mlx-audio", "soundfile", "av"],
                "import_check": "mlx_audio",
                "default_model": DEFAULT_QWEN_ASR_MODEL,
                "estimated_download_size": "~2.0 GB",
                "platform_note": "Apple Silicon MLX (mlx-audio + Qwen3-ASR)",
            }
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            "The managed `qwen3-asr` MLX preset requires Apple Silicon macOS. "
            "On Linux/Intel, use `folio asr setup --engine whisper` or configure an external vLLM/Qwen3-ASR endpoint via `folio asr configure`.",
            stage="asr_setup",
            repair_hints={
                "alternatives": [
                    "folio asr setup --engine whisper",
                    'folio asr configure --endpoint "http://127.0.0.1:8000/v1/audio/transcriptions" --model "Qwen3-ASR-1.7B"',
                ]
            },
        )
    if engine == "whisper":
        if apple_arm:
            return {
                "engine": "whisper",
                "packages": ["mlx-whisper"],
                "import_check": "mlx_whisper",
                "default_model": DEFAULT_WHISPER_ASR_MODEL,
                "estimated_download_size": "~1.6 GB",
                "platform_note": "Apple Silicon MLX (mlx-whisper + whisper-large-v3-turbo)",
            }
        return {
            "engine": "whisper",
            "packages": ["faster-whisper"],
            "import_check": "faster_whisper",
            "default_model": "large-v3-turbo",
            "estimated_download_size": "~1.6 GB",
            "platform_note": "Cross-platform CTranslate2 (faster-whisper + large-v3-turbo)",
        }
    raise WikiError(
        ErrorCode.INVALID_INPUT,
        f"Unsupported local ASR engine preset: {engine}",
        stage="asr_setup",
        repair_hints={"supported_engines": ["qwen3-asr", "whisper"]},
    )


def asr_model_download_hints(
    engine: str,
    model: str,
    *,
    estimated_size: str | None = None,
) -> dict[str, Any]:
    """Return estimated first-run model download size, HuggingFace cache dir, and mirror hint."""
    size = estimated_size
    if not size:
        try:
            size = str(preset_spec(engine).get("estimated_download_size") or "")
        except WikiError:
            size = ""
    if not size:
        size = "~1.5-2.0 GB"
    cache_dir = (
        os.environ.get("HF_HUB_CACHE")
        or os.environ.get("HUGGINGFACE_HUB_CACHE")
        or str((Path.home() / ".cache" / "huggingface" / "hub").expanduser())
    )
    hf_endpoint = os.environ.get("HF_ENDPOINT", "").strip() or "https://huggingface.co"
    return {
        "engine": engine,
        "model": model,
        "estimated_download_size": size,
        "cache_dir": cache_dir,
        "hf_endpoint": hf_endpoint,
        "mirror_hint": 'If HuggingFace downloads are slow or blocked, set HF_ENDPOINT="https://hf-mirror.com" before running `folio asr start` or `folio capture`.',
    }


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _is_managed_asr_process(pid: int, endpoint: str | None = None) -> bool:
    if not _pid_alive(pid):
        return False
    if endpoint:
        health = _probe_health(endpoint)
        if health and health.get("pid") == pid:
            return True
    try:
        proc = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True, check=False, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0 and "knowledge_wiki.asr_server" in proc.stdout


def _probe_health(endpoint: str, *, timeout: float = 1.5) -> dict[str, Any] | None:
    try:
        parsed = urlparse(endpoint)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return None
    except ValueError:
        return None
    health_url = f"{parsed.scheme}://{parsed.netloc}/health"
    try:
        with build_safe_http_opener(
            allow_private=True,
            bypass_proxy=parsed.hostname in {"127.0.0.1", "localhost", "::1"},
        ).open(health_url, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                return data if isinstance(data, dict) else {"ok": True}
    except (URLError, TimeoutError, OSError, ValueError):
        return None
    return None


def _installed_asr_engines(*, pkg_root: Path | None = None) -> list[str]:
    vpy = asr_venv_python(pkg_root=pkg_root)
    if not vpy.is_file():
        return []
    found: list[str] = []
    checks = (("qwen3-asr", "mlx_audio"), ("whisper", "mlx_whisper"), ("whisper", "faster_whisper"))
    for label, mod in checks:
        if label in found:
            continue
        proc = subprocess.run(
            [str(vpy), "-c", f"import {mod}"],
            capture_output=True,
            check=False,
            timeout=10,
        )
        if proc.returncode == 0:
            found.append(label)
    return found


def setup_local_asr(
    vault: Vault | None,
    *,
    engine: str = "qwen3-asr",
    model: str | None = None,
    port: int = 8000,
    auto_start: bool = True,
    idle_timeout: int = DEFAULT_ASR_IDLE_TIMEOUT,
    pkg_root: Path | None = None,
    install_deps: bool = True,
    progress_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Create isolated `.venv-asr/`, install chosen preset engine, and persist Vault ASR config."""
    spec = preset_spec(engine)
    chosen_model = (model or spec["default_model"]).strip()
    endpoint = f"http://127.0.0.1:{port}/v1/audio/transcriptions"
    vdir = asr_venv_dir(pkg_root=pkg_root)
    vpy = asr_venv_python(pkg_root=pkg_root)

    if install_deps:
        if not vpy.is_file():
            if progress_fn is not None:
                progress_fn(f"[transfolio] [1/3] Creating isolated ASR virtualenv at {vdir}...")
            subprocess.run([sys.executable, "-m", "venv", str(vdir)], check=True, timeout=120)
        check_proc = subprocess.run(
            [str(vpy), "-c", f"import {spec['import_check']}"],
            capture_output=True,
            check=False,
            timeout=10,
        )
        if check_proc.returncode != 0:
            if progress_fn is not None:
                progress_fn(
                    f"[transfolio] [2/3] Installing {', '.join(spec['packages'])} into .venv-asr (this may take 1-5 minutes)..."
                )
            import shutil

            uv_bin = shutil.which("uv")
            if uv_bin:
                install_cmd = [uv_bin, "pip", "install", "--python", str(vpy), *spec["packages"]]
            else:
                # Upgrade bundled pip/packaging first so older CPython ensurepip (e.g. pip 24.3)
                # does not fail parsing modern PEP 508 markers in mlx-audio dependencies.
                subprocess.run(
                    [str(vpy), "-m", "pip", "install", "--disable-pip-version-check", "--upgrade", "pip", "packaging"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=120,
                )
                install_cmd = [str(vpy), "-m", "pip", "install", "--disable-pip-version-check", *spec["packages"]]
            pip_proc = subprocess.run(
                install_cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=600,
            )
            if pip_proc.returncode != 0:
                raise WikiError(
                    ErrorCode.ASR_FAILED,
                    f"Failed to install local ASR engine '{engine}' packages ({', '.join(spec['packages'])}): "
                    f"{(pip_proc.stderr or pip_proc.stdout)[-400:]}",
                    stage="asr_setup",
                    repair_hints={"venv_dir": str(vdir), "packages": spec["packages"]},
                )

    asr_cfg = {
        "backend": "openai-compatible",
        "engine": engine,
        "endpoint": endpoint,
        "model": chosen_model,
        "api_key_env": None,
        "auto_start": auto_start,
        "idle_timeout": idle_timeout,
        "managed_local": True,
        "port": port,
        "configured_at": utc_now_iso(),
    }
    download_hints = asr_model_download_hints(
        engine,
        chosen_model,
        estimated_size=spec.get("estimated_download_size"),
    )
    if progress_fn is not None:
        progress_fn(f"[transfolio] [3/3] Configured local ASR ({engine} / {chosen_model}).")
        progress_fn(
            f"[transfolio] Model weights ({download_hints['estimated_download_size']}) download on first run to "
            f"{download_hints['cache_dir']} (HF_ENDPOINT={download_hints['hf_endpoint']}; "
            f"set HF_ENDPOINT=https://hf-mirror.com if HuggingFace is slow)."
        )
    if vault is not None:
        write_vault_asr_config(vault, asr_cfg)

    return {
        "engine": engine,
        "model": chosen_model,
        "endpoint": endpoint,
        "platform_note": spec["platform_note"],
        "asr_venv": str(vdir),
        "vault_configured": vault is not None,
        "asr_config": asr_cfg,
        "download_hints": download_hints,
        "next_command": "folio asr start",
    }


def configure_asr(
    vault: Vault,
    *,
    endpoint: str,
    model: str,
    engine: str = "openai-compatible",
    api_key_env: str | None = None,
    auto_start: bool = False,
) -> dict[str, Any]:
    """Persist any local or cloud OpenAI-compatible ASR endpoint into the Vault config."""
    cleaned_ep = endpoint.strip()
    parsed = urlparse(cleaned_ep)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            f"Invalid ASR endpoint URL: {endpoint}",
            stage="asr_configure",
            repair_hints={"example": DEFAULT_ASR_ENDPOINT},
        )
    if not model.strip():
        raise WikiError(ErrorCode.INVALID_INPUT, "ASR model name must not be empty.", stage="asr_configure")

    asr_cfg = {
        "backend": "openai-compatible",
        "engine": engine,
        "endpoint": cleaned_ep,
        "model": model.strip(),
        "api_key_env": api_key_env.strip() if api_key_env else None,
        "auto_start": auto_start,
        "managed_local": False,
        "configured_at": utc_now_iso(),
    }
    write_vault_asr_config(vault, asr_cfg)
    health = _probe_health(cleaned_ep)
    return {
        "vault_path": str(vault.root),
        "asr_config": asr_cfg,
        "health_reachable": health is not None,
        "health": health,
    }


def disable_asr(vault: Vault) -> dict[str, Any]:
    """Clear Vault default ASR configuration (does not uninstall `.venv-asr/`)."""
    write_vault_asr_config(vault, None)
    return {"vault_path": str(vault.root), "asr_configured": False}


def _summarize_asr_progress(live: dict[str, Any] | None, *, daemon_running: bool) -> str:
    if live is None:
        if daemon_running:
            return "Starting / loading model · awaiting live status"
        return "No live ASR status."
    job = live.get("current_job") or {}
    summary = str(job.get("stage") or live.get("stage") or live.get("status") or "online")
    if job.get("chunk_total"):
        summary += f" · chunk {job.get('chunk_index', 0)}/{job['chunk_total']}"
        if job.get("percent") is not None:
            summary += f" ({job['percent']}%)"
    return f"{summary} · queued: {live.get('queued_jobs', 'unavailable')}"


def asr_status(vault: Vault | None = None, *, pkg_root: Path | None = None, log_lines: int = 8) -> dict[str, Any]:
    """Read-only inspection of Vault ASR config, isolated `.venv-asr`, and running daemon health."""
    vault_cfg = read_vault_asr_config(vault) if vault is not None else None
    vdir = asr_venv_dir(pkg_root=pkg_root)
    vpy = asr_venv_python(pkg_root=pkg_root)
    state_path = asr_state_file(pkg_root=pkg_root)
    daemon_state: dict[str, Any] | None = None
    daemon_running = False
    if state_path.is_file():
        try:
            st = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(st, dict):
                pid = int(st.get("pid", 0))
                daemon_running = _is_managed_asr_process(
                    pid, endpoint=str(st.get("endpoint")) if st.get("endpoint") else None
                )
                daemon_state = {**st, "alive": daemon_running}
        except (OSError, ValueError):
            daemon_state = None

    endpoint = (
        str(vault_cfg["endpoint"])
        if vault_cfg and vault_cfg.get("endpoint")
        else (str(daemon_state["endpoint"]) if daemon_state and daemon_state.get("endpoint") else DEFAULT_ASR_ENDPOINT)
    )
    health = _probe_health(endpoint)
    trusted_status_doc = None
    status_path = asr_status_file(pkg_root=pkg_root)
    if daemon_running and daemon_state and status_path.is_file():
        try:
            doc = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and doc.get("pid") == daemon_state.get("pid"):
                trusted_status_doc = doc
        except (OSError, ValueError):
            pass
    live_status = health if health is not None else trusted_status_doc
    live_status_source = "http" if health is not None else ("status_file" if trusted_status_doc is not None else "none")
    config_matches = (
        None if not vault_cfg else
        live_status.get("model") == vault_cfg.get("model") and
        (vault_cfg.get("engine") not in ("qwen3-asr", "whisper") or live_status.get("engine") == vault_cfg.get("engine"))
    ) if live_status is not None else None

    return {
        "vault_asr_config": vault_cfg,
        "asr_venv_exists": vpy.is_file(),
        "asr_venv_dir": str(vdir),
        "installed_engines": _installed_asr_engines(pkg_root=pkg_root),
        "managed_daemon": daemon_state,
        "managed_daemon_running": daemon_running,
        "endpoint": endpoint,
        "endpoint_online": health is not None,
        "health": health,
        "config_matches_running": config_matches,
        "live_status": live_status,
        "progress_summary": _summarize_asr_progress(live_status, daemon_running=daemon_running),
        "live_status_source": live_status_source,
        "log_tail": read_asr_log_tail(asr_log_file(pkg_root=pkg_root), lines=log_lines) if log_lines > 0 else [],
    }


def format_asr_status_panel(status: dict[str, Any]) -> str:
    live = status.get("live_status") or {}
    daemon = status.get("managed_daemon") or {}
    if status.get("endpoint_online"):
        state = "ONLINE"
    elif status.get("managed_daemon_running") and status.get("live_status_source") == "status_file":
        state = "RUNNING (status_file)"
    else:
        state = "OFFLINE"
    lines = [f"ASR {state}", f"Endpoint: {status.get('endpoint') or '-'}",
             f"Engine & Model: {live.get('engine') or daemon.get('engine') or '-'} / {live.get('model') or daemon.get('model') or '-'}",
             f"PID: {live.get('pid') or daemon.get('pid') or '-'}",
             f"Model Loaded: {'yes' if live.get('loaded') else 'no'}",
             f"Config Match: {status.get('config_matches_running') if status.get('config_matches_running') is not None else 'unknown'}"]
    if live.get("status"):
        lines.append(f"Activity: {live['status']}")
    job = live.get("current_job")
    if job:
        lines.extend(["Current Job:", f"  Stage: {job.get('stage', '-')}", f"  File: {job.get('filename', '-')}"])
        idx, total, pct = job.get("chunk_index"), job.get("chunk_total"), int(job.get("percent") or 0)
        if total:
            filled = max(0, min(10, round(pct / 10)))
            lines.append(f"  Progress: [{'█' * filled}{'░' * (10-filled)}] {idx}/{total} ({pct}%)")
        if job.get("audio_duration_seconds") is not None:
            lines.append(f"  Audio: {job['audio_duration_seconds']}s")
        lines.append(f"  Elapsed: {job.get('elapsed_seconds', 0)}s | Queued: {live.get('queued_jobs', 0)}")
    if live.get("status", "idle") == "idle" and int(live.get("idle_timeout") or 0) > 0:
        idle = int(live.get("idle_seconds") or 0); timeout = int(live["idle_timeout"])
        lines.append(f"Idle Countdown: idle {idle}s / {timeout}s (auto-sleep in {max(0, timeout-idle)}s)")
    last = live.get("last_job")
    if last:
        lines.append(f"Last Job: {last.get('status')} | {last.get('filename')} | {last.get('elapsed_seconds')}s | segments={last.get('segments')}")
    tail = status.get("log_tail") or []
    if tail:
        lines.append("Recent Log Tail:")
        lines.extend(f"  {line}" for line in tail)
    return "\n".join(lines)


def watch_local_asr(*, vault: Vault | None = None, pkg_root: Path | None = None, interval: float = 1.0, log_lines: int = 8, once: bool = False, stream=None) -> int:
    import sys as _sys
    out = stream or _sys.stdout
    try:
        while True:
            panel = format_asr_status_panel(asr_status(vault, pkg_root=pkg_root, log_lines=log_lines))
            if getattr(out, "isatty", lambda: False)():
                out.write("\033[2J\033[H")
            out.write(panel + "\n"); out.flush()
            if once:
                break
            time.sleep(max(0.05, interval))
    except KeyboardInterrupt:
        return 0
    return 0


def tail_asr_log(*, pkg_root: Path | None = None, lines: int = 30, follow: bool = False, interval: float = 0.5, stream=None) -> int:
    import sys as _sys
    out = stream or _sys.stdout
    path = asr_log_file(pkg_root=pkg_root)
    for line in read_asr_log_tail(path, lines=lines):
        out.write(line + "\n")
    out.flush()
    if not follow:
        return 0
    try:
        initial_stat = path.stat()
        offset = initial_stat.st_size
        identity = (initial_stat.st_dev, initial_stat.st_ino)
    except OSError:
        offset = 0
        identity = None
    try:
        while True:
            try:
                stat = path.stat()
                size = stat.st_size
                current_identity = (stat.st_dev, stat.st_ino)
                if size < offset or (identity is not None and current_identity != identity):
                    offset = 0
                identity = current_identity
                with path.open("rb") as f:
                    f.seek(offset); chunk = f.read(); offset = f.tell()
                if chunk:
                    text = chunk.decode("utf-8", errors="replace")
                    for line in text.splitlines():
                        if "\r" in line:
                            line = next((part for part in reversed(line.split("\r")) if part.strip()), "")
                        if line.strip(): out.write(line + "\n")
                    out.flush()
            except OSError:
                offset = 0
            time.sleep(max(0.05, interval))
    except KeyboardInterrupt:
        return 0


def _start_local_asr_unlocked(
    *,
    vault: Vault | None = None,
    engine: str | None = None,
    model: str | None = None,
    host: str = "127.0.0.1",
    port: int | None = None,
    chunk_seconds: int = 300,
    idle_timeout: int = DEFAULT_ASR_IDLE_TIMEOUT,
    foreground: bool = False,
    pkg_root: Path | None = None,
    wait_seconds: float = 15.0,
    progress_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Start the managed local ASR server inside `.venv-asr/`."""
    vault_cfg = read_vault_asr_config(vault) if vault is not None else None
    resolved_engine = engine or (str(vault_cfg.get("engine")) if vault_cfg and vault_cfg.get("engine") in ("qwen3-asr", "whisper") else "qwen3-asr")
    spec = preset_spec(resolved_engine)
    resolved_model = model or (str(vault_cfg.get("model")) if vault_cfg and vault_cfg.get("model") else spec["default_model"])
    resolved_port = port or (int(vault_cfg["port"]) if vault_cfg and vault_cfg.get("port") else 8000)
    endpoint = f"http://{host}:{resolved_port}/v1/audio/transcriptions"

    vpy = asr_venv_python(pkg_root=pkg_root)
    if not vpy.is_file():
        raise WikiError(
            ErrorCode.ASR_UNAVAILABLE,
            f"Managed local ASR environment not found at {asr_venv_dir(pkg_root=pkg_root)}.",
            stage="asr_start",
            repair_hints={
                "action": f"Run `folio asr setup --engine {resolved_engine}` first, or point to an external endpoint via `folio asr configure`.",
            },
        )

    src_dir = ((pkg_root or package_root()) / "src").resolve()
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else str(src_dir)

    cmd = [
        str(vpy),
        "-m",
        "knowledge_wiki.asr_server",
        "--host",
        host,
        "--port",
        str(resolved_port),
        "--engine",
        resolved_engine,
        "--model",
        resolved_model,
        "--chunk-seconds",
        str(chunk_seconds),
        "--idle-timeout",
        str(idle_timeout),
        "--state-file",
        str(asr_state_file(pkg_root=pkg_root)),
        "--status-file",
        str(asr_status_file(pkg_root=pkg_root)),
    ]

    download_hints = asr_model_download_hints(
        resolved_engine,
        resolved_model,
        estimated_size=spec.get("estimated_download_size"),
    )
    if progress_fn is not None:
        progress_fn(f"[transfolio] Starting local ASR server ({resolved_engine} / {resolved_model}) on {endpoint}...")

    if foreground:
        if progress_fn is not None:
            progress_fn(
                f"[transfolio] First transcription loads weights into {download_hints['cache_dir']} "
                f"(set HF_ENDPOINT=https://hf-mirror.com if HuggingFace is slow)."
            )
        proc = subprocess.run(cmd, env=env, check=False)
        return {"foreground": True, "returncode": proc.returncode, "endpoint": endpoint}

    rt_dir = asr_runtime_dir(pkg_root=pkg_root)
    rt_dir.mkdir(parents=True, exist_ok=True)
    log_path = asr_log_file(pkg_root=pkg_root)
    rotate_asr_log_if_needed(log_path)
    with log_path.open("ab") as log_f:
        child = subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=log_f,
            start_new_session=True,
        )

    if progress_fn is not None:
        progress_fn("[transfolio] Waiting for local ASR /health...")

    deadline = time.monotonic() + wait_seconds
    health: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        if child.poll() is not None:
            tail = log_path.read_text(encoding="utf-8", errors="replace")[-400:] if log_path.is_file() else ""
            raise WikiError(
                ErrorCode.ASR_FAILED,
                f"Local ASR server exited unexpectedly (code {child.returncode}): {tail}",
                stage="asr_start",
                repair_hints={"log_path": str(log_path)},
            )
        health = _probe_health(endpoint, timeout=0.5)
        if health is not None:
            break
        time.sleep(0.25)

    if health is None:
        raise WikiError(
            ErrorCode.ASR_UNAVAILABLE,
            f"Local ASR server started (pid {child.pid}) but did not pass /health within {wait_seconds}s.",
            stage="asr_start",
            repair_hints={"log_path": str(log_path), "pid": child.pid},
        )

    state_doc = {
        "pid": child.pid,
        "engine": resolved_engine,
        "model": resolved_model,
        "host": host,
        "port": resolved_port,
        "endpoint": endpoint,
        "log_path": str(log_path),
        "started_at": utc_now_iso(),
    }
    atomic_write_json(asr_state_file(pkg_root=pkg_root), state_doc)
    if progress_fn is not None:
        progress_fn(f"[transfolio] Local ASR server ready (pid={child.pid}).")
        progress_fn(
            f"[transfolio] First transcription loads weights into {download_hints['cache_dir']} "
            f"(set HF_ENDPOINT=https://hf-mirror.com if HuggingFace is slow)."
        )
    return {"already_running": False, **state_doc, "health": health}


def start_local_asr(
    *, vault: Vault | None = None, engine: str | None = None, model: str | None = None,
    host: str = "127.0.0.1", port: int | None = None, chunk_seconds: int = 300,
    idle_timeout: int | None = None, foreground: bool = False, pkg_root: Path | None = None,
    wait_seconds: float = 15.0, progress_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    vault_cfg = read_vault_asr_config(vault) if vault is not None else None
    resolved_engine = engine or (str(vault_cfg.get("engine")) if vault_cfg and vault_cfg.get("engine") in ("qwen3-asr", "whisper") else "qwen3-asr")
    spec = preset_spec(resolved_engine)
    resolved_model = model or (str(vault_cfg.get("model")) if vault_cfg and vault_cfg.get("model") else spec["default_model"])
    resolved_port = port or (int(vault_cfg["port"]) if vault_cfg and vault_cfg.get("port") else 8000)
    configured_timeout = (vault_cfg or {}).get("idle_timeout")
    timeout = idle_timeout if idle_timeout is not None else int(
        configured_timeout if configured_timeout is not None else DEFAULT_ASR_IDLE_TIMEOUT
    )
    endpoint = f"http://{host}:{resolved_port}/v1/audio/transcriptions"

    def launch() -> dict[str, Any]:
        health = _probe_health(endpoint)
        if health is not None and not foreground:
            if health.get("engine") == resolved_engine and health.get("model") == resolved_model:
                return {"already_running": True, "endpoint": endpoint, "health": health, "log_path": str(asr_log_file(pkg_root=pkg_root))}
            state_path = asr_state_file(pkg_root=pkg_root)
            state: dict[str, Any] = {}
            try:
                raw = json.loads(state_path.read_text(encoding="utf-8"))
                state = raw if isinstance(raw, dict) else {}
            except (OSError, ValueError):
                pass
            pid = int(state.get("pid", 0) or 0)
            same_endpoint = state.get("endpoint") == endpoint
            managed = bool(
                pid
                and same_endpoint
                and health.get("pid") == pid
                and _is_managed_asr_process(pid, endpoint=endpoint)
            )
            if not managed:
                raise WikiError(ErrorCode.ASR_FAILED, f"ASR endpoint {endpoint} is occupied by another service; refusing to stop it.", stage="asr_start")
            stop_local_asr(pkg_root=pkg_root)
            result = _start_local_asr_unlocked(vault=vault, engine=resolved_engine, model=resolved_model, host=host, port=resolved_port, chunk_seconds=chunk_seconds, idle_timeout=timeout, foreground=False, pkg_root=pkg_root, wait_seconds=wait_seconds, progress_fn=progress_fn)
            result["restarted_for_config_change"] = True
            return result
        return _start_local_asr_unlocked(vault=vault, engine=resolved_engine, model=resolved_model, host=host, port=resolved_port, chunk_seconds=chunk_seconds, idle_timeout=timeout, foreground=foreground, pkg_root=pkg_root, wait_seconds=wait_seconds, progress_fn=progress_fn)

    if foreground:
        return launch()
    lock_path = asr_lock_file(pkg_root=pkg_root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        try:
            return launch()
        finally:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)


def stop_local_asr(*, pkg_root: Path | None = None) -> dict[str, Any]:
    """Gracefully stop the managed local ASR daemon if running."""
    state_path = asr_state_file(pkg_root=pkg_root)
    if not state_path.is_file():
        return {"stopped": False, "reason": "No managed local ASR daemon state file found."}
    try:
        st = json.loads(state_path.read_text(encoding="utf-8"))
        pid = int(st.get("pid", 0))
    except (OSError, ValueError):
        state_path.unlink(missing_ok=True)
        asr_status_file(pkg_root=pkg_root).unlink(missing_ok=True)
        return {"stopped": False, "reason": "Removed corrupt daemon state file."}

    endpoint = str(st.get("endpoint")) if st.get("endpoint") else None
    if not _is_managed_asr_process(pid, endpoint=endpoint):
        state_path.unlink(missing_ok=True)
        asr_status_file(pkg_root=pkg_root).unlink(missing_ok=True)
        return {"stopped": False, "pid": pid, "reason": "PID is not a managed knowledge_wiki.asr_server process; cleaned stale state file."}
    was_alive = True
    if was_alive:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and _pid_alive(pid):
            time.sleep(0.1)
    state_path.unlink(missing_ok=True)
    asr_status_file(pkg_root=pkg_root).unlink(missing_ok=True)
    return {"stopped": was_alive, "pid": pid}


def ensure_managed_asr_running(*, vault: Vault | None = None, pkg_root: Path | None = None) -> dict[str, Any]:
    """Start managed local ASR daemon on demand if not already online."""
    return start_local_asr(vault=vault, pkg_root=pkg_root)


def restart_local_asr(
    *, vault: Vault | None = None, engine: str | None = None, model: str | None = None,
    host: str = "127.0.0.1", port: int | None = None, chunk_seconds: int = 300,
    idle_timeout: int | None = None, pkg_root: Path | None = None,
    progress_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    if progress_fn is not None:
        progress_fn("[transfolio] Restarting local ASR server...")
    stop_local_asr(pkg_root=pkg_root)
    return start_local_asr(vault=vault, engine=engine, model=model, host=host, port=port, chunk_seconds=chunk_seconds, idle_timeout=idle_timeout, pkg_root=pkg_root, progress_fn=progress_fn)
