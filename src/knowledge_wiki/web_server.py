"""Local-only loopback Companion Web UI server (pure stdlib HTTP + SSE)."""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .asr import resolve_asr_adapter
from .asr_manager import asr_status
from .auto_dream import (
    configure_dream,
    read_dream_config,
    run_auto_dream,
    scan_dream_candidates,
)
from .briefing import _issue_keys, _read_issue, build_briefing, show_briefing
from .capture import capture_url, import_local_file, read_source_evidence
from .errors import ErrorCode, WikiError
from .evidence import _component, validate_topic_id
from .feed_sync import sync_subscriptions
from .feeds import (
    add_subscription,
    list_episodes,
    list_subscriptions,
    remove_subscription,
    update_subscription_policy,
)
from .lint import lint_vault
from .model_client import configure_model_slot, get_model_status
from .proposals import (
    create_revert_proposal,
    list_proposals,
    load_proposal,
    reject_proposal,
    review_proposal,
)
from .publish import publish_proposal
from .query import list_topics, show_topic, vault_status
from .runtime import (
    detect_pi_runtime,
    load_source_brief,
    run_grounded_qa,
    run_topic_synthesis,
)
from .vault import (
    Vault,
    read_autonomy_mode,
    read_preferred_language,
    read_vault_config,
    run_git,
    utc_now_iso,
    write_autonomy_mode,
    write_preferred_language,
)

DEFAULT_UI_HOST = "127.0.0.1"
DEFAULT_UI_PORT = 7842
MAX_BODY_BYTES = 25 * 1024 * 1024  # 25 MB (allows local PDF drag-and-drop imports)


def ui_assets_dir() -> Path:
    return Path(__file__).resolve().parent / "_ui"


