"""Lightweight OpenAI-compatible local ASR HTTP server (pure stdlib HTTP + pluggable engine).

Runs inside the isolated `.venv-asr/` environment (via `folio asr start`) and exposes:
  - GET  /health
  - POST /v1/audio/transcriptions  (OpenAI verbose_json multipart/form-data)

Supports:
  - `qwen3-asr` via `mlx-audio` (Apple Silicon MLX, e.g. mlx-community/Qwen3-ASR-1.7B-8bit)
  - `whisper`   via `mlx-whisper` (Apple Silicon MLX) or `faster-whisper` (Linux/CPU/CUDA)
"""

from __future__ import annotations

import argparse
import email.parser
import email.policy
import inspect
import json
import os
import signal
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

TranscriberFn = Callable[..., dict[str, Any]]


def _invoke_transcriber(transcriber: TranscriberFn, audio_path: Path, language: str | None, prompt: str | None) -> dict[str, Any]:
    try:
        parameters = inspect.signature(transcriber).parameters
    except (TypeError, ValueError):
        return transcriber(audio_path, language)
    if "prompt" in parameters or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
        return transcriber(audio_path, language, prompt=prompt)
    positional = [p for p in parameters.values() if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    if len(positional) >= 3 or any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in parameters.values()):
        return transcriber(audio_path, language, prompt)
    return transcriber(audio_path, language)


def _prompt_kwarg_name(fn: Callable[..., Any]) -> str | None:
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return "prompt"
    for name in ("context", "initial_prompt", "prompt"):
        if name in parameters:
            return name
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
        return "prompt"
    return None

_LANG_NAME_MAP = {
    "zh": "Chinese",
    "zh-cn": "Chinese",
    "zh-hans": "Chinese",
    "zh-hant": "Chinese",
    "en": "English",
    "en-us": "English",
    "ja": "Japanese",
    "ko": "Korean",
    "fr": "French",
    "de": "German",
    "es": "Spanish",
}


def parse_multipart_form(content_type: str, body: bytes) -> tuple[dict[str, str], tuple[str, bytes] | None]:
    """Parse multipart/form-data using Python stdlib `email` (Python 3.11–3.14 safe)."""
    header_bytes = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("latin-1")
    msg = email.parser.BytesParser(policy=email.policy.default).parsebytes(header_bytes + body)
    if not msg.is_multipart():
        raise ValueError("Request body is not multipart/form-data.")

    fields: dict[str, str] = {}
    uploaded_file: tuple[str, bytes] | None = None
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_param("filename", header="content-disposition")
        payload = part.get_payload(decode=True) or b""
        if filename is not None or name == "file":
            uploaded_file = (str(filename or "audio.bin"), payload)
        elif name:
            fields[str(name)] = payload.decode("utf-8", errors="replace").strip()
    return fields, uploaded_file


