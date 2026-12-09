"""Host-level mutual exclusion for local model inference."""
from __future__ import annotations

import fcntl
import os
import time
from pathlib import Path

from .errors import ErrorCode, WikiError

DEFAULT_COMPUTE_LOCK_TIMEOUT = 300.0


def default_compute_lock_path() -> Path:
    configured = os.environ.get("TRANSFOLIO_COMPUTE_LOCK", "").strip()
    return Path(configured).expanduser() if configured else Path.home() / ".cache" / "transfolio" / "compute.lock"


class ComputeLease:
    def __init__(self, fd: int, path: Path) -> None:
        self.fd = fd
        self.path = path

    def __enter__(self) -> "ComputeLease":
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)


def acquire_compute_lock(*, timeout_seconds: float = DEFAULT_COMPUTE_LOCK_TIMEOUT, lock_path: Path | None = None, poll_interval: float = 0.05) -> ComputeLease:
    path = (lock_path or default_compute_lock_path()).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    started = time.monotonic()
    deadline = started + max(0.0, timeout_seconds)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return ComputeLease(fd, path)
            except BlockingIOError as exc:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    elapsed = time.monotonic() - started
                    raise WikiError(
                        ErrorCode.RESOURCE_GUARD_BLOCKED,
                        f"Timed out after {timeout_seconds:.1f}s waiting for host compute lock ({path}).",
                        stage="scheduler",
                        repair_hints={
                            "guard_type": "compute_lock_timeout",
                            "current_value": round(elapsed, 2),
                            "limit_value": timeout_seconds,
                            "lock_path": str(path),
                            "suggested_actions": [
                                "Wait for the active local model or ASR job to finish.",
                                "Increase the compute lock timeout or run tasks sequentially.",
                            ],
                        },
                    ) from exc
                time.sleep(min(poll_interval, remaining))
    except BaseException:
        os.close(fd)
        raise