class JobManager:
    """In-memory background job runner with SSE event streaming."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, dict[str, Any]] = {}

    def start(self, kind: str, fn: Callable[[Callable[[str], None]], Any]) -> dict[str, Any]:
        job_id = f"job-{secrets.token_hex(6)}"
        cond = threading.Condition(self._lock)
        record: dict[str, Any] = {
            "job_id": job_id,
            "kind": kind,
            "status": "running",
            "created_at": utc_now_iso(),
            "updated_at": utc_now_iso(),
            "events": [{"ts": utc_now_iso(), "type": "start", "message": f"Started {kind}"}],
            "result": None,
            "error": None,
            "_cond": cond,
        }
        with self._lock:
            # Retain only the 40 most recent jobs.
            if len(self._jobs) >= 40:
                oldest = sorted(self._jobs.items(), key=lambda kv: kv[1]["created_at"])[:10]
                for key, item in oldest:
                    if item["status"] in {"done", "error"}:
                        self._jobs.pop(key, None)
            self._jobs[job_id] = record

        def emit(message: str) -> None:
            with self._lock:
                record["events"].append({"ts": utc_now_iso(), "type": "progress", "message": str(message)})
                record["updated_at"] = utc_now_iso()
                cond.notify_all()

        def worker() -> None:
            try:
                result = fn(emit)
            except WikiError as exc:
                with self._lock:
                    record["status"] = "error"
                    record["error"] = {
                        "error_code": exc.error_code,
                        "message": exc.message,
                        "repair_hints": exc.repair_hints,
                    }
                    record["events"].append({"ts": utc_now_iso(), "type": "error", "message": exc.message})
                    record["updated_at"] = utc_now_iso()
                    cond.notify_all()
            except Exception as exc:
                with self._lock:
                    record["status"] = "error"
                    record["error"] = {"error_code": "INTERNAL_ERROR", "message": str(exc), "repair_hints": {}}
                    record["events"].append({"ts": utc_now_iso(), "type": "error", "message": str(exc)})
                    record["updated_at"] = utc_now_iso()
                    cond.notify_all()
            else:
                with self._lock:
                    record["status"] = "done"
                    record["result"] = result
                    record["events"].append({"ts": utc_now_iso(), "type": "done", "message": f"Completed {kind}"})
                    record["updated_at"] = utc_now_iso()
                    cond.notify_all()

        thread = threading.Thread(target=worker, daemon=True, name=f"transfolio-{job_id}")
        thread.start()
        return self.snapshot(job_id) or {"job_id": job_id, "status": "running"}

    def snapshot(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._jobs.get(job_id)
            if rec is None:
                return None
            return {k: v for k, v in rec.items() if not k.startswith("_")}

    def iter_sse(self, job_id: str, *, poll_timeout: float = 15.0):
        idx = 0
        while True:
            with self._lock:
                rec = self._jobs.get(job_id)
                if rec is None:
                    yield ("error", {"message": f"Unknown job: {job_id}"})
                    return
                events = rec["events"][idx:]
                idx += len(events)
                status = rec["status"]
                result = rec["result"]
                error = rec["error"]
                cond = rec["_cond"]
                if not events and status == "running":
                    cond.wait(timeout=poll_timeout)
                    continue
            for ev in events:
                yield ("progress", ev)
            if status == "done":
                yield ("done", {"job_id": job_id, "status": "done", "result": result})
                return
            if status == "error":
                yield ("error", {"job_id": job_id, "status": "error", "error": error})
                return


class TransFolioWebServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        vault: Vault,
        *,
        auth_token: str | None = None,
        ui_dir: Path | None = None,
    ) -> None:
        self.vault = vault
        self.auth_token = auth_token or secrets.token_urlsafe(24)
        self.ui_dir = (ui_dir or ui_assets_dir()).resolve()
        self.jobs = JobManager()
        super().__init__(server_address, _CompanionHandler)

    @property
    def base_url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"


def _list_all_source_briefs(vault: Vault) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if not vault.source_registry_dir.is_dir():
        return items
    for reg_file in sorted(vault.source_registry_dir.glob("*.json")):
        brief = load_source_brief(vault, reg_file.stem)
        if not brief:
            continue
        ver = brief["version"]
        cover = vault.sources_dir / brief["source_id"] / ver / "visuals" / "cover.jpg"
        brief["has_cover"] = cover.is_file()
        brief["has_translation"] = (vault.library_dir / brief["source_id"] / ver / "translation.md").is_file()
        items.append(brief)
    items.sort(key=lambda r: (r.get("captured_at") or "", r["source_id"]), reverse=True)
    return items


def _topic_history(vault: Vault, topic_id: str, limit: int = 8) -> list[dict[str, Any]]:
    rel = f"wiki/{topic_id}.md"
    proc = run_git(
        vault.root,
        ["log", f"-n{limit}", "--format=%H\t%cI\t%s", "--", rel],
        check=False,
    )
    if proc.returncode != 0:
        return []
    rows: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3:
            rows.append({"commit": parts[0], "short": parts[0][:10], "date": parts[1], "subject": parts[2]})
    return rows


def _read_artifact_payload(vault: Vault, source_id: str, kind: str, version: str | None) -> dict[str, Any]:
    brief = load_source_brief(vault, _component(source_id))
    if not brief:
        raise WikiError(ErrorCode.SOURCE_NOT_FOUND, f"Source '{source_id}' not found.")
    ver = _component(version) if version else brief["version"]
    mapping = {
        "digest": ("digest.md", "validation.json"),
        "polished": ("polished.md", "polish_validation.json"),
        "skim": ("skim.md", None),
        "translation": ("translation.md", "translation_validation.json"),
    }
    if kind not in mapping:
        raise WikiError(ErrorCode.INVALID_INPUT, f"Unsupported artifact kind: {kind}")
    fname, val_name = mapping[kind]
    target = vault.checked_path(vault.library_dir / brief["source_id"] / ver / fname)
    if not target.is_file():
        return {"exists": False, "source_id": brief["source_id"], "version": ver, "kind": kind}
    validation = None
    if val_name:
        vpath = vault.checked_path(vault.library_dir / brief["source_id"] / ver / val_name)
        if vpath.is_file():
            try:
                validation = json.loads(vpath.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                validation = None
    return {
        "exists": True,
        "source_id": brief["source_id"],
        "version": ver,
        "kind": kind,
        "path": vault.relpath(target),
        "markdown": target.read_text(encoding="utf-8", errors="replace"),
        "validation": validation,
    }


def _open_vault_externally(vault: Vault, target: str) -> dict[str, Any]:
    if sys.platform == "darwin":
        if target == "obsidian":
            uri = f"obsidian://open?path={urllib.parse.quote(str(vault.root))}"
            subprocess.Popen(["open", uri], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {"opened": "obsidian", "uri": uri}
        subprocess.Popen(["open", str(vault.root)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"opened": "finder", "path": str(vault.root)}
    if shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", str(vault.root)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"opened": "file_manager", "path": str(vault.root)}
    return {"opened": None, "path": str(vault.root)}


class _CompanionHandler(BaseHTTPRequestHandler):
    server: TransFolioWebServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _allowed_hosts(self) -> set[str]:
        port = self.server.server_address[1]
        return {f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1", "localhost"}

    def _verify_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        return host in self._allowed_hosts()

    def _verify_mutation_auth(self) -> bool:
        token = (self.headers.get("X-TransFolio-Token") or "").strip()
        if not token or not secrets.compare_digest(token, self.server.auth_token):
            return False
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            parsed = urllib.parse.urlsplit(origin)
            port = self.server.server_address[1]
            if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"} or parsed.port != port:
                return False
        return True

    def _send_bytes(
        self,
        body: bytes,
        *,
        status: int = 200,
        content_type: str = "application/json; charset=utf-8",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, payload: dict[str, Any], *, status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(raw, status=status)

    def _send_error_json(self, code: str, message: str, *, status: int = 400, hints: dict[str, Any] | None = None) -> None:
        self._send_json(
            {"ok": False, "error_code": code, "message": message, "repair_hints": hints or {}},
            status=status,
        )

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length") or "0"
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise WikiError(ErrorCode.INVALID_INPUT, "Invalid Content-Length.") from exc
        if length < 0 or length > MAX_BODY_BYTES:
            raise WikiError(ErrorCode.INVALID_INPUT, "Request body exceeds allowed size.")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise WikiError(ErrorCode.INVALID_INPUT, f"Invalid JSON body: {exc}") from exc
        if not isinstance(parsed, dict):
            raise WikiError(ErrorCode.INVALID_INPUT, "Request body must be a JSON object.")
        return parsed

    def _serve_static(self, rel_path: str) -> None:
        if rel_path in {"", "/"}:
            target = (self.server.ui_dir / "index.html").resolve()
            if not target.is_file():
                self._send_error_json("NOT_FOUND", "UI bundle index.html is missing.", status=404)
                return
            html = target.read_text(encoding="utf-8")
            token_meta = f'<meta name="transfolio-token" content="{self.server.auth_token}" />'
            html = html.replace("</head>", f"  {token_meta}\n</head>", 1)
            self._send_bytes(html.encode("utf-8"), content_type="text/html; charset=utf-8")
            return

        cleaned = rel_path.lstrip("/")
        if ".." in Path(cleaned).parts:
            self._send_error_json(ErrorCode.SCOPE_VIOLATION, "Invalid static path.", status=403)
            return
        target = (self.server.ui_dir / cleaned).resolve()
        if not target.is_relative_to(self.server.ui_dir) or not target.is_file():
            self._send_error_json("NOT_FOUND", f"Asset not found: {cleaned}", status=404)
            return
        ctype, _ = mimetypes.guess_type(str(target))
        if target.suffix == ".js":
            ctype = "application/javascript; charset=utf-8"
        elif target.suffix == ".css":
            ctype = "text/css; charset=utf-8"
        elif target.suffix == ".svg":
            ctype = "image/svg+xml"
        self._send_bytes(target.read_bytes(), content_type=ctype or "application/octet-stream")

    def _handle_sse(self, job_id: str) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            for event_name, payload in self.server.jobs.iter_sse(job_id):
                chunk = f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_GET(self) -> None:
        if not self._verify_host():
            self._send_error_json("FORBIDDEN_HOST", "Only loopback 127.0.0.1/localhost requests are allowed.", status=403)
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        def q1(key: str, default: Any = None) -> Any:
            return (query.get(key) or [default])[0]

        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        vault = self.server.vault
        try:
            if path == "/api/health":
                self._send_json({"ok": True, "version": __version__, "vault": str(vault.root)})
                return

            if path == "/api/bootstrap":
                pref_lang, lang_cfg = read_preferred_language(vault)
                autonomy, aut_cfg = read_autonomy_mode(vault)
                cfg = read_vault_config(vault)
                rt = cfg.get("runtime") if isinstance(cfg.get("runtime"), dict) else {}
                model_st = get_model_status(vault, probe_timeout=0.8)
                # Annotate cloud api_key_env availability without exposing any secret value!
                for slot_cfg in (model_st.get("slots") or {}).values():
                    if isinstance(slot_cfg, dict) and slot_cfg.get("api_key_env"):
                        slot_cfg["api_key_env_set"] = bool(os.environ.get(str(slot_cfg["api_key_env"]), "").strip())
                self._send_json(
                    {
                        "ok": True,
                        "data": {
                            "version": __version__,
                            "status": vault_status(vault),
                            "config": {
                                "preferred_language": pref_lang,
                                "preferred_language_configured": lang_cfg,
                                "autonomy_mode": autonomy,
                                "autonomy_mode_configured": aut_cfg,
                                "runtime_backend": rt.get("backend", "auto"),
                                "pi_model": rt.get("pi_model"),
                            },
                            "dream_config": read_dream_config(vault),
                            "pi_runtime": detect_pi_runtime(),
                            "models": model_st,
                            "asr": asr_status(vault=vault, log_lines=5),
                            "subscriptions": list_subscriptions(vault),
                            "briefing_keys": {
                                "daily": _issue_keys(vault, "daily")[:30],
                                "weekly": _issue_keys(vault, "weekly")[:12],
                            },
                        },
                    }
                )
                return

            if path == "/api/briefing":
                period = q1("period", "daily")
                date_val = q1("date")
                week_val = q1("week")
                show_skipped = q1("show_skipped", "1") in {"1", "true", "yes"}
                data = show_briefing(
                    vault,
                    period=period,
                    date_value=date_val,
                    week_value=week_val,
                    show_skipped=show_skipped,
                )
                markdown = ""
                highlights: list[dict[str, Any]] = []
                if data.get("exists") and data.get("index_path"):
                    issue_file = vault.checked_path(vault.root / data["index_path"])
                    if issue_file.is_file():
                        markdown = issue_file.read_text(encoding="utf-8", errors="replace")
                    ir = _read_issue(vault, str(data.get("period") or period), str(data.get("key") or ""))
                    if isinstance(ir, dict):
                        raw_items = list((ir.get("items") or {}).values()) if isinstance(ir.get("items"), dict) else []
                        picks = ir.get("top_picks") if isinstance(ir.get("top_picks"), list) else []
                        seen_refs: set[str] = set()
                        for item in [*picks, *raw_items]:
                            if not isinstance(item, dict):
                                continue
                            sid = item.get("source_id")
                            ver = item.get("version")
                            ref = f"{sid}@{ver}"
                            if not sid or not ver or ref in seen_refs:
                                continue
                            seen_refs.add(ref)
                            cover_exists = bool(item.get("cover_path"))
                            highlights.append(
                                {
                                    "source_id": sid,
                                    "version": ver,
                                    "title": item.get("title") or sid,
                                    "category": item.get("category") or "article",
                                    "channel": item.get("channel") or "",
                                    "overall_score": item.get("overall_score"),
                                    "decision": item.get("decision"),
                                    "one_liner": item.get("one_liner") or "",
                                    "summary": item.get("summary") or "",
                                    "points": item.get("points") or [],
                                    "featured_quote": item.get("featured_quote"),
                                    "has_digest": bool(item.get("digest_path")),
                                    "has_polished": bool(item.get("polished_path")),
                                    "has_skim": bool(item.get("skim_path")),
                                    "cover_url": f"/api/cover/{urllib.parse.quote(str(sid))}/{urllib.parse.quote(str(ver))}" if cover_exists else None,
                                    "original_url": item.get("original_url"),
                                    "privacy_scope": item.get("privacy_scope") or "public",
                                    "is_top_pick": ref in {f"{p.get('source_id')}@{p.get('version')}" for p in picks if isinstance(p, dict)},
                                }
                            )
                self._send_json(
                    {
                        "ok": True,
                        "data": {
                            **data,
                            "markdown": markdown,
                            "highlights": highlights,
                            "available_keys": {
                                "daily": _issue_keys(vault, "daily")[:30],
                                "weekly": _issue_keys(vault, "weekly")[:12],
                            },
                        },
                    }
                )
                return

            if path == "/api/review-file":
                rel = str(q1("path") or "").strip().lstrip("/")
                if not rel or not rel.endswith(".md"):
                    raise WikiError(ErrorCode.INVALID_INPUT, "Expected a review Markdown path under reviews/.")
                target = vault.checked_path(vault.root / rel)
                if not target.is_relative_to(vault.reviews_dir.resolve()) or not target.is_file():
                    raise WikiError(ErrorCode.SOURCE_NOT_FOUND, f"Review file not found: {rel}")
                self._send_json(
                    {
                        "ok": True,
                        "data": {
                            "path": vault.relpath(target),
                            "review_markdown": target.read_text(encoding="utf-8", errors="replace"),
                        },
                    }
                )
                return

            if path == "/api/topics":
                self._send_json(
                    {
                        "ok": True,
                        "data": {
                            "topics": list_topics(vault),
                            "pending_proposals": list_proposals(vault, status="pending"),
                            "recent_published": list_proposals(vault, status="published")[:15],
                            "lint": lint_vault(vault),
                        },
                    }
                )
                return

            if path.startswith("/api/topics/"):
                tid = urllib.parse.unquote(path[len("/api/topics/") :]).strip("/")
                data = show_topic(vault, tid)
                data["history"] = _topic_history(vault, tid)
                self._send_json({"ok": True, "data": data})
                return

            if path.startswith("/api/proposals/") and path.endswith("/review"):
                parts = path[len("/api/proposals/") : -len("/review")].strip("/").split("/")
                if len(parts) != 2 or not parts[1].isdigit():
                    raise WikiError(ErrorCode.INVALID_INPUT, "Expected /api/proposals/<proposal_id>/<revision>/review")
                prop_id, rev = parts[0], int(parts[1])
                reviewed = review_proposal(vault, prop_id, revision=rev)
                rev_file = vault.checked_path(vault.root / reviewed["review_md_path"])
                review_md = rev_file.read_text(encoding="utf-8", errors="replace") if rev_file.is_file() else ""
                self._send_json({"ok": True, "data": {**reviewed, "review_markdown": review_md}})
                return

            if path == "/api/sources":
                self._send_json({"ok": True, "data": {"sources": _list_all_source_briefs(vault)}})
                return

            if path.startswith("/api/sources/") and path.endswith("/evidence"):
                sid = urllib.parse.unquote(path[len("/api/sources/") : -len("/evidence")]).strip("/")
                ver = q1("version")
                around = q1("around_line")
                max_lines = max(20, min(400, int(q1("max_lines", "140"))))
                if around and str(around).isdigit():
                    start_line = max(1, int(around) - 25)
                else:
                    start_line = max(1, int(q1("start_line", "1")))
                data = read_source_evidence(vault, sid, version=ver, start_line=start_line, max_lines=max_lines)
                self._send_json({"ok": True, "data": data})
                return

            if path.startswith("/api/sources/") and path.endswith("/artifact"):
                sid = urllib.parse.unquote(path[len("/api/sources/") : -len("/artifact")]).strip("/")
                kind = str(q1("kind", "digest"))
                ver = q1("version")
                self._send_json({"ok": True, "data": _read_artifact_payload(vault, sid, kind, ver)})
                return

            if path.startswith("/api/cover/"):
                parts = [urllib.parse.unquote(p) for p in path[len("/api/cover/") :].strip("/").split("/")]
                if len(parts) != 2:
                    self._send_error_json("NOT_FOUND", "Invalid cover path.", status=404)
                    return
                sid, ver = _component(parts[0]), _component(parts[1])
                cover = vault.checked_path(vault.sources_dir / sid / ver / "visuals" / "cover.jpg")
                if not cover.is_file():
                    self._send_error_json("NOT_FOUND", "Cover not found.", status=404)
                    return
                self._send_bytes(cover.read_bytes(), content_type="image/jpeg")
                return

            if path == "/api/feeds":
                self._send_json({"ok": True, "data": {"subscriptions": list_subscriptions(vault)}})
                return

            if path == "/api/dream/scan":
                days_raw = q1("days")
                data = scan_dream_candidates(
                    vault,
                    days=int(days_raw) if days_raw is not None and str(days_raw).isdigit() else None,
                )
                self._send_json({"ok": True, "data": data})
                return

            if path.startswith("/api/jobs/") and path.endswith("/stream"):
                job_id = path[len("/api/jobs/") : -len("/stream")].strip("/")
                self._handle_sse(job_id)
                return

            if path.startswith("/api/jobs/"):
                job_id = path[len("/api/jobs/") :].strip("/")
                snap = self.server.jobs.snapshot(job_id)
                if snap is None:
                    self._send_error_json("NOT_FOUND", f"Unknown job: {job_id}", status=404)
                    return
                self._send_json({"ok": True, "data": snap})
                return

            self._send_error_json("NOT_FOUND", f"Unknown API endpoint: {path}", status=404)
        except WikiError as exc:
            status = 404 if exc.error_code == ErrorCode.SOURCE_NOT_FOUND else 400
            self._send_error_json(exc.error_code, exc.message, status=status, hints=exc.repair_hints)
        except (OSError, ValueError) as exc:
            self._send_error_json(ErrorCode.INVALID_INPUT, str(exc), status=400)

    def do_POST(self) -> None:
        if not self._verify_host():
            self._send_error_json("FORBIDDEN_HOST", "Only loopback 127.0.0.1/localhost requests are allowed.", status=403)
            return
        if not self._verify_mutation_auth():
            self._send_error_json("FORBIDDEN", "Missing or invalid X-TransFolio-Token or Origin.", status=403)
            return

        path = urllib.parse.urlsplit(self.path).path
        vault = self.server.vault
        try:
            body = self._read_json_body()

            if path == "/api/briefing/build":
                data = build_briefing(
                    vault,
                    period=body.get("period") or "daily",
                    date_value=body.get("date"),
                    week_value=body.get("week"),
                    force=body.get("force") is True,
                    include_captured=bool(body.get("include_captured", True)),
                    deterministic=True,
                )
                self._send_json({"ok": True, "data": data})
                return

            if path == "/api/capture":
                url = str(body.get("url") or "").strip()
                if not url:
                    raise WikiError(ErrorCode.INVALID_INPUT, "Provide a URL to capture.")
                asr_name = str(body.get("asr") or "auto")
                episode = body.get("episode")
                local_only = bool(body.get("local_only", False))

                def work(emit: Callable[[str], None]) -> Any:
                    adapter = resolve_asr_adapter(asr_name, vault=vault)
                    return capture_url(
                        vault,
                        url,
                        asr_adapter=adapter,
                        episode_hint=episode,
                        local_only=local_only,
                        progress_fn=emit,
                    )

                self._send_json({"ok": True, "data": self.server.jobs.start("capture", work)})
                return

            if path == "/api/import":
                filename = Path(str(body.get("filename") or "upload.md")).name
                raw_b64 = str(body.get("content_base64") or "")
                kind = str(body.get("kind") or ("paper" if filename.lower().endswith(".pdf") else "article"))
                title = body.get("title") or Path(filename).stem
                for field in ("local_only", "public_safe"):
                    if field in body and not isinstance(body[field], bool):
                        raise WikiError(ErrorCode.INVALID_INPUT, f"{field} must be a boolean.")
                public_safe = body.get("public_safe", False)
                if public_safe and body.get("local_only", False):
                    raise WikiError(ErrorCode.INVALID_INPUT, "local_only and public_safe cannot both be true.")
                if not raw_b64:
                    raise WikiError(ErrorCode.INVALID_INPUT, "Missing file content_base64.")
                file_bytes = base64.b64decode(raw_b64)

                def work(emit: Callable[[str], None]) -> Any:
                    emit(f"Importing {filename} ({len(file_bytes) // 1024} KB)...")
                    with tempfile.TemporaryDirectory(prefix="transfolio-upload-") as tmp:
                        tmp_file = Path(tmp) / filename
                        tmp_file.write_bytes(file_bytes)
                        return import_local_file(
                            vault,
                            tmp_file,
                            kind=kind,
                            title=str(title),
                            public_safe=public_safe,
                            local_only=not public_safe,
                        )

                self._send_json({"ok": True, "data": self.server.jobs.start("import", work)})
                return

            if path == "/api/dream/scan":
                ai_router = body.get("ai_router") is True
                backend = body.get("backend")
                days = body.get("days")

                def work(emit: Callable[[str], None]) -> Any:
                    emit("Scanning rule triggers and semantic clusters..." if ai_router else "Scanning rule triggers...")
                    return scan_dream_candidates(
                        vault,
                        days=int(days) if isinstance(days, int) else None,
                        use_ai_router=ai_router,
                        backend=backend,
                    )

                self._send_json({"ok": True, "data": self.server.jobs.start("dream_scan", work)})
                return

            if path == "/api/dream/run":
                max_topics = body.get("max_topics")
                topic_id = body.get("topic_id")
                ai_router = body.get("ai_router") is True
                if "dry_run" in body and not isinstance(body["dry_run"], bool):
                    raise WikiError(ErrorCode.INVALID_INPUT, "dry_run must be a boolean.")
                dry_run = body.get("dry_run") is True
                include_new = body.get("include_new_topics")
                backend = body.get("backend")
                pi_model = body.get("pi_model")
                build_brief = body.get("build_briefing") is True
                if topic_id is not None:
                    if not isinstance(topic_id, str):
                        raise WikiError(ErrorCode.INVALID_INPUT, "topic_id must be a string.")
                    validate_topic_id(topic_id)
                    if ai_router:
                        raise WikiError(ErrorCode.INVALID_INPUT, "Single-topic Dreaming uses rule candidates.")

                def work(emit: Callable[[str], None]) -> Any:
                    return run_auto_dream(
                        vault,
                        max_topics=max_topics if type(max_topics) is int else None,
                        topic_id=topic_id,
                        use_ai_router=ai_router,
                        include_new_topics=include_new if isinstance(include_new, bool) else None,
                        backend=backend,
                        pi_model=pi_model,
                        dry_run=dry_run,
                        auto_publish=body.get("publish") is True,
                        build_briefing_after=build_brief,
                        progress_fn=emit,
                    )

                self._send_json({"ok": True, "data": self.server.jobs.start("dream_run", work)})
                return

            if path == "/api/synthesize":
                topic_id = str(body.get("topic_id") or "").strip()
                title = str(body.get("title") or "").strip()
                source_ids = [str(s) for s in (body.get("source_ids") or []) if str(s).strip()]
                page_type = str(body.get("page_type") or "synthesis")
                focus = str(body.get("focus") or "")
                backend = body.get("backend")
                pi_model = body.get("pi_model")
                if not topic_id or not title or not source_ids:
                    raise WikiError(ErrorCode.INVALID_INPUT, "topic_id, title, and source_ids are required.")

                def work(emit: Callable[[str], None]) -> Any:
                    return run_topic_synthesis(
                        vault,
                        topic_id,
                        source_ids,
                        title=title,
                        page_type=page_type,
                        focus=focus,
                        backend=backend,
                        pi_model=pi_model,
                        auto_publish=body.get("publish") is True,
                        progress_fn=emit,
                    )

                self._send_json({"ok": True, "data": self.server.jobs.start("synthesize", work)})
                return

            if path == "/api/ask":
                question = str(body.get("question") or "").strip()
                mode = str(body.get("mode") or "qa")
                include_sources = body.get("include_sources", False)
                if not isinstance(include_sources, bool):
                    raise WikiError(ErrorCode.INVALID_INPUT, "include_sources must be a boolean.")
                backend = body.get("backend")
                pi_model = body.get("pi_model")
                if not question:
                    raise WikiError(ErrorCode.INVALID_INPUT, "Question is required.")

                def work(emit: Callable[[str], None]) -> Any:
                    return run_grounded_qa(
                        vault,
                        question,
                        mode=mode,
                        include_sources=include_sources,
                        backend=backend,
                        pi_model=pi_model,
                        progress_fn=emit,
                    )

                self._send_json({"ok": True, "data": self.server.jobs.start("ask", work)})
                return

            if path == "/api/revert":
                confirm = body.get("confirm") is True
                cancel = body.get("cancel") is True
                if confirm or cancel:
                    prop_id = str(body.get("proposal_id") or "")
                    rev = int(body.get("revision") or 1)
                    seal = str(body.get("seal_sha256") or "")
                    if confirm == cancel or not prop_id or (confirm and not seal):
                        raise WikiError(ErrorCode.INVALID_INPUT, "Choose confirm or cancel and provide proposal_id and, to confirm, seal_sha256.")
                    prop, _ = load_proposal(vault, prop_id, rev)
                    if prop.get("operation") != "revert":
                        raise WikiError(ErrorCode.INVALID_INPUT, "This revision is not a revert proposal.")
                    if confirm:
                        res = publish_proposal(vault, prop_id, rev, seal)
                    elif prop["status"] == "rejected":
                        res = prop
                    else:
                        res = reject_proposal(vault, prop_id, rev, reason="Cancelled in Companion UI")
                    self._send_json({"ok": True, "data": res})
                    return
                commit = str(body.get("commit") or "").strip()
                reason = body.get("reason")
                if not commit:
                    raise WikiError(ErrorCode.INVALID_INPUT, "commit SHA is required.")
                proposal = create_revert_proposal(vault, commit, reason=str(reason) if reason else None)
                self._send_json({"ok": True, "data": proposal})
                return

            if path == "/api/proposals/decision":
                action = str(body.get("action") or "")
                prop_id = str(body.get("proposal_id") or "")
                rev = int(body.get("revision") or 1)
                if action == "publish":
                    prop, _ = load_proposal(vault, prop_id, rev)
                    res = publish_proposal(vault, prop_id, rev, prop["seal_sha256"])
                elif action == "reject":
                    res = reject_proposal(vault, prop_id, rev, reason=str(body.get("reason") or "Rejected in UI"))
                else:
                    raise WikiError(ErrorCode.INVALID_INPUT, "action must be publish or reject.")
                self._send_json({"ok": True, "data": res})
                return

            if path == "/api/feeds/add":
                url = body.get("url")
                topic = body.get("topic") or body.get("query")
                data = add_subscription(
                    vault,
                    url=str(url) if url else None,
                    query=str(topic) if topic else None,
                    include_shorts=bool(body.get("include_shorts", False)),
                )
                self._send_json({"ok": True, "data": data})
                return

            if path == "/api/feeds/remove":
                sub_id = str(body.get("sub_id") or "")
                self._send_json({"ok": True, "data": remove_subscription(vault, sub_id)})
                return

            if path == "/api/feeds/episodes":
                url = str(body.get("url") or "").strip()
                limit = max(1, min(30, int(body.get("limit") or 10)))
                include_shorts = bool(body.get("include_shorts", False))
                self._send_json({"ok": True, "data": list_episodes(vault, url, limit=limit, include_shorts=include_shorts)})
                return

            if path == "/api/feeds/policy":
                sub_id = str(body.get("sub_id") or "")
                mode = body.get("mode")
                self._send_json({"ok": True, "data": update_subscription_policy(vault, sub_id, mode=mode)})
                return

            if path == "/api/feeds/sync":
                run_dream = body.get("dream") is True
                build_brief = bool(body.get("build_briefing", True))
                sub_id = body.get("sub_id") or None

                def work(emit: Callable[[str], None]) -> Any:
                    emit("Syncing subscriptions...")
                    return sync_subscriptions(
                        vault,
                        sub_id=sub_id,
                        staged=True,
                        include_clippings=True,
                        build_briefing=build_brief,
                        run_dream=run_dream,
                        dream_ai_router=body.get("dream_ai_router") is True,
                        dream_backend=body.get("dream_backend"),
                    )

                self._send_json({"ok": True, "data": self.server.jobs.start("feed_sync", work)})
                return

            if path == "/api/config":
                updated: dict[str, Any] = {}
                if body.get("preferred_language"):
                    updated["preferred_language"] = write_preferred_language(vault, str(body["preferred_language"]))
                if body.get("autonomy_mode"):
                    updated["autonomy_mode"] = write_autonomy_mode(vault, str(body["autonomy_mode"]))
                if any(k in body for k in ("runtime_backend", "pi_model", "dream_max_per_run", "dream_use_ai_router", "dream_include_new_topics")):
                    updated["dream"] = configure_dream(
                        vault,
                        max_topics_per_run=body.get("dream_max_per_run"),
                        use_ai_router=body.get("dream_use_ai_router"),
                        include_new_topics=body.get("dream_include_new_topics"),
                        backend=body.get("runtime_backend"),
                        pi_model=body.get("pi_model"),
                    )
                if isinstance(body.get("model_slot"), dict):
                    ms = body["model_slot"]
                    updated["model_slot"] = configure_model_slot(
                        vault,
                        slot=str(ms.get("slot") or "llm_strong"),
                        provider=ms.get("provider"),
                        endpoint=ms.get("endpoint") or None,
                        model=ms.get("model") or None,
                        api_key_env=ms.get("api_key_env") or None,
                    )
                self._send_json({"ok": True, "data": updated})
                return

            if path == "/api/open-vault":
                target = str(body.get("target") or "obsidian")
                self._send_json({"ok": True, "data": _open_vault_externally(vault, target)})
                return

            self._send_error_json("NOT_FOUND", f"Unknown API endpoint: {path}", status=404)
        except WikiError as exc:
            self._send_error_json(exc.error_code, exc.message, status=400, hints=exc.repair_hints)
        except (OSError, ValueError) as exc:
            self._send_error_json(ErrorCode.INVALID_INPUT, str(exc), status=400)


def _pick_port(host: str, preferred: int) -> int:
    for candidate in (preferred, *(preferred + i for i in range(1, 20))):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host, candidate))
                return candidate
            except OSError:
                continue
    return 0


def start_companion_server(
    vault: Vault,
    *,
    host: str = DEFAULT_UI_HOST,
    port: int = DEFAULT_UI_PORT,
    auto_port: bool = True,
    open_browser: bool = True,
    print_fn: Callable[[str], None] = print,
) -> TransFolioWebServer:
    """Create and bind the loopback Companion Web UI server."""
    if host not in {"127.0.0.1", "localhost"}:
        raise WikiError(
            ErrorCode.INVALID_INPUT,
            f"Refusing to bind Companion UI to non-loopback host {host!r}; only 127.0.0.1/localhost is allowed.",
        )
    actual_port = _pick_port(host, port) if (auto_port and port != 0) else port
    server = TransFolioWebServer((host, actual_port), vault)
    url = server.base_url
    print_fn(f"TransFolio Companion UI running at {url}")
    print_fn(f"Vault: {vault.root}")
    print_fn("Press Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.25, lambda: webbrowser.open(url)).start()
    return server


def serve_companion_ui(
    vault: Vault,
    *,
    host: str = DEFAULT_UI_HOST,
    port: int = DEFAULT_UI_PORT,
    open_browser: bool = True,
) -> int:
    server = start_companion_server(vault, host=host, port=port, open_browser=open_browser)
    try:
        server.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
