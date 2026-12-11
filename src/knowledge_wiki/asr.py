"""Pluggable ASR adapter contract and deterministic subtitle/transcript parsers."""

from __future__ import annotations

import contextlib
import inspect
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .errors import ErrorCode, WikiError
from .privacy import is_loopback_url

TRANSCRIPT_SCHEMA_VERSION = "1.0"
_DEFAULT_URLOPEN = urlopen


def _open_asr_request(req: Request, *, timeout: int):
    from .adapters.base import build_safe_http_opener

    return build_safe_http_opener(
        allow_private=True, bypass_proxy=is_loopback_url(req.full_url)
    ).open(req, timeout=timeout)


def probe_audio_duration(audio_path: Path, *, timeout_seconds: float = 15.0) -> float | None:
    if not shutil.which("ffprobe"):
        return None
    try:
        result = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path)], capture_output=True, text=True, timeout=timeout_seconds, check=False)
        value = float(result.stdout.strip())
        return value if result.returncode == 0 and value > 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def detect_silence_points(audio_path: Path, *, noise_db: str = "-32dB", min_silence_s: float = 0.35, timeout_seconds: float = 60.0) -> list[float]:
    if not shutil.which("ffmpeg"):
        return []
    try:
        result = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(audio_path), "-af", f"silencedetect=noise={noise_db}:d={min_silence_s}", "-f", "null", "-"], capture_output=True, text=True, timeout=timeout_seconds, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    output = result.stderr + result.stdout
    ends = re.findall(r"silence_end:\s*([\d.]+)(?:\s*\|\s*silence_duration:\s*([\d.]+))?", output)
    points = [float(end) - float(duration) / 2 if duration else float(end) for end, duration in ends]
    return sorted(point for point in points if point > 0)


def plan_pause_chunks(silences: list[float], duration: float, *, target_min: float = 30.0, target_max: float = 60.0, fallback_step: float = 45.0) -> list[tuple[float, float]]:
    if duration <= 0:
        return []
    if duration <= target_max:
        return [(0.0, round(duration, 3))]
    chunks = []
    start = 0.0
    pauses = sorted(float(point) for point in silences if point > 0)
    while start < duration:
        if duration - start <= target_max:
            chunks.append((round(start, 3), round(duration, 3)))
            break
        candidates = [point for point in pauses if start + target_min <= point <= start + target_max and point < duration]
        end = min(candidates, key=lambda point: abs(point - (start + fallback_step))) if candidates else min(duration, start + fallback_step)
        if end <= start:
            end = min(duration, start + fallback_step)
        chunks.append((round(start, 3), round(end, 3)))
        start = end
    return chunks


def build_asr_glossary_prompt(vault: Any, *, max_chars: int = 600) -> str | None:
    if max_chars <= len("Glossary terms: "):
        return None
    from .vault import extract_glossary_terms, read_glossary
    try:
        glossary = read_glossary(vault) if hasattr(vault, "state_dir") else {}
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    terms = extract_glossary_terms(glossary)
    prefix = "Glossary terms: "
    selected = []
    for term in terms:
        candidate = prefix + ", ".join([*selected, term])
        if len(candidate) > max_chars: break
        selected.append(term)
    return prefix + ", ".join(selected) if selected else None


