"""Atomic staging for validated library artifacts."""
from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from typing import Any

from .vault import Vault


class StagingSandbox:
    def __init__(self, vault: Vault, target_dir: Path):
        self.vault = vault
        self.target_dir = vault.checked_path(target_dir)
        self.token = secrets.token_hex(8)
        self.staged: dict[str, Path] = {}
        self.committed = False

    def __enter__(self) -> "StagingSandbox":
        if not self.target_dir.is_relative_to(self.vault.library_dir):
            raise ValueError("Staging directory must be under library/")
        self.target_dir.mkdir(parents=True, exist_ok=True)
        return self

    def stage_path(self, filename: str) -> Path:
        target = self.vault.checked_path(self.target_dir / filename)
        if target.parent != self.target_dir:
            raise ValueError("Staged files must share the target directory")
        path = self.vault.checked_path(self.target_dir / f".staging-{self.token}-{filename}")
        self.staged[filename] = path
        return path

    def write_text(self, target_filename: str, content: str) -> Path:
        path = self.stage_path(target_filename); path.write_text(content, encoding="utf-8"); return path

    def write_json(self, target_filename: str, payload: Any) -> Path:
        return self.write_text(target_filename, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

    def commit(self) -> None:
        for filename, staged in self.staged.items():
            os.replace(staged, self.vault.checked_path(self.target_dir / filename))
        self.committed = True

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self.committed:
            for path in self.staged.values():
                path.unlink(missing_ok=True)
