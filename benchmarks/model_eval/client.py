"""Zero-dependency OpenAI-compatible evaluation client."""

from __future__ import annotations

import base64
import json
import os
import platform
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


def _loopback(url: str) -> bool:
    return (urllib.parse.urlparse(url).hostname or "").lower() in {"localhost", "127.0.0.1", "::1"}


def _opener(url: str):
    return urllib.request.build_opener(urllib.request.ProxyHandler({})) if _loopback(url) else urllib.request.build_opener()


def _extract_json(text: str) -> Any:
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", cleaned, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        cleaned = fence.group(1).strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start != -1 and end > start:
            return json.loads(cleaned[start : end + 1])
        raise


def _append_schema_hint(messages: list[dict[str, Any]], json_schema: dict[str, Any]) -> list[dict[str, Any]]:
    instruction = "Return ONLY a valid JSON object matching this JSON Schema:\n" + json.dumps(
        json_schema, ensure_ascii=False, separators=(",", ":"))
    if not messages:
        return [{"role": "user", "content": instruction}]
    result = [*messages]
    last = {**result[-1]}
    content = last.get("content", "")
    if isinstance(content, list):
        last["content"] = [*content, {"type": "text", "text": instruction}]
    else:
        last["content"] = str(content) + "\n\n" + instruction
    result[-1] = last
    return result


class EvalClient:
    def __init__(self, endpoint: str, model: str, api_key_env: str | None = None,
                 thinking_mode: str = "off", cache_store: str = "off", timeout_s: int = 120):
        self.endpoint, self.model = endpoint.rstrip("/"), model
        self.api_key = os.environ.get(api_key_env) if api_key_env else None
        self.thinking_mode, self.cache_store, self.timeout_s = thinking_mode, cache_store, timeout_s
        self.call_stats: list[dict[str, Any]] = []
        self._schema_disabled = False

    def chat(self, messages: list[dict[str, Any]], *, json_schema: dict[str, Any] | None = None,
             temperature: float = 0.0, max_tokens: int = 1024, label: str = "") -> dict[str, Any]:
        payload: dict[str, Any] = {"model": self.model, "messages": messages,
                                   "temperature": temperature, "max_tokens": max_tokens}
        if self.thinking_mode in {"on", "off"}:
            payload["chat_template_kwargs"] = {"enable_thinking": self.thinking_mode == "on"}
        if json_schema and self._schema_disabled:
            messages = _append_schema_hint(messages, json_schema)
            payload["messages"] = messages
        schema_used = bool(json_schema and not self._schema_disabled)
        if schema_used:
            payload["response_format"] = {"type": "json_schema", "json_schema": {
                "name": json_schema.get("title", "eval_response"), "strict": True, "schema": json_schema}}
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        if self.cache_store == "off":
            headers["X-oMLX-Cache-Store"] = "off"
        url = self.endpoint + "/chat/completions"
        started = time.monotonic()
        try:
            data = self._post(url, payload, headers)
        except urllib.error.HTTPError as exc:
            if schema_used and exc.code in (400, 422):
                exc.close()
                self._schema_disabled = True
                payload.pop("response_format", None)
                messages = _append_schema_hint(messages, json_schema)
                payload["messages"] = messages
                data = self._post(url, payload, headers)
            else:
                raise
        elapsed = round(time.monotonic() - started, 4)
        choices = data.get("choices") if isinstance(data, dict) else None
        first_choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        message = first_choice.get("message") if isinstance(first_choice.get("message"), dict) else {}
        content = message.get("content", "")
        try:
            parsed = _extract_json(content) if isinstance(content, str) else content
            first_pass = isinstance(parsed, dict)
            if not first_pass:
                parsed = {}
        except (json.JSONDecodeError, TypeError):
            parsed, first_pass = {}, False
        self.call_stats.append({"label": label, "latency_s": elapsed, "json_first_pass": first_pass})
        return {"data": parsed, "json_first_pass": first_pass, "latency_s": elapsed}

    def _post(self, url: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
        with _opener(url).open(req, timeout=self.timeout_s) as response:
            return json.loads(response.read().decode("utf-8"))


def _sysctl(key: str) -> str | None:
    try:
        return subprocess.check_output(["sysctl", "-n", key], text=True, timeout=2).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def probe_hardware() -> dict[str, Any]:
    mem = _sysctl("hw.memsize")
    result: dict[str, Any] = {"os": platform.system(), "arch": platform.machine(),
                              "total_ram_bytes": int(mem) if mem and mem.isdigit() else None}
    try:
        disk = shutil.disk_usage(Path.home())
        result["free_disk_bytes"] = disk.free
    except OSError:
        result["free_disk_bytes"] = None
    settings = Path.home() / ".omlx" / "settings.json"
    try:
        cfg = json.loads(settings.read_text(encoding="utf-8"))
        result["omlx_port"] = cfg.get("server", {}).get("port")
        result["omlx_ssd_cache_max_size"] = cfg.get("cache", {}).get("ssd_cache_max_size")
    except (OSError, ValueError, AttributeError):
        pass
    return result


def sample_vm_swap_mb() -> float | None:
    raw = _sysctl("vm.swapusage") or ""
    match = re.search(r"used\s*=\s*([0-9.]+)([MG])", raw)
    if not match:
        return None
    value = float(match.group(1))
    return round(value * (1024 if match.group(2) == "G" else 1), 2)


def fetch_health(base_url: str) -> dict[str, Any]:
    url = base_url.rstrip("/") + "/health"
    try:
        with _opener(url).open(url, timeout=5) as response:
            data = json.loads(response.read().decode())
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def list_endpoint_models(endpoint: str, api_key: str | None = None) -> list[str]:
    url = endpoint.rstrip("/") + "/models"
    headers = {"Authorization": "Bearer " + api_key} if api_key else {}
    req = urllib.request.Request(url, headers=headers)
    with _opener(url).open(req, timeout=10) as response:
        data = json.loads(response.read().decode())
    return [item["id"] for item in data.get("data", []) if isinstance(item, dict) and item.get("id")]


def image_data_uri(content: bytes, mime: str = "image/png") -> str:
    return f"data:{mime};base64," + base64.b64encode(content).decode("ascii")
