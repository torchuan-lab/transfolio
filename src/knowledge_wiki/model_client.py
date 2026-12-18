"""Unified OpenAI-compatible local model runtime, oMLX detection, and slot config."""

from __future__ import annotations

import json
import os
import re
import shutil
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .errors import ErrorCode, WikiError
from .hardware import (
    HardwareProfile,
    load_model_presets,
    probe_hardware,
    recommend_tier,
)
from .privacy import (
    assert_endpoint_allowed,
    is_loopback_url,
)
from .vault import Vault, read_vault_config, save_vault_config

SLOT_ALIASES = {
    "chat": "llm_local",
    "vision": "vlm_local",
    "asr": "asr",
    "llm_local": "llm_local",
    "vlm_local": "vlm_local",
    "llm_strong": "llm_strong",
}
SUPPORTED_PROVIDERS = ("openai_compatible", "anthropic", "gemini")
DEFAULT_PROVIDER_ENDPOINTS = {
    "anthropic": "https://api.anthropic.com/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
}
ANTHROPIC_API_VERSION = "2023-06-01"
ENV_VAR_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
SIZE_RE = re.compile(r"^\s*([\d.]+)\s*(TB|T|GB|G|MB|M|KB|K|B)?\s*$", re.IGNORECASE)


def infer_provider(endpoint: str | None, provider: str | None = None) -> str:
    """Resolve and validate the wire protocol provider for a model slot."""
    if provider is not None:
        normalized = str(provider).strip().lower()
        if normalized not in SUPPORTED_PROVIDERS:
            raise WikiError(
                ErrorCode.INVALID_INPUT,
                f"Unsupported provider {provider!r}; choose one of: {', '.join(SUPPORTED_PROVIDERS)}.",
            )
        return normalized
    host = (urllib.parse.urlsplit(str(endpoint or "")).hostname or "").lower()
    if host == "api.anthropic.com" or host.endswith(".anthropic.com"):
        return "anthropic"
    if host == "generativelanguage.googleapis.com":
        return "gemini"
    return "openai_compatible"


def _normalize_provider_endpoint(endpoint: str, provider: str) -> str:
    clean = endpoint.strip().rstrip("/")
    if provider == "anthropic":
        for suffix in ("/v1/messages", "/messages"):
            if clean.endswith(suffix):
                clean = clean[: -len(suffix)].rstrip("/")
        return clean if clean.endswith("/v1") else clean + "/v1"
    if provider == "gemini":
        if "/models/" in clean:
            clean = clean.split("/models/", 1)[0].rstrip("/")
        return clean if re.search(r"/v1(?:beta)?$", clean) else clean + "/v1beta"
    return _api_v1_url(clean)


class _LoopbackRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(req.full_url)[:2] != urllib.parse.urlsplit(newurl)[:2]:
            raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener(url: str) -> urllib.request.OpenerDirector:
    if is_loopback_url(url):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}), _LoopbackRedirect())
    return urllib.request.build_opener()


def _base_server_url(endpoint: str) -> str:
    """Normalize any OpenAI-compatible endpoint to scheme://host[:port]."""
    clean = endpoint.strip().rstrip("/")
    for suffix in ("/v1/audio/transcriptions", "/v1/chat/completions", "/v1"):
        if clean.endswith(suffix):
            return clean[: -len(suffix)].rstrip("/")
    return clean


def _api_v1_url(endpoint: str) -> str:
    """Normalize an endpoint to its single `/v1` base URL."""
    return _base_server_url(endpoint) + "/v1"


def _asr_endpoint_url(endpoint: str) -> str:
    """Normalize an endpoint to its `/v1/audio/transcriptions` URL."""
    clean = endpoint.strip().rstrip("/")
    if clean.endswith("/audio/transcriptions"):
        return clean
    return _api_v1_url(clean) + "/audio/transcriptions"


