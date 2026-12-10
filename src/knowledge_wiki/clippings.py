"""Import user-owned clipping snapshots without changing the original files."""

from __future__ import annotations

import os
import re
import stat
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from .capture import _load_registry, import_local_file
from .errors import ErrorCode, WikiError
from .vault import Vault, sha256_bytes

_CLIPPINGS = Path("notes/clippings")
_EXTENSIONS = {".md", ".markdown", ".html", ".htm"}
_MAX_BYTES = 16 * 1024 * 1024


def _read_snapshot(name: str, directory: int) -> bytes:
    if not stat.S_ISREG(
        os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
    ):
        raise WikiError(
            ErrorCode.SCOPE_VIOLATION, "Clippings must be regular files."
        )
    fd = os.open(
        name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
    )
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise WikiError(
                ErrorCode.SCOPE_VIOLATION,
                "Clippings must be regular files without links.",
            )
        if before.st_size > _MAX_BYTES:
            raise WikiError(
                ErrorCode.INVALID_INPUT, "Clipping exceeds the 16 MiB limit."
            )
        snapshot = stream.read(_MAX_BYTES + 1)
        after = os.fstat(fd)
    if len(snapshot) > _MAX_BYTES:
        raise WikiError(
            ErrorCode.INVALID_INPUT, "Clipping exceeds the 16 MiB limit."
        )
    if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
        len(snapshot),
        after.st_mtime_ns,
        after.st_ctime_ns,
    ):
        raise WikiError(
            ErrorCode.SOURCE_UNAVAILABLE,
            "Clipping changed while being read. Retry after saving.",
        )
    return snapshot


def _already_imported(vault: Vault, source_id: str) -> bool:
    record = _load_registry(vault, source_id)
    if not isinstance(record, dict):
        raise WikiError(
            ErrorCode.SOURCE_UNAVAILABLE, "Clipping registry entry is invalid."
        )
    version = record.get("current_version")
    if (
        record.get("status") != "ready"
        or record.get("privacy_scope") != "local_only"
        or not isinstance(version, str)
        or not re.fullmatch(r"[0-9a-f]{12}", version)
    ):
        return False
    directory = vault.sources_dir / source_id / version
    return all(
        vault.checked_path(directory / name).is_file()
        for name in ("evidence.md", "metadata.json")
    )


def scan_clippings(
    vault: Vault,
    *,
    dry_run: bool = False,
    limit: int | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Read local Markdown/HTML clips and stage only new content for import."""
    result: dict[str, list[dict[str, Any]]] = {
        "planned": [],
        "imported": [],
        "skipped": [],
        "failed": [],
    }
    if limit is not None and limit <= 0:
        return result
    handled: set[str] = set()

    def fail(path: Path, code: str, message: str) -> None:
        result["failed"].append(
            {"path": path.as_posix(), "error_code": code, "message": message}
        )

    with ExitStack() as stack:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = None
        try:
            for part in (vault.root, *_CLIPPINGS.parts):
                directory = os.open(part, flags, dir_fd=directory)
                stack.callback(os.close, directory)
        except FileNotFoundError:
            return result
        except OSError:
            fail(
                _CLIPPINGS,
                ErrorCode.SCOPE_VIOLATION,
                "Clippings directory must be readable and inside the Vault.",
            )
            return result

        def folder_error(exc: OSError) -> None:
            fail(
                _CLIPPINGS / (exc.filename or "."),
                ErrorCode.SOURCE_UNAVAILABLE,
                "Could not read clipping folder.",
            )

        for parent, dirs, files, fd in os.fwalk(
            ".", onerror=folder_error, follow_symlinks=False, dir_fd=directory
        ):
            dirs.sort()
            for name in sorted(files):
                relative = _CLIPPINGS / parent / name
                if relative.suffix.lower() not in _EXTENSIONS:
                    continue
                try:
                    snapshot = _read_snapshot(name, fd)
                    digest = sha256_bytes(snapshot)
                    source_id = f"clip-{digest}"
                    entry = {
                        "path": relative.as_posix(),
                        "source_id": source_id,
                        "sha256": digest,
                    }
                    if source_id in handled or _already_imported(
                        vault, source_id
                    ):
                        result["skipped"].append(
                            {**entry, "reason": "already_imported"}
                        )
                        continue
                    if dry_run:
                        result["planned"].append(entry)
                    else:
                        imported = import_local_file(
                            vault,
                            vault.root / relative,
                            kind="article",
                            source_id=source_id,
                            original_url=relative.as_posix(),
                            local_only=True,
                            _snapshot=snapshot,
                        )
                        result["imported"].append(
                            {
                                **entry,
                                "evidence_path": imported["evidence_path"],
                                "version": imported["version"],
                                "privacy_scope": imported["privacy_scope"],
                            }
                        )
                    handled.add(source_id)
                    if limit is not None and len(handled) >= limit:
                        return result
                except WikiError as exc:
                    fail(relative, exc.error_code, exc.message)
                except (OSError, ValueError):
                    fail(
                        relative,
                        ErrorCode.SOURCE_UNAVAILABLE,
                        "Could not read or import this clipping.",
                    )
    return result
