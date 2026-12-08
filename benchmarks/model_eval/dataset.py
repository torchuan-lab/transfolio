"""Dataset schema and loader for the public model evaluation harness."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_DATASET = Path(__file__).resolve().parent / "fixtures"
FORBIDDEN = ("/" + "Users/", "C:" + "\\" + "Users" + "\\", "her" + "/vault")


@dataclass
class EvalDataset:
    root: Path
    t1: dict[str, Any]
    t2: dict[str, Any]
    t3: dict[str, Any]
    t4: dict[str, Any]
    t5: dict[str, Any]
    t6: dict[str, Any]

    def image_bytes(self, filename: str) -> bytes:
        return (self.root / "t4_visuals" / filename).read_bytes()


def validate_dataset_hygiene(dataset_dir: Path) -> list[str]:
    errors = []
    for path in sorted(dataset_dir.rglob("*.json")):
        try:
            content = path.read_text(encoding="utf-8")
        except OSError as exc:
            errors.append(f"{path}: {exc}")
            continue
        for marker in FORBIDDEN:
            if marker.casefold() in content.casefold():
                errors.append(f"{path}: forbidden marker {marker!r}")
    return errors


def _read(root: Path, rel: str) -> dict[str, Any]:
    path = root / rel
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


def load_dataset(dataset_dir: Path | str | None = None) -> EvalDataset:
    root = Path(dataset_dir or DEFAULT_DATASET).resolve()
    hygiene = validate_dataset_hygiene(root)
    if hygiene:
        raise ValueError("Dataset hygiene errors: " + "; ".join(hygiene))
    return EvalDataset(root, _read(root, "t1_papers.json"), _read(root, "t2_sources.json"),
                       _read(root, "t3_translation.json"), _read(root, "t4_visuals/manifest.json"),
                       _read(root, "t5_earnings.json"), _read(root, "t6_speakers.json"))