def format_timestamp(seconds: float) -> str:
    """Format non-negative seconds as HH:MM:SS."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def parse_timestamp(raw: str) -> float:
    """Parse VTT/SRT timestamp string (HH:MM:SS.mmm or MM:SS.mmm) into seconds."""
    cleaned = raw.strip().replace(",", ".")
    parts = cleaned.split(":")
    if len(parts) == 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    if len(parts) == 2:
        return int(parts[0]) * 60 + float(parts[1])
    raise ValueError(f"Unsupported timestamp format: {raw}")


@dataclass(frozen=True)
class TranscriptSegment:
    """Normalized timestamped speech segment."""

    id: int
    start: float
    end: float
    text: str
    speaker: str | None = None
    confidence: float | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "start": round(self.start, 3),
            "end": round(self.end, 3),
            "text": self.text,
        }
        if self.speaker:
            payload["speaker"] = self.speaker
        if self.confidence is not None:
            payload["confidence"] = round(self.confidence, 4)
        return payload


@dataclass(frozen=True)
class TranscriptDocument:
    """Canonical transcript payload shared across all ASR and subtitle backends."""

    backend: str
    model: str
    language: str
    segments: list[TranscriptSegment]
    duration_seconds: float | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def coverage_end_seconds(self) -> float:
        if not self.segments:
            return 0.0
        return max(seg.end for seg in self.segments)

    def computed_warnings(self) -> list[str]:
        warnings = list(self.warnings)
        if not self.segments:
            warnings.append("Transcript contains zero segments.")
        elif self.duration_seconds and self.duration_seconds > 0:
            ratio = self.coverage_end_seconds / self.duration_seconds
            if ratio < 0.95:
                warnings.append(
                    f"Transcript coverage ends early ({self.coverage_end_seconds:.1f}s / {self.duration_seconds:.1f}s, {ratio:.1%})."
                )
        return warnings

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": TRANSCRIPT_SCHEMA_VERSION,
            "backend": self.backend,
            "model": self.model,
            "language": self.language,
            "segment_count": len(self.segments),
            "coverage_end_seconds": round(self.coverage_end_seconds, 3),
            "segments": [seg.to_dict() for seg in self.segments],
            "warnings": self.computed_warnings(),
        }
        if self.duration_seconds is not None:
            payload["duration_seconds"] = round(self.duration_seconds, 3)
        return payload


def render_transcript_evidence_md(
    *,
    title: str,
    source_id: str,
    canonical_url: str,
    transcript: TranscriptDocument,
    extra_meta: dict[str, Any] | None = None,
) -> str:
    """Render a deterministic, line- and timestamp-addressable evidence.md from a transcript."""
    meta_lines = [
        "---",
        f"source_id: {source_id}",
        "kind: transcript",
        f"title: {json.dumps(title, ensure_ascii=False)}",
        f"canonical_url: {json.dumps(canonical_url, ensure_ascii=False)}",
        f"language: {json.dumps(transcript.language, ensure_ascii=False)}",
        f"asr_backend: {json.dumps(transcript.backend, ensure_ascii=False)}",
        f"asr_model: {json.dumps(transcript.model, ensure_ascii=False)}",
    ]
    if extra_meta:
        for key in sorted(extra_meta):
            val = extra_meta[key]
            if val is not None and val != "":
                meta_lines.append(f"{key}: {json.dumps(val, ensure_ascii=False)}")
    meta_lines.append("---")

    body_lines = [
        "",
        f"# {title}",
        "",
        "## Transcript",
        "",
    ]
    for seg in transcript.segments:
        start_ts = format_timestamp(seg.start)
        end_ts = format_timestamp(seg.end)
        speaker_part = f" [{seg.speaker}]" if seg.speaker else ""
        text_line = " ".join(seg.text.split())
        body_lines.append(f"[SEG-{seg.id:04d}] [{start_ts} - {end_ts}]{speaker_part} {text_line}")
    body_lines.append("")
    return "\n".join(meta_lines + body_lines)


_CUE_TIME_RE = re.compile(
    r"(?P<start>(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{1,3})\s*-->\s*(?P<end>(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{1,3})"
)
_TAG_RE = re.compile(r"<[^>]+>")


def parse_vtt_or_srt(
    content: str,
    *,
    backend: str = "subtitles",
    language: str = "unknown",
    duration_seconds: float | None = None,
) -> TranscriptDocument:
    """Parse WebVTT or SRT subtitle text into normalized TranscriptDocument."""
    segments: list[TranscriptSegment] = []
    lines = content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    idx = 0
    seg_id = 1
    while idx < len(lines):
        line = lines[idx].strip()
        match = _CUE_TIME_RE.search(line)
        if not match:
            idx += 1
            continue
        start = parse_timestamp(match.group("start"))
        end = parse_timestamp(match.group("end"))
        idx += 1
        cue_lines: list[str] = []
        while idx < len(lines) and lines[idx].strip() != "":
            cleaned = _TAG_RE.sub("", lines[idx]).strip()
            if cleaned:
                cue_lines.append(cleaned)
            idx += 1
        text = " ".join(cue_lines).strip()
        if text:
            speaker: str | None = None
            speaker_match = re.match(r"^\[?(S\d{1,2}|Speaker\s+\d+)\]?:\s*(.+)$", text)
            if speaker_match:
                speaker = speaker_match.group(1)
                text = speaker_match.group(2).strip()
            segments.append(TranscriptSegment(id=seg_id, start=start, end=end, text=text, speaker=speaker))
            seg_id += 1
        idx += 1
    return TranscriptDocument(
        backend=backend,
        model="captions",
        language=language,
        segments=segments,
        duration_seconds=duration_seconds,
    )


def parse_json3(
    content: str,
    *,
    language: str = "unknown",
    duration_seconds: float | None = None,
) -> TranscriptDocument:
    """Parse YouTube JSON3 captions into normalized TranscriptDocument."""
    data = json.loads(content)
    events = data.get("events", [])
    segments: list[TranscriptSegment] = []
    seg_id = 1
    for event in events:
        segs = event.get("segs")
        if not segs:
            continue
        text = "".join(item.get("utf8", "") for item in segs).replace("\n", " ").strip()
        if not text:
            continue
        start_ms = float(event.get("tStartMs", 0))
        dur_ms = float(event.get("dDurationMs", 0))
        start = start_ms / 1000.0
        end = (start_ms + dur_ms) / 1000.0 if dur_ms > 0 else start
        segments.append(TranscriptSegment(id=seg_id, start=start, end=end, text=text))
        seg_id += 1
    return TranscriptDocument(
        backend="subtitles-json3",
        model="captions",
        language=language,
        segments=segments,
        duration_seconds=duration_seconds,
    )


def parse_transcript_json(content: str) -> TranscriptDocument:
    """Parse canonical transcript.json or generic segment list JSON."""
    data = json.loads(content)
    raw_segments = data.get("segments", []) if isinstance(data, dict) else data
    segments: list[TranscriptSegment] = []
    for pos, item in enumerate(raw_segments, start=1):
        text = str(item.get("text", "")).strip()
        if not text:
            continue
        segments.append(
            TranscriptSegment(
                id=int(item.get("id", pos)),
                start=float(item.get("start", 0.0)),
                end=float(item.get("end", item.get("start", 0.0))),
                text=text,
                speaker=item.get("speaker"),
                confidence=item.get("confidence"),
            )
        )
    if isinstance(data, dict):
        return TranscriptDocument(
            backend=str(data.get("backend", "imported-json")),
            model=str(data.get("model", "unknown")),
            language=str(data.get("language", "unknown")),
            segments=segments,
            duration_seconds=data.get("duration_seconds"),
            warnings=list(data.get("warnings", [])),
        )
    return TranscriptDocument(
        backend="imported-json",
        model="unknown",
        language="unknown",
        segments=segments,
    )


class ASRAdapter(Protocol):
    """Unified interface for local ASR engines (Qwen3-ASR, SenseVoice-Small, Whisper, MTD)."""

    name: str

    def transcribe(
        self,
        audio_path: Path,
        *,
        language: str = "auto",
        duration_seconds: float | None = None,
    ) -> TranscriptDocument:
        """Transcribe local audio into canonical TranscriptDocument."""


def transcribe_audio(
    adapter: ASRAdapter, audio_path: Path, *, language: str, duration_seconds: float | None,
    progress_fn: Callable[[str], None] | None,
) -> TranscriptDocument:
    options: dict[str, Any] = {"language": language, "duration_seconds": duration_seconds}
    if progress_fn is not None:
        try:
            parameters = inspect.signature(adapter.transcribe).parameters
        except (TypeError, ValueError):
            parameters = {}
        if any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            or (name == "progress_fn" and parameter.kind in
                (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY))
            for name, parameter in parameters.items()
        ):
            options["progress_fn"] = progress_fn
    return adapter.transcribe(audio_path, **options)


def _echoes_asr_prompt(segments: list[TranscriptSegment], prompt: str | None) -> bool:
    if not prompt:
        return False

    def normalize(text: str) -> str:
        return " ".join(text.split()).rstrip(".!?。！？").rstrip()

    expected = normalize(prompt)
    return bool(expected) and (
        any(normalize(segment.text) == expected for segment in segments)
        or normalize(" ".join(segment.text for segment in segments)) == expected
    )


def _read_completed_asr_chunks(
    checkpoint: Path, identity: str, chunks: list[tuple[float, float]], *, prompt: str | None,
) -> tuple[list[tuple[str, list[TranscriptSegment]]], bool]:
    try:
        payload = json.loads(checkpoint.read_text(encoding="utf-8"))
        if payload["identity"] != identity:
            return [], False
        records = payload["completed"]
        if not isinstance(records, list) or len(records) > len(chunks):
            return [], False
        completed = []
        for record, (start, end) in zip(records, chunks, strict=False):
            language, segments = record["language"], record["segments"]
            if not isinstance(language, str) or not isinstance(segments, list):
                return [], False
            parsed = [TranscriptSegment(**segment) for segment in segments]
            for segment in parsed:
                if (not isinstance(segment.text, str) or not segment.text.strip()
                        or not math.isfinite(segment.start) or not math.isfinite(segment.end)
                        or not 0 <= segment.start <= segment.end <= end - start):
                    return [], False
            if _echoes_asr_prompt(parsed, prompt):
                return completed, True
            completed.append((language, parsed))
        return completed, False
    except (FileNotFoundError, KeyError, TypeError, ValueError, OverflowError):
        return [], False


DEFAULT_ASR_ENDPOINT = "http://127.0.0.1:8000/v1/audio/transcriptions"
DEFAULT_QWEN_ASR_MODEL = "mlx-community/Qwen3-ASR-1.7B-8bit"
DEFAULT_WHISPER_ASR_MODEL = "mlx-community/whisper-large-v3-turbo"


def _normalize_asr_endpoint(endpoint: str) -> str:
    """Complete a base OpenAI-compatible endpoint with the transcription path."""
    cleaned = endpoint.strip().rstrip("/")
    parsed = urlsplit(cleaned)
    if parsed.path in {"", "/"}:
        return f"{cleaned}/v1/audio/transcriptions"
    if parsed.path.rstrip("/") == "/v1":
        return f"{cleaned}/audio/transcriptions"
    return cleaned


def read_vault_asr_config(vault: Any) -> dict[str, Any] | None:
    """Read optional `asr` configuration from the Vault's `.knowledge-wiki/config.json` (read-only)."""
    from .vault import read_vault_config

    try:
        if hasattr(vault, "checked_path"):
            data = read_vault_config(vault)
        else:
            cfg_path = getattr(vault, "config_path", None)
            if not isinstance(cfg_path, Path) or not cfg_path.is_file():
                return None
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (WikiError, OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    models = data.get("models")
    model_asr = models.get("asr") if isinstance(models, dict) else None
    if isinstance(model_asr, dict) and isinstance(model_asr.get("endpoint"), str) and model_asr["endpoint"].strip():
        result = dict(model_asr)
        result["endpoint"] = _normalize_asr_endpoint(model_asr["endpoint"])
        result["backend"] = model_asr.get("backend") or "openai-compatible"
        result["engine"] = model_asr.get("engine") or model_asr.get("provider") or "openai-compatible"
        return result
    asr_cfg = data.get("asr")
    if isinstance(asr_cfg, dict) and isinstance(asr_cfg.get("endpoint"), str) and asr_cfg["endpoint"].strip():
        return asr_cfg
    return None


def write_vault_asr_config(vault: Any, asr_cfg: dict[str, Any] | None) -> dict[str, Any] | None:
    """Persist or clear the Vault's `asr` configuration atomically under write_lock."""
    from .vault import read_vault_config, save_vault_config

    with vault.write_lock():
        data = read_vault_config(vault)
        if asr_cfg is None:
            data.pop("asr", None)
        else:
            data["asr"] = asr_cfg
        models = data.get("models")
        if isinstance(models, dict) and "asr" in models:
            models.pop("asr", None)
        save_vault_config(vault, data)
    return asr_cfg


class OpenAIHttpASRAdapter:
    """HTTP client adapter for OpenAI-compatible transcription endpoints.

    Works with Knowledge Wiki's managed local ASR server (`folio asr start` running
    Qwen3-ASR via mlx-audio or Whisper via mlx-whisper / faster-whisper), any self-hosted
    local server (vLLM, whisper.cpp, SenseVoice), or any cloud OpenAI-compatible endpoint.
    """

    def __init__(
        self, *, name: str = "openai-compatible", endpoint: str = DEFAULT_ASR_ENDPOINT,
        model: str = DEFAULT_QWEN_ASR_MODEL, api_key_env: str | None = None,
        timeout_seconds: int = 1800, auto_start_hook: Callable[[], None] | None = None,
        prompt: str | None = None, vault: Any = None, chunk_threshold_seconds: float = 60.0,
        use_compute_lock: bool = False, compute_lock_timeout: float = 300.0,
        compute_lock_path: Path | None = None,
    ) -> None:
        endpoint = endpoint.strip()
        try:
            parsed_endpoint = urlsplit(endpoint)
            endpoint_hostname = parsed_endpoint.hostname
        except ValueError as exc:
            raise WikiError(ErrorCode.INVALID_INPUT, "ASR endpoint must be an HTTP or HTTPS URL with a hostname.") from exc
        if parsed_endpoint.scheme.lower() not in {"http", "https"} or not endpoint_hostname:
            raise WikiError(ErrorCode.INVALID_INPUT, "ASR endpoint must be an HTTP or HTTPS URL with a hostname.")
        self.name, self.endpoint, self.model = name, endpoint, model
        self.api_key_env = api_key_env
        self.timeout_seconds = timeout_seconds
        self._auto_start_hook = auto_start_hook
        self.prompt, self.vault = prompt, vault
        self.chunk_threshold_seconds, self.use_compute_lock = chunk_threshold_seconds, use_compute_lock
        self.compute_lock_timeout, self.compute_lock_path = compute_lock_timeout, compute_lock_path
        self._retries = 0

    def _post_audio(self, body: bytes, boundary: str) -> str:
        headers: dict[str, str] = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
        if self.api_key_env:
            token = os.environ.get(self.api_key_env, "").strip()
            if not token:
                raise WikiError(ErrorCode.ASR_UNAVAILABLE, f"ASR API key environment variable `{self.api_key_env}` is not set.", stage="asr", repair_hints={"api_key_env": self.api_key_env})
            headers["Authorization"] = f"Bearer {token}"
        req = Request(self.endpoint, data=body, headers=headers, method="POST")
        with _open_asr_request(req, timeout=self.timeout_seconds) as resp:
            return resp.read().decode("utf-8", errors="replace")

    def _transcribe_single_file(
        self, audio_path: Path, *, language: str, duration_seconds: float | None,
        cached_echo: bool = False,
    ) -> TranscriptDocument:
        if not cached_echo:
            doc = self._request_transcript(
                audio_path, language=language, duration_seconds=duration_seconds, prompt=self.prompt,
            )
            if not _echoes_asr_prompt(doc.segments, self.prompt):
                return doc

        self._retries += 1
        doc = self._request_transcript(
            audio_path, language=language, duration_seconds=duration_seconds, prompt=None, allow_auto_start=False,
        )
        if _echoes_asr_prompt(doc.segments, self.prompt) or not any(
            char.isalnum() for segment in doc.segments for char in segment.text
        ):
            raise WikiError(
                ErrorCode.ASR_FAILED,
                "ASR echoed its prompt and the retry produced no usable transcript.",
                stage="asr",
            )
        return doc

    def _request_transcript(
        self, audio_path: Path, *, language: str, duration_seconds: float | None,
        prompt: str | None, allow_auto_start: bool = True,
    ) -> TranscriptDocument:
        boundary = "----KnowledgeWikiASRBoundary7MA4YWxkTrZu0gW"
        parts: list[bytes] = []
        def add_field(name: str, value: str) -> None:
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode())
        add_field("model", self.model); add_field("response_format", "verbose_json")
        if language and language != "auto": add_field("language", language)
        if prompt: add_field("prompt", prompt)
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{audio_path.name}\"\r\nContent-Type: application/octet-stream\r\n\r\n".encode() + audio_path.read_bytes() + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        body = b"".join(parts)
        try:
            raw = self._post_audio(body, boundary)
        except HTTPError as exc:
            exc.close()
            raise WikiError(ErrorCode.ASR_FAILED, f"ASR endpoint returned HTTP {exc.code}.", stage="asr", repair_hints={"endpoint": self.endpoint, "model": self.model}) from None
        except (URLError, TimeoutError, OSError):
            if allow_auto_start and self._auto_start_hook is not None:
                try:
                    self._auto_start_hook(); self._retries += 1; raw = self._post_audio(body, boundary)
                except Exception:
                    raise WikiError(ErrorCode.ASR_UNAVAILABLE, "Local ASR endpoint unavailable after auto-start.", stage="asr", repair_hints={"endpoint": self.endpoint, "action": "Check `folio asr status` or run `folio asr start`."}) from None
            else:
                raise WikiError(ErrorCode.ASR_UNAVAILABLE, "ASR endpoint unavailable.", stage="asr", repair_hints={"endpoint": self.endpoint}) from None
        try:
            payload = json.loads(raw)
        except ValueError:
            raise WikiError(ErrorCode.ASR_FAILED, "ASR endpoint returned a non-JSON response.", stage="asr") from None
        if not isinstance(payload, dict):
            raise WikiError(ErrorCode.ASR_FAILED, "ASR endpoint returned an invalid transcript.", stage="asr")

        def seconds(value: Any) -> float:
            try:
                result = float(value)
                if math.isfinite(result):
                    return max(0.0, result)
            except (TypeError, ValueError, OverflowError):
                pass
            raise WikiError(ErrorCode.ASR_FAILED, "ASR endpoint returned an invalid timestamp.", stage="asr")

        effective = duration_seconds if duration_seconds and duration_seconds > 0 else None
        raw_segments = payload.get("segments") or []
        segments = []
        if raw_segments:
            if not isinstance(raw_segments, list):
                raise WikiError(ErrorCode.ASR_FAILED, "ASR endpoint returned invalid segments.", stage="asr")
            for idx, seg in enumerate(raw_segments, 1):
                if not isinstance(seg, dict) or not isinstance(seg.get("text", ""), str):
                    raise WikiError(ErrorCode.ASR_FAILED, "ASR endpoint returned invalid segment text.", stage="asr")
                text = seg.get("text", "").strip()
                if text:
                    start = seconds(seg.get("start", 0.0))
                    end = seconds(seg.get("end", start))
                    if effective is not None: start, end = min(start, effective), min(end, effective)
                    segments.append(TranscriptSegment(idx, start, end, text, speaker=seg.get("speaker")))
        elif payload.get("text"):
            if not isinstance(payload["text"], str):
                raise WikiError(ErrorCode.ASR_FAILED, "ASR endpoint returned invalid transcript text.", stage="asr")
            if text := payload["text"].strip():
                end = seconds(effective or payload.get("duration") or 0.0)
                segments.append(TranscriptSegment(1, 0.0, end, text))
        return TranscriptDocument(self.name, self.model, str(payload.get("language") or language), segments, duration_seconds or payload.get("duration"))

    def _transcribe_chunks(
        self, audio_path: Path, chunks: list[tuple[float, float]], *, language: str,
        duration: float, progress_fn: Callable[[str], None] | None,
    ) -> TranscriptDocument | None:
        from .scheduler import acquire_compute_lock
        from .vault import atomic_write_json, sha256_bytes, sha256_file

        checkpoint = None
        identity = ""
        lease = contextlib.nullcontext()
        if self.vault is not None:
            digest = sha256_file(audio_path)
            checkpoint = self.vault.checked_path(self.vault.state_dir / "asr-checkpoints" / f"{digest}.json")
            identity = sha256_bytes(json.dumps([digest, self.name, self.model, self.endpoint, language, self.prompt, chunks]).encode())
            lock_path = self.vault.checked_path(checkpoint.parent / ".locks" / f"{digest}.lock")
            lease = acquire_compute_lock(lock_path=lock_path, timeout_seconds=self.compute_lock_timeout)

        with lease, tempfile.TemporaryDirectory(prefix="folio-asr-chunk-") as temp_dir:
            completed, cached_echo = (
                _read_completed_asr_chunks(checkpoint, identity, chunks, prompt=self.prompt)
                if checkpoint is not None else ([], False)
            )
            if completed and progress_fn is not None:
                progress_fn(f"[ASR] Resuming with {len(completed)}/{len(chunks)} chunks complete")
            for index in range(len(completed), len(chunks)):
                start, end = chunks[index]
                if progress_fn is not None:
                    progress_fn(f"[ASR] chunk {index + 1}/{len(chunks)} ({format_timestamp(start)}–{format_timestamp(end)})")
                chunk_path = Path(temp_dir) / f"chunk-{index:04d}.wav"
                try:
                    subprocess.run(
                        [
                            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                            "-ss", f"{start:.3f}", "-i", str(audio_path),
                            "-t", f"{end - start:.3f}", "-vn", "-ac", "1",
                            "-ar", "16000", "-c:a", "pcm_s16le", str(chunk_path),
                        ],
                        capture_output=True, text=True, timeout=120, check=True,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    if not completed and not cached_echo:
                        return None
                    raise WikiError(ErrorCode.ASR_FAILED, f"Failed to export ASR chunk {index + 1}/{len(chunks)}.", stage="asr") from exc
                try:
                    doc = self._transcribe_single_file(
                        chunk_path, language=language, duration_seconds=end - start, cached_echo=cached_echo,
                    )
                    cached_echo = False
                finally:
                    chunk_path.unlink(missing_ok=True)
                completed.append((doc.language, doc.segments))
                if checkpoint is not None:
                    atomic_write_json(checkpoint, {
                        "audio_sha256": digest,
                        "identity": identity,
                        "completed": [
                            {"language": chunk_language, "segments": [asdict(seg) for seg in segments]}
                            for chunk_language, segments in completed
                        ],
                    })

            merged: list[TranscriptSegment] = []
            for (_, segments), (start, end) in zip(completed, chunks, strict=True):
                for segment in segments:
                    text = segment.text.strip()
                    if text:
                        merged.append(TranscriptSegment(
                            len(merged) + 1, max(0.0, start + segment.start),
                            min(end, duration, start + segment.end), text,
                            segment.speaker, segment.confidence,
                        ))
            if checkpoint is not None:
                checkpoint.unlink(missing_ok=True)
            return TranscriptDocument(self.name, self.model, completed[-1][0], merged, duration)

    def transcribe(
        self, audio_path: Path, *, language: str = "auto", duration_seconds: float | None = None,
        progress_fn: Callable[[str], None] | None = None,
    ) -> TranscriptDocument:
        if not audio_path.is_file():
            raise WikiError(ErrorCode.ASR_FAILED, f"Audio file not found for ASR: {audio_path}", stage="asr", repair_hints={"audio_path": str(audio_path)})
        started = time.monotonic(); self._retries = 0
        probed_duration = probe_audio_duration(audio_path)
        effective = probed_duration if probed_duration and probed_duration > 0 else (duration_seconds if duration_seconds and duration_seconds > 0 else None)
        should_chunk = bool(effective and effective > self.chunk_threshold_seconds and shutil.which("ffmpeg"))
        lock = contextlib.nullcontext()
        if self.use_compute_lock:
            from .scheduler import acquire_compute_lock
            lock = acquire_compute_lock(timeout_seconds=self.compute_lock_timeout, lock_path=self.compute_lock_path)
        count = 1
        doc: TranscriptDocument | None = None
        try:
            with lock:
                if should_chunk and effective is not None:
                    chunks = plan_pause_chunks(detect_silence_points(audio_path), effective)
                    if len(chunks) > 1:
                        count = len(chunks)
                        try:
                            doc = self._transcribe_chunks(audio_path, chunks, language=language, duration=effective, progress_fn=progress_fn)
                        except OSError as exc:
                            raise WikiError(ErrorCode.ASR_FAILED, f"Failed to use local ASR chunk files: {exc}", stage="asr") from exc
                if doc is None:
                    count = 1
                    doc = self._transcribe_single_file(audio_path, language=language, duration_seconds=effective)
        finally:
            if self.vault is not None:
                try:
                    from .vault import record_local_metric
                    record_local_metric(self.vault, {"task": "asr", "slot": "asr", "provider": self.name, "model": self.model, "duration_ms": round((time.monotonic()-started)*1000), "audio_seconds": effective, "chunks": count, "validation_passed": bool(doc and doc.segments), "retries": self._retries, "is_local": is_loopback_url(self.endpoint)})
                except Exception:
                    pass
        return doc


class QwenHttpASRAdapter(OpenAIHttpASRAdapter):
    """Backward-compatible alias for Qwen3-ASR over OpenAI-compatible HTTP."""

    def __init__(
        self,
        *,
        endpoint: str = DEFAULT_ASR_ENDPOINT,
        model: str = "Qwen3-ASR-1.7B",
        api_key_env: str | None = None,
        timeout_seconds: int = 1800,
        auto_start_hook: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(
            name="qwen3-asr",
            endpoint=endpoint,
            model=model,
            api_key_env=api_key_env,
            timeout_seconds=timeout_seconds,
            auto_start_hook=auto_start_hook,
        )


def _http_origin(endpoint: str) -> tuple[str, str, int] | None:
    try:
        parsed = urlsplit(endpoint)
        port = parsed.port
    except ValueError:
        return None
    host = parsed.hostname
    if parsed.scheme not in {"http", "https"} or not host:
        return None
    default_port = 443 if parsed.scheme == "https" else 80
    return parsed.scheme, host, default_port if port is None else port


def resolve_asr_adapter(
    backend: str | None,
    *,
    endpoint: str | None = None,
    model: str | None = None,
    api_key_env: str | None = None,
    vault: Any = None,
) -> ASRAdapter | None:
    """Resolve an ASR backend name (or Vault default config when `auto`/None) into an ASRAdapter."""
    if backend == "none":
        return None

    vault_cfg = read_vault_asr_config(vault) or {}
    configured_endpoint = str(vault_cfg.get("endpoint") or DEFAULT_ASR_ENDPOINT)
    resolved_endpoint = endpoint or configured_endpoint
    resolved_key_env = api_key_env
    if not resolved_key_env and vault_cfg.get("api_key_env"):
        configured_origin = _http_origin(configured_endpoint)
        if configured_origin is not None and configured_origin == _http_origin(resolved_endpoint):
            resolved_key_env = vault_cfg["api_key_env"]

    if not backend or backend == "auto":
        if not vault_cfg:
            return None
        resolved_engine = str(vault_cfg.get("engine") or vault_cfg.get("backend") or "openai-compatible")
        resolved_model = model or str(vault_cfg.get("model") or DEFAULT_QWEN_ASR_MODEL)
        auto_start = bool(vault_cfg.get("auto_start", False))
        hook = None
        if auto_start and ("127.0.0.1" in resolved_endpoint or "localhost" in resolved_endpoint):
            from .asr_manager import ensure_managed_asr_running

            hook = lambda: ensure_managed_asr_running(vault=vault)
        return OpenAIHttpASRAdapter(
            name=resolved_engine,
            endpoint=resolved_endpoint,
            model=resolved_model,
            api_key_env=resolved_key_env,
            auto_start_hook=hook,
            prompt=build_asr_glossary_prompt(vault) if vault is not None else None,
            vault=vault,
            use_compute_lock=is_loopback_url(resolved_endpoint) if vault is not None else False,
        )

    if backend in ("qwen3-asr", "qwen-http", "whisper", "openai-compatible"):
        default_model = DEFAULT_WHISPER_ASR_MODEL if backend == "whisper" else DEFAULT_QWEN_ASR_MODEL
        return OpenAIHttpASRAdapter(
            name="qwen3-asr" if backend == "qwen-http" else backend,
            endpoint=resolved_endpoint,
            model=model or str(vault_cfg.get("model") or default_model),
            api_key_env=resolved_key_env,
            prompt=build_asr_glossary_prompt(vault) if vault is not None else None,
            vault=vault,
            use_compute_lock=is_loopback_url(resolved_endpoint) if vault is not None else False,
        )

    raise WikiError(
        ErrorCode.INVALID_INPUT,
        f"Unsupported ASR backend: {backend}",
        stage="asr",
        repair_hints={"supported_backends": ["auto", "none", "qwen3-asr", "whisper", "openai-compatible"]},
    )