def _request_json(url: str, timeout: float, headers: dict[str, str] | None = None) -> tuple[int, Any]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with _opener(url).open(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8", errors="replace") or "{}")
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        return code, None


def probe_loopback_slot(
    slot: str, endpoint: str | None, model: str | None, api_key_env: str | None = None,
    *, timeout: float = 2.0,
) -> str:
    """Check a configured model without loading weights or submitting evidence."""
    if not isinstance(endpoint, str) or not endpoint or not isinstance(model, str) or not model:
        return "unconfigured"
    try:
        parsed = urllib.parse.urlsplit(endpoint)
        if parsed.scheme not in {"http", "https"} or parsed.username is not None or not is_loopback_url(endpoint):
            return "loopback_required"
    except ValueError:
        return "loopback_required"
    if api_key_env is not None and (not isinstance(api_key_env, str) or not ENV_VAR_RE.fullmatch(api_key_env)):
        return "auth_required"
    token = os.environ.get(api_key_env, "").strip() if api_key_env else ""
    if api_key_env and not token:
        return "auth_required"
    headers = {"Authorization": f"Bearer {token}"} if token else None
    base = _base_server_url(endpoint)
    reachable = False
    for path in ("/v1/models", "/api/tags", "/health"):
        try:
            code, payload = _request_json(base + path, timeout, headers)
        except (OSError, ValueError):
            continue
        reachable = True
        if code in {401, 403}:
            return "auth_required"
        if code != 200 or not isinstance(payload, dict):
            continue
        if path == "/health":
            if slot == "asr" and payload.get("engine") and payload.get("model") == model and payload.get("ok") is True:
                return "ready"
            continue
        entries = payload.get("data" if path == "/v1/models" else "models")
        if isinstance(entries, list):
            for row in entries:
                if not isinstance(row, dict) or (row.get("id") or row.get("name")) != model:
                    continue
                if slot in _classify_model_entry(row, {})["slots"]:
                    return "ready"
            return "model_not_ready"
    return "model_not_ready" if reachable else "offline"


def _extract_json_object(text: str) -> Any:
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
    schema_obj = json_schema.get("schema", json_schema)
    instruction = "Return ONLY a valid JSON object matching this JSON Schema:\n" + json.dumps(
        schema_obj, ensure_ascii=False, separators=(",", ":")
    )
    if not messages:
        return [{"role": "user", "content": instruction}]
    updated = list(messages)
    last = dict(updated[-1])
    content = last.get("content")
    if isinstance(content, list):
        last["content"] = [*content, {"type": "text", "text": instruction}]
    else:
        prefix = str(content or "")
        last["content"] = f"{prefix}\n\n{instruction}" if prefix else instruction
    updated[-1] = last
    return updated


def _validate_api_key_env(value: str | None) -> str | None:
    if value is not None and not ENV_VAR_RE.fullmatch(value):
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            "--api-key-env must be an uppercase environment variable name (e.g. OPENAI_API_KEY), never a plaintext secret.",
            repair_hints={"action": "Pass an environment variable name such as --api-key-env OPENAI_API_KEY."},
        )
    return value


