"""Resolve Vault task configuration to a normalized execution route."""
from __future__ import annotations

import json
from dataclasses import dataclass

from .asr import read_vault_asr_config
from .hardware import (
    HardwareProfile,
    load_model_presets,
    probe_hardware,
    recommend_tier,
)
from .model_client import is_loopback_url
from .vault import Vault

TASK_DEFAULT_SLOTS = {
    "asr": "asr",
    "triage": "llm_local",
    "skim": "llm_local",
    "translate": "llm_local",
    "polish": "llm_local",
    "digest_local": "llm_local",
    "briefing": "llm_local",
    "visuals": "vlm_local",
    "dream_route": "llm_local",
    "digest_strong": "llm_strong",
    "dream_synthesize": "llm_strong",
    "synthesize": "llm_strong",
    "qa": "llm_strong",
}


@dataclass(frozen=True)
class TaskRoute:
    task: str
    slot: str
    tier: str
    endpoint: str | None
    model: str | None
    provider: str
    api_key_env: str | None
    max_context_tokens: int
    is_local: bool
    requires_compute_lock: bool
    disable_thinking: bool


def resolve_task_route(vault: Vault, task: str, *, slot: str | None = None, hardware_override: HardwareProfile | None = None) -> TaskRoute:
    resolved_slot = slot or TASK_DEFAULT_SLOTS.get(task, "llm_local")
    hw = hardware_override or probe_hardware()
    tier = str(recommend_tier(hw)["tier"])
    tier_default = int(load_model_presets()["tiers"][tier]["max_context_tokens"])
    try:
        config = json.loads(vault.checked_path(vault.config_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        config = {}
    raw = read_vault_asr_config(vault) if resolved_slot == "asr" else (config.get("models", {}).get(resolved_slot) if isinstance(config, dict) and isinstance(config.get("models"), dict) else None)
    raw = raw if isinstance(raw, dict) else {}
    endpoint = raw.get("endpoint") if isinstance(raw.get("endpoint"), str) else None
    model = raw.get("model") if isinstance(raw.get("model"), str) else None
    override = raw.get("max_context_tokens")
    max_context = override if isinstance(override, int) and not isinstance(override, bool) and override > 0 else tier_default
    local = bool(endpoint and is_loopback_url(endpoint))
    return TaskRoute(task, resolved_slot, tier, endpoint, model, str(raw.get("provider") or "openai_compatible"), raw.get("api_key_env") if isinstance(raw.get("api_key_env"), str) else None, max_context, local, local, bool(raw.get("disable_thinking", True)))
