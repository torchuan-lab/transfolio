"""Optional local ASR benchmark using only the standard library and ffmpeg CLI."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

try:
    from .client import fetch_health, sample_vm_swap_mb
except ImportError:
    from client import fetch_health, sample_vm_swap_mb


def plan_pause_chunks(silence_mids: list[float], duration: float, min_chunk_s: float = 30.0,
                      target_chunk_s: float = 45.0, max_chunk_s: float = 60.0) -> list[tuple[float, float]]:
    if duration <= 0:
        return []
    chunks = []
    start = 0.0
    pauses = sorted(set(float(x) for x in silence_mids if 0 < x < duration))
    while duration - start > max_chunk_s:
        candidates = [x for x in pauses if start + min_chunk_s <= x <= start + max_chunk_s]
        cut = min(candidates, key=lambda x: (abs(x - start - target_chunk_s), x)) if candidates else start + target_chunk_s
        cut = min(duration, max(start + min_chunk_s, cut))
        chunks.append((round(start, 2), round(cut, 2)))
        start = cut
    if duration > start:
        chunks.append((round(start, 2), round(duration, 2)))
    return chunks


def detect_silences(audio_path: Path) -> list[float]:
    proc = subprocess.run(["ffmpeg", "-i", str(audio_path), "-af", "silencedetect=noise=-32dB:d=0.35", "-f", "null", "-"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=90, check=False)
    mids, current = [], None
    for line in proc.stderr.splitlines():
        start = re.search(r"silence_start:\s*([0-9.]+)", line)
        end = re.search(r"silence_end:\s*([0-9.]+)", line)
        if start: current = float(start.group(1))
        if end and current is not None:
            mids.append((current + float(end.group(1))) / 2); current = None
    return mids


def _api_v1(endpoint: str) -> str:
    clean = endpoint.rstrip("/")
    return clean if clean.endswith("/v1") else clean + "/v1"


def transcribe_chunk(endpoint: str, model: str, wav_path: Path, prompt: str, api_key: str | None = None) -> tuple[dict[str, Any], float]:
    boundary = "----Eval" + uuid.uuid4().hex
    fields = [("model", model), ("response_format", "verbose_json"), ("prompt", prompt)]
    body = b"".join((f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n".encode() for key, value in fields))
    body += f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{wav_path.name}\"\r\nContent-Type: audio/wav\r\n\r\n".encode() + wav_path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    url = _api_v1(endpoint) + "/audio/transcriptions"
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    if api_key: headers["Authorization"] = "Bearer " + api_key
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if (urllib.parse.urlparse(url).hostname or "") in {"127.0.0.1", "localhost", "::1"} else urllib.request.build_opener()
    started = time.monotonic()
    with opener.open(req, timeout=180) as response:
        return json.loads(response.read().decode()), round(time.monotonic() - started, 3)


def _duration(path: Path) -> float:
    out = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)], text=True, timeout=15)
    return float(out.strip())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", "--base-url", dest="endpoint", default="http://127.0.0.1:8001/v1")
    parser.add_argument("--model", required=True); parser.add_argument("--audio", type=Path, required=True)
    parser.add_argument("--glossary", default=""); parser.add_argument("--api-key-env")
    parser.add_argument("--max-duration", type=float); parser.add_argument("--out-dir", type=Path, default=Path(".local/model-eval-runs"))
    args = parser.parse_args(argv)
    duration = _duration(args.audio)
    if args.max_duration: duration = min(duration, args.max_duration)
    if args.glossary and Path(args.glossary).is_file(): terms = json.loads(Path(args.glossary).read_text())
    else: terms = [x.strip() for x in args.glossary.split(",") if x.strip()]
    prompt = ", ".join(terms)
    base_url = _api_v1(args.endpoint).removesuffix("/v1")
    before = sample_vm_swap_mb()
    peak_mem = (fetch_health(base_url).get("engine_pool") or {}).get("current_model_memory") or 0
    chunks = plan_pause_chunks(detect_silences(args.audio), duration)
    texts, elapsed = [], 0.0
    with tempfile.TemporaryDirectory() as temp:
        for i, (start, end) in enumerate(chunks):
            wav = Path(temp) / f"chunk-{i}.wav"
            subprocess.run(["ffmpeg", "-y", "-ss", str(start), "-to", str(end), "-i", str(args.audio), "-ar", "16000", "-ac", "1", str(wav)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, check=True)
            key = os.environ.get(args.api_key_env) if args.api_key_env else None
            result, spent = transcribe_chunk(args.endpoint, args.model, wav, prompt, key)
            texts.append(result.get("text", "")); elapsed += spent
            mem_now = (fetch_health(base_url).get("engine_pool") or {}).get("current_model_memory") or 0
            peak_mem = max(peak_mem, mem_now)
    full = " ".join(texts).casefold()
    recall = sum(term.casefold() in full for term in terms) / max(1, len(terms))
    after = sample_vm_swap_mb()
    card = {"eval_kind": "asr", "model": args.model, "endpoint": _api_v1(args.endpoint), "duration_s": duration,
            "wall_time_s": round(elapsed, 3), "rtf": round(elapsed / max(duration, 0.001), 4),
            "chunk_count": len(chunks), "chunks": [{"start": a, "end": b} for a, b in chunks],
            "proper_noun_recall": recall, "peak_model_memory_bytes": peak_mem or None,
            "swap_delta_mb": round(after-before, 2) if before is not None and after is not None else None}
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "scorecard.json").write_text(json.dumps(card, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__": raise SystemExit(main())