class ModelClient:
    """Zero-dependency multi-provider chat client (OpenAI-compatible, Anthropic, Gemini) with bounded JSON repair."""

    def __init__(
        self,
        endpoint: str,
        model: str,
        slot: str = "llm_local",
        api_key_env: str | None = None,
        engine_hint: str | None = None,
        disable_thinking: bool = True,
        cache_store: str = "off",
        timeout_seconds: float = 120.0,
        provider: str | None = None,
    ) -> None:
        self.provider = infer_provider(endpoint, provider)
        self.endpoint = _normalize_provider_endpoint(endpoint, self.provider)
        self.model = model
        self.slot = slot
        self.api_key_env = _validate_api_key_env(api_key_env)
        self.engine_hint = engine_hint
        self.disable_thinking = disable_thinking
        self.cache_store = cache_store
        self.timeout_seconds = timeout_seconds
        self._schema_disabled = False

    def _unavailable_error(self, message: str, exc: Exception) -> WikiError:
        return WikiError(
            ErrorCode.MODEL_UNAVAILABLE,
            message,
            repair_hints={
                "slot": self.slot,
                "provider": self.provider,
                "endpoint": self.endpoint,
                "expected_model": self.model,
                "engine_hint": self.engine_hint or self.provider,
                "setup_command": "folio model detect --human",
            },
        )

    def _failed_error(self, message: str, *, stage: str, attempts: int, errors: list[str]) -> WikiError:
        return WikiError(
            ErrorCode.MODEL_FAILED,
            message,
            repair_hints={
                "slot": self.slot,
                "provider": self.provider,
                "model": self.model,
                "stage": stage,
                "attempts": attempts,
                "validation_errors": errors,
            },
        )

    def _post_json(self, url: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with _opener(url).open(req, timeout=self.timeout_seconds) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def _post_chat(self, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        if self.provider == "anthropic":
            return self._post_json(self.endpoint + "/messages", payload, headers)
        if self.provider == "gemini":
            encoded_model = urllib.parse.quote(self.model, safe="")
            return self._post_json(f"{self.endpoint}/models/{encoded_model}:generateContent", payload, headers)
        return self._post_json(self.endpoint + "/chat/completions", payload, headers)

    @staticmethod
    def _flatten_content(content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif isinstance(item, str):
                    parts.append(item)
            return "\n".join(parts)
        return str(content or "")

    def _build_provider_request(
        self,
        msgs: list[dict[str, Any]],
        *,
        api_key: str | None,
        temperature: float,
        max_tokens: int,
        json_schema: dict[str, Any] | None,
        use_schema: bool,
        effective_disable_thinking: bool,
        effective_cache_store: str,
    ) -> tuple[dict[str, Any], dict[str, str]]:
        headers = {"Content-Type": "application/json"}
        if self.provider == "anthropic":
            if api_key:
                headers["x-api-key"] = api_key
            headers["anthropic-version"] = ANTHROPIC_API_VERSION
            system_parts: list[str] = []
            anthropic_msgs: list[dict[str, Any]] = []
            for msg in msgs:
                role = str(msg.get("role") or "user")
                text = self._flatten_content(msg.get("content"))
                if role == "system":
                    if text.strip():
                        system_parts.append(text.strip())
                else:
                    mapped_role = "assistant" if role == "assistant" else "user"
                    anthropic_msgs.append({"role": mapped_role, "content": text})
            if not anthropic_msgs:
                anthropic_msgs = [{"role": "user", "content": ""}]
            payload: dict[str, Any] = {
                "model": self.model,
                "messages": anthropic_msgs,
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
            if system_parts:
                payload["system"] = "\n\n".join(system_parts)
            return payload, headers

        if self.provider == "gemini":
            if api_key:
                headers["x-goog-api-key"] = api_key
            system_parts = []
            contents: list[dict[str, Any]] = []
            for msg in msgs:
                role = str(msg.get("role") or "user")
                text = self._flatten_content(msg.get("content"))
                if role == "system":
                    if text.strip():
                        system_parts.append(text.strip())
                else:
                    gemini_role = "model" if role == "assistant" else "user"
                    contents.append({"role": gemini_role, "parts": [{"text": text}]})
            if not contents:
                contents = [{"role": "user", "parts": [{"text": ""}]}]
            gen_cfg: dict[str, Any] = {
                "temperature": temperature,
                "maxOutputTokens": max_tokens,
            }
            if json_schema is not None and use_schema:
                gen_cfg["responseMimeType"] = "application/json"
            payload = {
                "contents": contents,
                "generationConfig": gen_cfg,
            }
            if system_parts:
                payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
            return payload, headers

        # Default: OpenAI-compatible (local oMLX/Ollama or cloud OpenAI/DeepSeek/OpenRouter).
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        loopback = is_loopback_url(self.endpoint)
        if loopback and effective_cache_store == "off":
            headers["X-oMLX-Cache-Store"] = "off"
        payload = {
            "model": self.model,
            "messages": msgs,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if loopback and effective_disable_thinking:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        if use_schema and json_schema is not None:
            schema_body = (
                json_schema
                if "name" in json_schema and "schema" in json_schema
                else {"name": json_schema.get("title", "structured_response"), "strict": True, "schema": json_schema}
            )
            payload["response_format"] = {"type": "json_schema", "json_schema": schema_body}
        return payload, headers

    def _extract_response_text(self, raw: Any) -> str:
        if not isinstance(raw, dict):
            return ""
        if self.provider == "anthropic":
            blocks = raw.get("content")
            if isinstance(blocks, list):
                return "".join(
                    block.get("text", "")
                    for block in blocks
                    if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
                )
            return ""
        if self.provider == "gemini":
            candidates = raw.get("candidates")
            if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict):
                content = candidates[0].get("content")
                parts = content.get("parts") if isinstance(content, dict) else None
                if isinstance(parts, list):
                    return "".join(
                        part.get("text", "")
                        for part in parts
                        if isinstance(part, dict) and isinstance(part.get("text"), str)
                    )
            return ""
        choices = raw.get("choices")
        first_choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        message = first_choice.get("message") if isinstance(first_choice.get("message"), dict) else {}
        raw_content = message.get("content")
        return raw_content if isinstance(raw_content, str) else ""

    def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        json_schema: dict[str, Any] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 1024,
        cache_store: str | None = None,
        disable_thinking: bool | None = None,
        stage: str = "chat",
        validator: Callable[[dict[str, Any]], list[str] | None] | None = None,
        max_repairs: int = 2,
        privacy_scope: str = "public",
        check_payload: Callable[[Any], None] | None = None,
    ) -> Any:
        assert_endpoint_allowed(self.endpoint, privacy_scope=privacy_scope, target=self.slot, stage="model_chat")
        api_key = os.environ.get(self.api_key_env) if self.api_key_env else None
        if self.api_key_env and not api_key and not is_loopback_url(self.endpoint):
            raise WikiError(
                ErrorCode.MODEL_UNAVAILABLE,
                f"Environment variable '{self.api_key_env}' is not set for slot '{self.slot}'.",
                repair_hints={
                    "slot": self.slot,
                    "provider": self.provider,
                    "api_key_env": self.api_key_env,
                    "action": f"export {self.api_key_env}=<your-api-key>",
                },
            )
        effective_cache_store = self.cache_store if cache_store is None else cache_store

        def post_checked(payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
            if check_payload:
                check_payload(payload)
            return self._post_chat(payload, headers)

        base_messages = list(messages)
        if json_schema and (self._schema_disabled or self.provider in {"anthropic", "gemini"}):
            base_messages = _append_schema_hint(base_messages, json_schema)
        msgs = list(base_messages)
        effective_disable_thinking = self.disable_thinking if disable_thinking is None else disable_thinking
        errors: list[str] = []
        attempts = 0

        for attempt in range(max_repairs + 1):
            attempts = attempt + 1
            use_schema = bool(json_schema and not self._schema_disabled)
            temp = temperature if attempt == 0 else (0.1 if attempt == 1 else 0.0)
            payload, headers = self._build_provider_request(
                msgs,
                api_key=api_key,
                temperature=temp,
                max_tokens=max_tokens,
                json_schema=json_schema,
                use_schema=use_schema,
                effective_disable_thinking=effective_disable_thinking,
                effective_cache_store=effective_cache_store,
            )

            try:
                raw = post_checked(payload, headers)
            except urllib.error.HTTPError as exc:
                code = exc.code
                exc.close()
                if use_schema and json_schema is not None and code in (400, 422) and self.provider != "anthropic":
                    self._schema_disabled = True
                    if self.provider == "openai_compatible":
                        msgs = _append_schema_hint(msgs, json_schema)
                    payload, headers = self._build_provider_request(
                        msgs,
                        api_key=api_key,
                        temperature=temp,
                        max_tokens=max_tokens,
                        json_schema=json_schema,
                        use_schema=False,
                        effective_disable_thinking=effective_disable_thinking,
                        effective_cache_store=effective_cache_store,
                    )
                    try:
                        raw = post_checked(payload, headers)
                    except urllib.error.HTTPError as retry_exc:
                        retry_code = retry_exc.code
                        retry_exc.close()
                        if retry_code in (401, 403, 404):
                            raise self._unavailable_error("Configured model endpoint is unavailable.", retry_exc) from retry_exc
                        raise self._failed_error(
                            f"Model endpoint returned HTTP {retry_code}.",
                            stage=stage,
                            attempts=attempts,
                            errors=[f"HTTP {retry_code}"],
                        ) from retry_exc
                    except (OSError, urllib.error.URLError, TimeoutError) as retry_exc:
                        raise self._unavailable_error("Could not reach configured model endpoint.", retry_exc) from retry_exc
                elif code in (401, 403, 404):
                    raise self._unavailable_error("Configured model endpoint is unavailable.", exc) from exc
                else:
                    raise self._failed_error(
                        f"Model endpoint returned HTTP {code}.",
                        stage=stage,
                        attempts=attempts,
                        errors=[f"HTTP {code}"],
                    ) from exc
            except (OSError, urllib.error.URLError, TimeoutError) as exc:
                raise self._unavailable_error("Could not reach configured model endpoint.", exc) from exc

            text = self._extract_response_text(raw)
            cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE).strip()

            if not json_schema and validator is None:
                return cleaned

            try:
                parsed = _extract_json_object(text)
                if not isinstance(parsed, dict):
                    errors = ["Expected a JSON object response."]
                else:
                    errors = list(validator(parsed) or []) if validator else []
                    if not errors:
                        return parsed
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                errors = [str(exc)]

            if attempt < max_repairs:
                msgs.append(
                    {
                        "role": "user",
                        "content": "Repair the JSON object response. Validation errors: " + "; ".join(errors),
                    }
                )

        raise self._failed_error(
            "Model response did not pass JSON validation.",
            stage=stage,
            attempts=attempts,
            errors=errors,
        )


def inspect_omlx_install(home_dir: Path | str | None = None) -> dict[str, Any]:
    """Check whether oMLX CLI shim or macOS app bundle is installed (strictly read-only)."""
    home = Path(home_dir) if home_dir is not None else Path.home()
    shim = home / ".omlx" / "bin" / "omlx"
    cli = str(shim) if shim.is_file() else shutil.which("omlx")
    app_exists = Path("/Applications/oMLX.app").exists()
    installed = bool(cli or app_exists)
    return {
        "installed": installed,
        "cli_path": cli,
        "app_bundle_exists": app_exists,
        "start_command": "omlx start" if cli else None,
    }


def _parse_size_gb(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return round(float(value) / (1024**3), 2)
    match = SIZE_RE.fullmatch(str(value))
    if not match:
        return None
    number = float(match.group(1))
    unit = (match.group(2) or "GB").upper()
    factors = {
        "B": 1 / (1024**3),
        "K": 1 / (1024**2),
        "KB": 1 / (1024**2),
        "M": 1 / 1024,
        "MB": 1 / 1024,
        "G": 1.0,
        "GB": 1.0,
        "T": 1024.0,
        "TB": 1024.0,
    }
    return round(number * factors[unit], 2)


def read_omlx_settings_hint(home_dir: Path | str | None = None) -> dict[str, Any]:
    """Read strictly non-secret fields from `~/.omlx/settings.json` and cache usage."""
    root = (Path(home_dir) if home_dir is not None else Path.home()) / ".omlx"
    result: dict[str, Any] = {
        "host": None,
        "port": None,
        "ssd_cache_max_gb": None,
        "cache_dir": None,
        "cache_size_gb": None,
    }
    settings_path = root / "settings.json"
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            server = data.get("server") if isinstance(data.get("server"), dict) else {}
            cache = data.get("cache") if isinstance(data.get("cache"), dict) else {}
            # Deliberately ignore `auth` / `api_key` / `sub_keys` to preserve zero-secret hygiene.
            raw_max = cache.get("ssd_cache_max_size")
            if raw_max is None:
                raw_max = cache.get("paged_ssd_cache_max_size")
            result.update(
                host=server.get("host") if isinstance(server.get("host"), str) else None,
                port=server.get("port") if isinstance(server.get("port"), int) and not isinstance(server.get("port"), bool) else None,
                ssd_cache_max_gb=_parse_size_gb(raw_max),
                cache_dir=cache.get("paged_ssd_cache_dir") if isinstance(cache.get("paged_ssd_cache_dir"), str) else None,
            )
    except (OSError, ValueError, TypeError):
        pass

    cache_path = Path(result["cache_dir"]).expanduser() if result["cache_dir"] else (root / "cache")
    try:
        if cache_path.is_dir():
            total = 0
            for index, entry in enumerate(cache_path.rglob("*")):
                if index >= 10000:
                    break
                try:
                    if entry.is_file():
                        total += entry.stat().st_size
                except OSError:
                    pass
            result["cache_size_gb"] = round(total / (1024**3), 2)
    except OSError:
        pass
    return result


def _context_tokens_for_ram(profile: HardwareProfile, fallback: int) -> int:
    if profile.accelerator == "apple_silicon":
        if profile.total_ram_gb >= 32:
            return 32768
        if profile.total_ram_gb >= 24:
            return 16384
        if profile.total_ram_gb >= 16:
            return 8192
        return 4096
    return fallback


def _classify_model_entry(item: dict[str, Any], status_map: dict[str, dict[str, Any]]) -> dict[str, Any]:
    mid = str(item.get("id") or item.get("name") or "")
    status_info = status_map.get(mid, {})
    raw_type = str(item.get("model_type") or status_info.get("model_type") or "").lower()
    low = mid.lower()
    engine = "omlx" if item.get("owned_by") == "omlx" else ("ollama" if "digest" in item and "name" in item else None)
    if raw_type == "audio_stt" or "asr" in low or "whisper" in low:
        slots = ["asr"]
    elif raw_type == "vlm" or any(token in low for token in ("qwen3.5", "qwen3.6", "qwen3.8", "qwen4", "gemma-4", "gemma4", "-vl", "_vl")):
        slots = ["vlm_local", "llm_local"]
    elif raw_type == "llm" or (raw_type == "" and mid):
        slots = ["llm_local"]
    else:
        slots = []
    entry: dict[str, Any] = {"id": mid, "engine": engine, "model_type": raw_type, "slots": slots}
    if "max_context_window" in status_info:
        entry["max_context_window"] = status_info["max_context_window"]
    if "loaded" in status_info:
        entry["loaded"] = bool(status_info["loaded"])
    elif "status" in status_info:
        entry["loaded"] = status_info["status"] == "loaded"
    return entry


def _model_rank_key(model: dict[str, Any], prefer_ram_gb: float) -> tuple[int, int, int, str]:
    mid = str(model.get("id") or "").lower()
    loaded = 1 if model.get("loaded") else 0
    size_match = re.search(r"(\d+(?:\.\d+)?)b\b", mid)
    billions = float(size_match.group(1)) if size_match else 0.0
    if prefer_ram_gb >= 16:
        size_pref = 2 if 7.0 <= billions <= 14.0 else (1 if billions > 14.0 and prefer_ram_gb >= 32 else 0)
    else:
        size_pref = 2 if 0 < billions <= 5.0 else 0
    return (loaded, size_pref, int(billions * 10), mid)


def _runtime_warnings(profile: HardwareProfile, rec: dict[str, Any], hint: dict[str, Any]) -> list[str]:
    warnings = list(rec["warnings"])
    if profile.free_disk_gb < 15.0:
        warnings.append(f"Free disk space ({profile.free_disk_gb:.1f} GB) is below the 15 GB safety floor.")
    if hint["ssd_cache_max_gb"] is not None and (
        hint["ssd_cache_max_gb"] > profile.free_disk_gb
        or (profile.free_disk_gb < 25.0 and hint["ssd_cache_max_gb"] > 4.0)
    ):
        warnings.append(
            f"oMLX SSD cache limit ({hint['ssd_cache_max_gb']:.1f} GB) exceeds safe free disk budget ({profile.free_disk_gb:.1f} GB)."
        )
    return warnings


def detect_local_models(
    *,
    vault: Vault | None = None,
    apply: bool = False,
    prefer: str = "bilingual",
    home_dir: Path | str | None = None,
    probe_ports: list[int] | None = None,
    extra_endpoints: list[str] | None = None,
    hardware_override: HardwareProfile | None = None,
    probe_timeout: float = 2.0,
) -> dict[str, Any]:
    """Detect local OpenAI-compatible / oMLX / Ollama servers (strictly read-only unless `apply=True`)."""
    if prefer == "balanced":
        prefer = "bilingual"
    if prefer not in {"bilingual", "strict-json"}:
        raise WikiError(ErrorCode.INVALID_INPUT, "Invalid model preference. Use balanced, bilingual, or strict-json.")

    profile = hardware_override or probe_hardware()
    rec = recommend_tier(profile)
    hint = read_omlx_settings_hint(home_dir)
    install = inspect_omlx_install(home_dir)
    warnings = _runtime_warnings(profile, rec, hint)

    candidates: list[str] = []
    if hint.get("port"):
        host = hint.get("host") or "127.0.0.1"
        first_host = [h.strip() for h in host.split(",") if h.strip()][0] if host else "127.0.0.1"
        connect_host = "127.0.0.1" if first_host in {"0.0.0.0", "::"} else first_host
        candidates.append(f"http://{connect_host}:{hint['port']}")
    for ep in extra_endpoints or []:
        candidates.append(_base_server_url(ep))
    ports = [8000, 8080, 11434, 1234] if probe_ports is None else list(probe_ports)
    candidates.extend(f"http://127.0.0.1:{p}" for p in ports)

    servers: list[dict[str, Any]] = []
    seen: set[str] = set()
    for base in candidates:
        base = _base_server_url(base)
        if base in seen or not is_loopback_url(base):
            continue
        seen.add(base)

        health: dict[str, Any] | None = None
        health_ok = False
        try:
            code, payload = _request_json(base + "/health", probe_timeout)
            if code == 200 and isinstance(payload, dict):
                health = payload
                health_ok = True
        except Exception:
            pass

        models_payload: dict[str, Any] | None = None
        auth_required = False
        models_ok = False
        try:
            code, payload = _request_json(base + "/v1/models", probe_timeout)
            if code == 200 and isinstance(payload, dict):
                models_payload = payload
                models_ok = True
            elif code == 401:
                auth_required = True
        except Exception:
            pass

        if not models_ok and not auth_required:
            try:
                code, payload = _request_json(base + "/api/tags", probe_timeout)
                if code == 200 and isinstance(payload, dict):
                    models_payload = payload
                    models_ok = True
            except Exception:
                pass

        if not (health_ok or models_ok or auth_required):
            continue

        entries = (models_payload or {}).get("data")
        if not isinstance(entries, list):
            entries = (models_payload or {}).get("models")
        if not isinstance(entries, list):
            entries = []

        is_omlx = any(isinstance(item, dict) and item.get("owned_by") == "omlx" for item in entries) or (
            isinstance(health, dict) and "engine_pool" in health
        )
        status_map: dict[str, dict[str, Any]] = {}
        if is_omlx and models_ok and not auth_required:
            try:
                code, status_payload = _request_json(base + "/v1/models/status", probe_timeout)
                if code == 200 and isinstance(status_payload, dict):
                    for row in status_payload.get("models") or []:
                        if isinstance(row, dict) and row.get("id"):
                            status_map[str(row["id"])] = row
            except Exception:
                pass

        server_models = [
            _classify_model_entry(item, status_map)
            for item in entries
            if isinstance(item, dict) and (item.get("id") or item.get("name"))
        ]
        server_engine = "omlx" if is_omlx else ("ollama" if any(m.get("engine") == "ollama" for m in server_models) else "openai_compatible")
        servers.append(
            {
                "endpoint": base,
                "engine": server_engine,
                "reachable": True,
                "auth_required": auth_required,
                "health": health,
                "models": server_models,
            }
        )
        if auth_required:
            warnings.append(f"Authentication required at {base}; configure --api-key-env instead of plaintext keys.")

    omlx_running = any(srv["engine"] == "omlx" for srv in servers)
    if install["installed"] and not omlx_running:
        warnings.append("oMLX is installed but not running. Run: omlx start")

    tier_preset = rec["preset"]
    context_tokens = int(tier_preset.get("max_context_tokens", 8192))
    slots: dict[str, dict[str, Any] | None] = {"llm_local": None, "vlm_local": None, "asr": None}
    slot_candidates: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {
        "llm_local": [],
        "vlm_local": [],
        "asr": [],
    }
    for srv in servers:
        for model in srv["models"]:
            for slot in model["slots"]:
                if slot in slot_candidates:
                    slot_candidates[slot].append((srv, model))

    has_existing_models = any(slot_candidates.values())
    if has_existing_models:
        context_tokens = max(context_tokens, _context_tokens_for_ram(profile, context_tokens))

    for slot in ("llm_local", "vlm_local", "asr"):
        if slot_candidates[slot]:
            srv, chosen = max(
                slot_candidates[slot],
                key=lambda pair: _model_rank_key(pair[1], profile.total_ram_gb),
            )
            endpoint_url = _asr_endpoint_url(srv["endpoint"]) if slot == "asr" else _api_v1_url(srv["endpoint"])
            slot_cfg: dict[str, Any] = {
                "provider": "openai_compatible",
                "engine_hint": chosen.get("engine") or srv.get("engine") or "openai_compatible",
                "endpoint": endpoint_url,
                "model": chosen["id"],
                "api_key_env": None,
            }
            if slot != "asr":
                slot_cfg["max_context_tokens"] = context_tokens
                slot_cfg["disable_thinking"] = True
            slots[slot] = slot_cfg

    default_base = f"http://127.0.0.1:{hint['port']}" if hint.get("port") else "http://127.0.0.1:8000"
    preset_keys = {"llm_local": "recommended_chat", "vlm_local": "recommended_vision", "asr": "recommended_asr"}
    for slot, preset_key in preset_keys.items():
        if slots[slot] is None:
            model_id = (tier_preset.get(preset_key) or {}).get(prefer)
            if model_id:
                slot_cfg = {
                    "provider": "openai_compatible",
                    "engine_hint": "omlx",
                    "endpoint": _asr_endpoint_url(default_base) if slot == "asr" else _api_v1_url(default_base),
                    "model": model_id,
                    "api_key_env": None,
                }
                if slot != "asr":
                    slot_cfg["max_context_tokens"] = context_tokens
                    slot_cfg["disable_thinking"] = True
                slots[slot] = slot_cfg

    applied = False
    if apply:
        if vault is None:
            raise WikiError(ErrorCode.INVALID_INPUT, "--apply requires an initialized Vault.")
        with vault.write_lock():
            config = read_vault_config(vault)
            models = config.setdefault("models", {})
            for slot, val in slots.items():
                if val is not None:
                    models[slot] = val
            save_vault_config(vault, config)
            applied = True

    return {
        "hardware": profile.to_dict(),
        "recommended_tier": rec,
        "omlx_install_hint": install,
        "omlx_settings_hint": hint,
        "detected_servers": servers,
        "recommended_slots": slots,
        "recommended_context_tokens": context_tokens,
        "warnings": warnings,
        "applied": applied,
    }


def setup_model_preset(
    vault: Vault,
    *,
    preset: str = "auto",
    prefer: str = "bilingual",
    endpoint: str | None = None,
    chat_model: str | None = None,
    vision_model: str | None = None,
    asr_model: str | None = None,
    api_key_env: str | None = None,
    home_dir: Path | str | None = None,
    hardware_override: HardwareProfile | None = None,
) -> dict[str, Any]:
    """Configure Vault model slots from a preset or external endpoint without downloading weights."""
    if prefer == "balanced":
        prefer = "bilingual"
    if prefer not in {"bilingual", "strict-json"}:
        raise WikiError(ErrorCode.INVALID_INPUT, "Invalid model preference. Use balanced, bilingual, or strict-json.")
    _validate_api_key_env(api_key_env)

    presets = load_model_presets()["tiers"]
    profile = hardware_override or probe_hardware()
    tier = recommend_tier(profile)["tier"] if preset == "auto" else ("cloud-assist" if preset == "external" else preset)
    if tier not in presets:
        raise WikiError(ErrorCode.INVALID_INPUT, f"Unknown model preset: {preset}")

    hint = read_omlx_settings_hint(home_dir)
    default_base = f"http://127.0.0.1:{hint['port']}" if hint.get("port") else "http://127.0.0.1:8000"
    chosen_base = endpoint or default_base
    engine_hint = "openai_compatible" if preset == "external" or not is_loopback_url(chosen_base) else "omlx"
    rec = presets[tier]

    models: dict[str, dict[str, Any]] = {}
    for slot, key, override in (
        ("llm_local", "recommended_chat", chat_model),
        ("vlm_local", "recommended_vision", vision_model),
        ("asr", "recommended_asr", asr_model),
    ):
        model_id = override or (rec.get(key) or {}).get(prefer)
        if not model_id:
            continue
        entry: dict[str, Any] = {
            "provider": "openai_compatible",
            "engine_hint": engine_hint,
            "endpoint": _asr_endpoint_url(chosen_base) if slot == "asr" else _api_v1_url(chosen_base),
            "model": model_id,
            "api_key_env": api_key_env,
        }
        if slot != "asr":
            entry["disable_thinking"] = bool(rec.get("disable_thinking", True))
            entry["max_context_tokens"] = int(rec.get("max_context_tokens", 8192))
        models[slot] = entry

    with vault.write_lock():
        config = read_vault_config(vault)
        config.setdefault("models", {}).update(models)
        save_vault_config(vault, config)

    return {
        "preset": preset if preset == "external" else tier,
        "resolved_tier": tier,
        "models": models,
        "setup_hints": [
            f"Weights are never downloaded automatically; ensure '{m['model']}' is available at {m['endpoint']}."
            for m in models.values()
        ],
    }


def configure_model_slot(
    vault: Vault,
    *,
    slot: str,
    endpoint: str | None = None,
    model: str | None = None,
    provider: str | None = None,
    api_key_env: str | None = None,
    max_context_tokens: int | None = None,
    disable_thinking: bool | None = None,
) -> dict[str, Any]:
    """Configure a single logical model slot in `.knowledge-wiki/config.json`."""
    canonical = SLOT_ALIASES.get(slot)
    if canonical is None:
        raise WikiError(ErrorCode.INVALID_INPUT, f"Unknown model slot: {slot}")
    _validate_api_key_env(api_key_env)
    if max_context_tokens is not None and max_context_tokens <= 0:
        raise WikiError(ErrorCode.INVALID_INPUT, "--max-context-tokens must be a positive integer.")

    with vault.write_lock():
        config = read_vault_config(vault)
        models = config.setdefault("models", {})
        entry = dict(models.get(canonical) or {})
        resolved_provider = infer_provider(endpoint or entry.get("endpoint"), provider or (None if endpoint else entry.get("provider")))
        if canonical == "asr" and resolved_provider != "openai_compatible":
            raise WikiError(ErrorCode.INVALID_INPUT, "ASR slot requires an openai_compatible endpoint.")
        entry["provider"] = resolved_provider
        effective_endpoint = endpoint or (DEFAULT_PROVIDER_ENDPOINTS.get(resolved_provider) if not entry.get("endpoint") else None)
        if effective_endpoint is not None:
            entry["endpoint"] = (
                _asr_endpoint_url(effective_endpoint)
                if canonical == "asr"
                else _normalize_provider_endpoint(effective_endpoint, resolved_provider)
            )
        if model is not None:
            entry["model"] = model
        if api_key_env is not None:
            entry["api_key_env"] = api_key_env
        if max_context_tokens is not None:
            entry["max_context_tokens"] = max_context_tokens
        if disable_thinking is not None:
            entry["disable_thinking"] = disable_thinking
        models[canonical] = entry
        save_vault_config(vault, config)
    return {"slot": canonical, "config": entry}


def get_model_status(
    vault: Vault,
    *,
    home_dir: Path | str | None = None,
    hardware_override: HardwareProfile | None = None,
    probe_timeout: float = 1.5,
) -> dict[str, Any]:
    """Read Vault model slot status and loopback reachability (strictly read-only)."""
    config = read_vault_config(vault)
    models = config.get("models") if isinstance(config.get("models"), dict) else {}

    asr_cfg = models.get("asr")
    if isinstance(asr_cfg, dict) and (asr_cfg.get("endpoint") or asr_cfg.get("model")):
        resolved_asr: dict[str, Any] | None = dict(asr_cfg)
        asr_source = "models.asr"
    elif isinstance(config.get("asr"), dict) and (config["asr"].get("endpoint") or config["asr"].get("model")):
        resolved_asr = dict(config["asr"])
        asr_source = "legacy.asr"
    else:
        resolved_asr = None
        asr_source = "unconfigured"

    slots: dict[str, dict[str, Any] | None] = {
        key: (dict(models[key]) if isinstance(models.get(key), dict) else None)
        for key in ("llm_local", "vlm_local", "llm_strong")
    }
    slots["asr"] = resolved_asr

    for entry in slots.values():
        if not isinstance(entry, dict) or not entry.get("endpoint"):
            continue
        endpoint = str(entry["endpoint"])
        if is_loopback_url(endpoint):
            base = _base_server_url(endpoint)
            reachable = False
            for path in ("/health", "/v1/models", "/api/tags"):
                try:
                    code, _ = _request_json(base + path, probe_timeout)
                    if code in (200, 401):
                        reachable = True
                        if code == 401:
                            entry["auth_required"] = True
                        break
                except Exception:
                    continue
            entry["reachable"] = reachable
        else:
            entry["reachable"] = None

    profile = hardware_override or probe_hardware()
    rec = recommend_tier(profile)
    hint = read_omlx_settings_hint(home_dir)
    install = inspect_omlx_install(home_dir)
    warnings = _runtime_warnings(profile, rec, hint)
    return {
        "vault_path": str(vault.root),
        "hardware": profile.to_dict(),
        "recommended_tier": rec,
        "omlx_install_hint": install,
        "omlx_settings_hint": hint,
        "slots": slots,
        "asr_resolution_source": asr_source,
        "warnings": warnings,
    }