class _LazyEngineRunner:
    """Lazy-loading wrapper around `mlx-audio` (Qwen3-ASR), `mlx-whisper`, or `faster-whisper`."""

    def __init__(self, *, engine: str, model: str, chunk_seconds: int = 300) -> None:
        self.engine = engine
        self.model = model
        self.chunk_seconds = max(30, chunk_seconds)
        self._lock = threading.Lock()
        self._loaded_model: Any = None
        self.loaded = False

    def _ensure_loaded(self, progress_cb: Callable[..., None] | None = None) -> Any:
        if self._loaded_model is not None:
            return self._loaded_model
        with self._lock:
            if self._loaded_model is not None:
                return self._loaded_model
            if progress_cb:
                progress_cb("loading_model")
            if self.engine == "qwen3-asr":
                try:
                    from mlx_audio.stt import load as stt_load
                except ImportError:
                    from mlx_audio.stt.utils import load_model as stt_load
                self._loaded_model = stt_load(self.model)
            elif self.engine == "whisper":
                try:
                    import mlx_whisper

                    self._loaded_model = ("mlx_whisper", mlx_whisper)
                except ImportError:
                    from faster_whisper import WhisperModel

                    self._loaded_model = ("faster_whisper", WhisperModel(self.model, device="auto", compute_type="int8"))
            else:
                raise RuntimeError(f"Unsupported local ASR engine: {self.engine}")
            self.loaded = True
            return self._loaded_model

    def _transcribe_qwen_chunk(self, model: Any, audio_path: Path, language: str | None, *, prompt: str | None = None) -> tuple[str, list[dict[str, Any]]]:
        lang_arg = _LANG_NAME_MAP.get(language.lower(), language) if language and language != "auto" else None
        kwargs: dict[str, Any] = {}
        if lang_arg:
            kwargs["language"] = lang_arg

        if hasattr(model, "generate"):
            fn = model.generate
            args = (str(audio_path),)
        else:
            from mlx_audio.stt.generate import generate_transcription
            fn = generate_transcription
            args = ()
        prompt_name = _prompt_kwarg_name(fn) if prompt else None
        call_kwargs = {**kwargs, prompt_name: prompt} if prompt_name else kwargs
        extra = {} if args else {"model": model, "audio": str(audio_path)}
        try:
            res = fn(*args, **extra, **call_kwargs)
        except TypeError:
            if prompt_name:
                try:
                    res = fn(*args, **extra, **kwargs)
                except TypeError:
                    res = fn(*args, **extra)
            elif kwargs:
                res = fn(*args, **extra)
            else:
                raise

        text = str(getattr(res, "text", "") or (res.get("text", "") if isinstance(res, dict) else res)).strip()
        raw_segs = getattr(res, "segments", None)
        if raw_segs is None and isinstance(res, dict):
            raw_segs = res.get("segments")
        segs: list[dict[str, Any]] = []
        if isinstance(raw_segs, list):
            for s in raw_segs:
                if isinstance(s, dict):
                    st_text = str(s.get("text", "")).strip()
                    if st_text:
                        segs.append(
                            {
                                "start": float(s.get("start", 0.0)),
                                "end": float(s.get("end", s.get("start", 0.0))),
                                "text": st_text,
                            }
                        )
        return text, segs

    def _maybe_chunk_audio(self, audio_path: Path) -> tuple[list[tuple[Path, float, float]], float | None, tempfile.TemporaryDirectory[str] | None]:
        """Slice long audio (> chunk_seconds) into temporary WAV chunks when av/soundfile is available."""
        try:
            import av
            import numpy as np
            import soundfile as sf
        except ImportError:
            return [(audio_path, 0.0, 0.0)], None, None

        try:
            container = av.open(str(audio_path))
            stream = next((s for s in container.streams if s.type == "audio"), None)
            if stream is None:
                return [(audio_path, 0.0, 0.0)], None, None
            resampler = av.AudioResampler(format="flt", layout="mono", rate=16000)
            frames: list[Any] = []
            for frame in container.decode(stream):
                for resampled in resampler.resample(frame):
                    frames.append(resampled.to_ndarray().reshape(-1))
            container.close()
            if not frames:
                return [(audio_path, 0.0, 0.0)], None, None
            pcm = np.concatenate(frames)
            sr = 16000
            total_dur = float(len(pcm)) / float(sr)
            if total_dur <= self.chunk_seconds:
                return [(audio_path, 0.0, total_dur)], total_dur, None

            tmp = tempfile.TemporaryDirectory(prefix="kw-asr-chunks-")
            chunk_samples = self.chunk_seconds * sr
            chunks: list[tuple[Path, float, float]] = []
            offset = 0
            idx = 0
            while offset < len(pcm):
                piece = pcm[offset : offset + chunk_samples]
                start_s = float(offset) / float(sr)
                end_s = float(offset + len(piece)) / float(sr)
                chunk_path = Path(tmp.name) / f"chunk_{idx:04d}.wav"
                sf.write(str(chunk_path), piece, sr)
                chunks.append((chunk_path, start_s, end_s))
                offset += chunk_samples
                idx += 1
            return chunks, total_dur, tmp
        except Exception:
            return [(audio_path, 0.0, 0.0)], None, None

    def transcribe(self, audio_path: Path, language: str | None, progress_cb: Callable[..., None] | None = None, *, prompt: str | None = None) -> dict[str, Any]:
        loaded = self._ensure_loaded(progress_cb)
        if progress_cb:
            progress_cb("decoding_audio")
        if self.engine == "qwen3-asr":
            chunks, total_dur, tmp_ctx = self._maybe_chunk_audio(audio_path)
            try:
                all_segments: list[dict[str, Any]] = []
                all_texts: list[str] = []
                for index, (chunk_path, start_offset, end_offset) in enumerate(chunks, start=1):
                    if progress_cb:
                        progress_cb("transcribing", chunk_index=index, chunk_total=len(chunks), audio_duration_seconds=total_dur)
                    text, segs = self._transcribe_qwen_chunk(loaded, chunk_path, language, prompt=prompt)
                    if segs:
                        for seg in segs:
                            all_segments.append(
                                {
                                    "id": len(all_segments) + 1,
                                    "start": round(start_offset + seg["start"], 3),
                                    "end": round(start_offset + seg["end"], 3),
                                    "text": seg["text"],
                                }
                            )
                    elif text:
                        all_segments.append(
                            {
                                "id": len(all_segments) + 1,
                                "start": round(start_offset, 3),
                                "end": round(end_offset if end_offset > start_offset else start_offset, 3),
                                "text": text,
                            }
                        )
                    if text:
                        all_texts.append(text)
                return {
                    "text": "\n".join(all_texts).strip(),
                    "language": language or "auto",
                    "duration": total_dur,
                    "segments": all_segments,
                }
            finally:
                if tmp_ctx is not None:
                    tmp_ctx.cleanup()

        backend_kind, impl = loaded
        if backend_kind == "mlx_whisper":
            from mlx_whisper.audio import SAMPLE_RATE, load_audio

            samples = load_audio(str(audio_path))
            duration = len(samples) / SAMPLE_RATE
            max_end = (len(samples) * 1000 // SAMPLE_RATE) / 1000
            kwargs: dict[str, Any] = {"path_or_hf_repo": self.model}
            if language and language != "auto":
                kwargs["language"] = language
            if prompt:
                kwargs["initial_prompt"] = prompt
            if progress_cb:
                progress_cb("transcribing", chunk_index=1, chunk_total=1)
            result = impl.transcribe(samples, **kwargs)
            raw_segs = result.get("segments") or []
            segs = []
            for segment in raw_segs:
                text = str(segment.get("text", "")).strip()
                raw_start = float(segment.get("start", 0.0))
                start = round(max(raw_start, 0.0), 3)
                end = min(round(float(segment.get("end", raw_start)), 3), max_end)
                if text and start < end:
                    segs.append({"id": len(segs) + 1, "start": start, "end": end, "text": text})
            full_text = str(result.get("text", "")).strip()
            if len(segs) != len(raw_segs):
                full_text = " ".join(segment["text"] for segment in segs)
            return {
                "text": full_text,
                "language": str(result.get("language") or language or "unknown"),
                "duration": duration,
                "segments": segs,
            }

        # faster-whisper
        if progress_cb:
            progress_cb("transcribing", chunk_index=1, chunk_total=1)
        kw: dict[str, Any] = {}
        if language and language != "auto":
            kw["language"] = language
        if prompt:
            kw["initial_prompt"] = prompt
        seg_iter, info = impl.transcribe(str(audio_path), **kw)
        segs = []
        texts = []
        for idx, s in enumerate(seg_iter, start=1):
            t = str(s.text).strip()
            if not t:
                continue
            segs.append({"id": idx, "start": round(float(s.start), 3), "end": round(float(s.end), 3), "text": t})
            texts.append(t)
        return {
            "text": " ".join(texts),
            "language": str(getattr(info, "language", None) or language or "unknown"),
            "duration": float(getattr(info, "duration", 0.0) or 0.0) or None,
            "segments": segs,
        }


def create_asr_http_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    engine: str = "qwen3-asr",
    model: str = "mlx-community/Qwen3-ASR-1.7B-8bit",
    chunk_seconds: int = 300,
    transcriber: TranscriberFn | None = None,
    idle_timeout: int = 0,
    status_file: Path | None = None,
) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer exposing `/health` and `/v1/audio/transcriptions`."""
    runner = None if transcriber is not None else _LazyEngineRunner(engine=engine, model=model, chunk_seconds=chunk_seconds)
    state = {"last_activity": time.monotonic(), "requests": 0, "active_jobs": 0,
             "queued_jobs": 0, "next_job_id": 1, "status": "idle", "current_job": None, "last_job": None}
    state_lock = threading.Lock()
    status_write_lock = threading.Lock()
    transcribe_lock = threading.Lock()
    stop_heartbeat = threading.Event()

    def _build_health_snapshot() -> dict[str, Any]:
        with state_lock:
            current = dict(state["current_job"]) if state["current_job"] else None
            if current:
                current["elapsed_seconds"] = round(max(0.0, time.monotonic() - current.pop("_started_monotonic")), 1)
            active = state["active_jobs"]
            return {"ok": True, "engine": engine, "model": model,
                    "loaded": True if transcriber is not None else bool(runner and runner.loaded), "pid": os.getpid(),
                    "status": state["status"], "requests": state["requests"], "active_jobs": active,
                    "queued_jobs": state["queued_jobs"],
                    "idle_seconds": 0.0 if active else round(max(0.0, time.monotonic()-state["last_activity"]), 1),
                    "idle_timeout": idle_timeout, "current_job": current, "last_job": state["last_job"],
                    "updated_at": datetime.now(timezone.utc).isoformat()}

    def _flush_status() -> None:
        if status_file is None:
            return
        try:
            with status_write_lock:
                if stop_heartbeat.is_set():
                    return
                status_file.parent.mkdir(parents=True, exist_ok=True)
                temp_path = status_file.with_name(f".{status_file.name}.{os.getpid()}.tmp")
                temp_path.write_text(json.dumps(_build_health_snapshot(), ensure_ascii=False), encoding="utf-8")
                os.replace(temp_path, status_file)
        except OSError as exc:
            sys.stderr.write(f"[wiki-asr] status write failed: {exc}\n")

    def _heartbeat() -> None:
        while not stop_heartbeat.wait(2.0):
            with state_lock:
                active = state["active_jobs"] > 0
            if active:
                _flush_status()

    heartbeat_thread = threading.Thread(target=_heartbeat, name="wiki-asr-status", daemon=True)
    heartbeat_thread.start()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A002
            sys.stderr.write(f"[wiki-asr] {fmt % args}\n")
            sys.stderr.flush()

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") in ("", "/health", "/v1/health"):
                self._send_json(200, _build_health_snapshot())
                return
            self._send_json(404, {"error": f"Not found: {self.path}"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path.rstrip("/") != "/v1/audio/transcriptions":
                self._send_json(404, {"error": f"Not found: {self.path}"})
                return
            with state_lock:
                state["active_jobs"] += 1
                state["queued_jobs"] += 1
                state["requests"] += 1
                job_id = state["next_job_id"]
                state["next_job_id"] += 1
                state["last_activity"] = time.monotonic()
            job = {"job_id": job_id, "filename": "unknown", "stage": "queued", "chunk_index": None,
                   "chunk_total": None, "percent": 0, "audio_duration_seconds": None,
                   "elapsed_seconds": 0.0, "started_at": datetime.now(timezone.utc).isoformat(),
                   "_started_monotonic": time.monotonic()}
            _flush_status()
            job_status = "error"
            job_error = None
            still_queued = True
            result: dict[str, Any] = {}
            try:
                content_len = int(self.headers.get("Content-Length", "0"))
                content_type = self.headers.get("Content-Type", "")
                if content_len <= 0:
                    self._send_json(400, {"error": "Empty request body."})
                    return
                body = self.rfile.read(content_len)
                fields, uploaded = parse_multipart_form(content_type, body)
                if uploaded is None or not uploaded[1]:
                    self._send_json(400, {"error": "Missing multipart audio `file` field."})
                    return
                filename, audio_bytes = uploaded
                job["filename"] = filename
                language = fields.get("language") or None
                prompt = (fields.get("prompt") or "").strip() or None
                suffix = Path(filename).suffix or ".audio"
                with tempfile.TemporaryDirectory(prefix="kw-asr-req-") as tmp:
                    audio_path = Path(tmp) / f"input{suffix}"
                    audio_path.write_bytes(audio_bytes)
                    with transcribe_lock:
                        with state_lock:
                            state["queued_jobs"] = max(0, state["queued_jobs"] - 1)
                            still_queued = False
                            state["current_job"] = job
                            state["status"] = "transcribing"
                            job["stage"] = "transcribing"
                        sys.stderr.write(f"[wiki-asr] job={job_id} start file={filename}\n")
                        sys.stderr.flush()
                        _flush_status()
                        def progress(stage: str, **info: Any) -> None:
                            with state_lock:
                                job.update(info)
                                job["stage"] = stage
                                if "chunk_index" in info and info.get("chunk_total"):
                                    job["percent"] = round(100 * int(info["chunk_index"]) / int(info["chunk_total"]))
                                state["status"] = stage
                            elapsed = time.monotonic() - job["_started_monotonic"]
                            if stage == "transcribing" and "chunk_total" in info:
                                sys.stderr.write(f"[wiki-asr] job={job_id} stage=transcribing chunk={info['chunk_index']}/{info['chunk_total']} ({job['percent']}%) elapsed={elapsed:.1f}s file={filename}\n")
                                sys.stderr.flush()
                            elif stage in ("loading_model", "decoding_audio"):
                                sys.stderr.write(f"[wiki-asr] job={job_id} stage={stage} elapsed={elapsed:.1f}s file={filename}\n")
                                sys.stderr.flush()
                            _flush_status()
                        if transcriber is not None:
                            result = _invoke_transcriber(transcriber, audio_path, language, prompt)
                        else:
                            assert runner is not None
                            result = runner.transcribe(audio_path, language, progress_cb=progress, prompt=prompt)
                job_status = "ok"
                with state_lock:
                    state["last_job"] = {"job_id": job_id, "filename": filename, "status": "ok",
                        "audio_duration_seconds": result.get("duration"), "elapsed_seconds": round(time.monotonic()-job["_started_monotonic"], 1),
                        "segments": len(result.get("segments") or []), "error": None,
                        "finished_at": datetime.now(timezone.utc).isoformat()}
                self._send_json(200, result)
            except Exception as exc:
                job_error = str(exc)
                with state_lock:
                    state["last_job"] = {"job_id": job_id, "filename": job["filename"], "status": "error",
                        "audio_duration_seconds": job.get("audio_duration_seconds"), "elapsed_seconds": round(time.monotonic()-job["_started_monotonic"], 1),
                        "segments": 0, "error": job_error, "finished_at": datetime.now(timezone.utc).isoformat()}
                self._send_json(500, {"error": str(exc)})
            finally:
                with state_lock:
                    if still_queued:
                        state["queued_jobs"] = max(0, state["queued_jobs"] - 1)
                    state["active_jobs"] = max(0, state["active_jobs"] - 1)
                    state["last_activity"] = time.monotonic()
                    if state["current_job"] is job:
                        state["current_job"] = None
                        state["status"] = "idle"
                sys.stderr.write(f"[wiki-asr] job={job_id} {'completed' if job_status == 'ok' else 'error'} elapsed={time.monotonic()-job['_started_monotonic']:.1f}s file={job['filename']}" + (f" error={job_error}" if job_error else "") + "\n")
                sys.stderr.flush()
                _flush_status()

    server = ThreadingHTTPServer((host, port), Handler)
    server._kw_state = state  # type: ignore[attr-defined]
    server._kw_state_lock = state_lock  # type: ignore[attr-defined]
    server._kw_stop_heartbeat = stop_heartbeat  # type: ignore[attr-defined]
    server._kw_heartbeat_thread = heartbeat_thread  # type: ignore[attr-defined]
    server._kw_flush_status = _flush_status  # type: ignore[attr-defined]
    original_server_close = server.server_close

    def _server_close() -> None:
        stop_heartbeat.set()
        heartbeat_thread.join(timeout=2)
        with status_write_lock:
            pass
        original_server_close()

    server.server_close = _server_close  # type: ignore[method-assign]
    _flush_status()
    return server


def start_idle_watchdog(
    server: ThreadingHTTPServer,
    idle_timeout_seconds: float,
    *,
    check_interval: float | None = None,
) -> threading.Thread:
    """Start a daemon thread that shuts down only after a genuinely idle interval."""
    interval = check_interval if check_interval is not None else min(15.0, max(0.1, idle_timeout_seconds / 4))

    def watch() -> None:
        while True:
            time.sleep(max(0.01, interval))
            state = server._kw_state  # type: ignore[attr-defined]
            lock = server._kw_state_lock  # type: ignore[attr-defined]
            with lock:
                idle = time.monotonic() - state["last_activity"]
                should_shutdown = state["active_jobs"] == 0 and idle >= idle_timeout_seconds
            if should_shutdown:
                server.shutdown()
                return

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    return thread


def cleanup_own_state_file(state_file: Path | None, *, expected_pid: int | None = None) -> bool:
    """Remove a daemon state file only when it still belongs to this process."""
    if state_file is None or not state_file.is_file():
        return False
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        owner_pid = expected_pid or os.getpid()
        if not isinstance(data, dict) or data.get("pid") != owner_pid:
            return False
        state_file.unlink()
        return True
    except (OSError, ValueError, TypeError):
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Knowledge Wiki managed local ASR HTTP server.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--engine", default="qwen3-asr", choices=["qwen3-asr", "whisper"])
    parser.add_argument("--model", default="mlx-community/Qwen3-ASR-1.7B-8bit")
    parser.add_argument("--chunk-seconds", type=int, default=300)
    parser.add_argument("--idle-timeout", type=int, default=0, help="Auto-shutdown after N idle seconds (0 disables).")
    parser.add_argument("--state-file", type=Path, default=None, help="Optional daemon state file to clean up on exit.")
    parser.add_argument("--status-file", type=Path, default=None, help="Optional live status JSON file.")
    args = parser.parse_args(argv)
    resolved_status_file = args.status_file or (args.state_file.parent / "status.json" if args.state_file else None)

    server = create_asr_http_server(
        host=args.host,
        port=args.port,
        engine=args.engine,
        model=args.model,
        chunk_seconds=args.chunk_seconds,
        idle_timeout=args.idle_timeout,
        status_file=resolved_status_file,
    )

    def _shutdown_signal(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown_signal)
    signal.signal(signal.SIGINT, _shutdown_signal)

    if args.idle_timeout > 0:
        start_idle_watchdog(server, args.idle_timeout)

    sys.stderr.write(
        f"[wiki-asr] Listening on http://{args.host}:{args.port}/v1/audio/transcriptions "
        f"(engine={args.engine}, model={args.model})\n"
    )
    sys.stderr.flush()
    try:
        server.serve_forever()
    finally:
        server._kw_stop_heartbeat.set()  # type: ignore[attr-defined]
        server._kw_heartbeat_thread.join(timeout=2)  # type: ignore[attr-defined]
        server.server_close()
        cleanup_own_state_file(args.state_file)
        cleanup_own_state_file(resolved_status_file)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
