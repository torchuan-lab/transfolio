"""Create a public-safe synthetic TransFolio demonstration Vault."""
from __future__ import annotations

import json
import shutil
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any

from .capture import import_local_file
from .digest import validate_digest
from .dream import prepare_dream
from .errors import ErrorCode, WikiError
from .installer import default_attachments_path
from .proposals import prepare_ingest, seal_proposal
from .publish import publish_proposal
from .vault import init_vault, load_vault, run_git

PAPER = """# Quantization throughput study\n\nQuantization retained 98.4 percent of accuracy at batch size 32.\nAt batch size 1, 4-bit inference processed 41 tokens per second, compared with 29 tokens per second for 8-bit inference.\nThe batch-size-32 throughput was 612 tokens per second on one accelerator.\n"""
VTT = """WEBVTT\n\n00:00:01.000 --> 00:00:08.000\n[S01]: The throughput result applies to the 32-item batch.\n\n00:00:08.000 --> 00:00:18.000\n[S02]: Calibration reduced latency after we measured representative activations.\n\n00:00:18.000 --> 00:00:28.000\n[S01]: We used a single device and fixed the calibration set.\n"""
CHALLENGE = "# Batch-size replication\n\nAt batch size 32, accuracy dropped to 91.2 percent without activation smoothing.\n"
DEMO_MARKER_REL = Path(".knowledge-wiki") / "demo-marker.json"
DEMO_ATTACHMENTS_MARKER_NAME = ".transfolio-demo-attachments.json"


def _has_demo_marker(marker_path: Path) -> bool:
    try:
        if not marker_path.is_file() or marker_path.resolve() != marker_path:
            return False
        marker_data = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(marker_data, dict) and marker_data.get("managed_by") == "transfolio-demo"


def _move_to_demo_backup(path: Path) -> Path:
    backup = Path(tempfile.mkdtemp(prefix=f"{path.name}.backup-", dir=path.parent))
    try:
        path.rename(backup)
    except OSError:
        with suppress(OSError):
            backup.rmdir()
        raise
    return backup


def _restore_demo_backup(backup: Path, original: Path) -> None:
    original.mkdir()
    try:
        backup.rename(original)
    except OSError:
        with suppress(OSError):
            original.rmdir()
        raise


def _demo_recovery_hints(backup_paths: dict[str, str]) -> dict[str, Any]:
    if not backup_paths:
        return {}
    return {
        "backup_paths": backup_paths,
        "restore_action": "Move any new directories aside and return the backups to their original paths.",
    }


def create_demo_vault(target_dir: Path, *, force: bool = False) -> dict[str, Any]:
    target_dir = target_dir.expanduser()
    if target_dir.is_symlink():
        raise WikiError(ErrorCode.INVALID_INPUT, f"Demo Vault path is a symlink: {target_dir}")
    root = target_dir.resolve()
    attachments = default_attachments_path(root)
    if attachments.is_symlink() or root.is_relative_to(attachments) or attachments.is_relative_to(root):
        raise WikiError(ErrorCode.INVALID_INPUT, f"Unsafe demo attachments path: {attachments}")
    root_non_empty = root.exists() and any(root.iterdir())
    attachments_non_empty = attachments.exists() and any(attachments.iterdir())
    if root_non_empty:
        if not force:
            raise WikiError(ErrorCode.INVALID_INPUT, f"Target directory is not empty: {root}", repair_hints={"action": "Pass --force to recreate an existing demo Vault or specify a different directory."})
        if not _has_demo_marker(root / DEMO_MARKER_REL):
            raise WikiError(ErrorCode.INVALID_INPUT, f"Refusing to overwrite non-demo directory with --force: {root}", repair_hints={"action": "Choose a new empty directory for `folio demo`; --force only recreates Vaults created by `folio demo`."})

    if attachments_non_empty:
        if not _has_demo_marker(attachments / DEMO_ATTACHMENTS_MARKER_NAME):
            raise WikiError(ErrorCode.INVALID_INPUT, f"Refusing to reuse or overwrite unmanaged attachments directory: {attachments}", repair_hints={"action": "Choose a different target path so companion attachments do not collide with existing user files."})
        elif not force:
            raise WikiError(ErrorCode.INVALID_INPUT, f"Companion demo attachments directory is not empty: {attachments}", repair_hints={"action": "Pass --force to recreate the demo Vault and its attachments, or choose a different path."})

    backup_paths: dict[str, str] = {}
    try:
        if root_non_empty:
            backup_paths["vault"] = str(_move_to_demo_backup(root))
        if attachments_non_empty:
            backup_paths["attachments"] = str(_move_to_demo_backup(attachments))
    except OSError as exc:
        if "vault" in backup_paths:
            with suppress(OSError):
                _restore_demo_backup(Path(backup_paths["vault"]), root)
                del backup_paths["vault"]
        raise WikiError(ErrorCode.INVALID_INPUT, f"Could not back up demo directories: {exc}",
                        repair_hints=_demo_recovery_hints(backup_paths)) from exc
    try:
        result = _populate_demo_vault(root, attachments)
    except Exception as exc:
        if not backup_paths:
            raise
        hints = _demo_recovery_hints(backup_paths)
        if isinstance(exc, WikiError):
            exc.repair_hints = {**exc.repair_hints, **hints}
            raise
        raise WikiError(ErrorCode.INVALID_INPUT, f"Could not rebuild demo: {exc}", repair_hints=hints) from exc
    if backup_paths:
        result["backup_paths"] = backup_paths
    return result


def _populate_demo_vault(root: Path, attachments: Path) -> dict[str, Any]:
    for path in (root, attachments):
        if path.is_symlink() or (path.exists() and any(path.iterdir())):
            raise WikiError(ErrorCode.INVALID_INPUT, f"Demo directory is already occupied: {path}")
    root.mkdir(parents=True, exist_ok=True)
    run_git(root, ["init", "-b", "main"])
    run_git(root, ["config", "user.name", "TransFolio Demo"])
    run_git(root, ["config", "user.email", "demo@transfolio.local"])
    init_vault(root, attachments_dir=attachments)
    marker_path = root / DEMO_MARKER_REL
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    marker_path.write_text(json.dumps({"managed_by": "transfolio-demo", "version": 1}, ensure_ascii=False) + "\n", encoding="utf-8")
    attachments_marker = attachments / DEMO_ATTACHMENTS_MARKER_NAME
    attachments_marker.write_text(json.dumps({"managed_by": "transfolio-demo", "version": 1}, ensure_ascii=False) + "\n", encoding="utf-8")
    exclude_path = root / ".git" / "info" / "exclude"
    with exclude_path.open("a", encoding="utf-8") as exclude_file:
        exclude_file.write("\n# TransFolio demo ownership marker\n/.knowledge-wiki/demo-marker.json\n")
    vault = load_vault(root)
    with tempfile.TemporaryDirectory() as td:
        temp = Path(td)
        paper_file = temp / "quantization.md"
        paper_file.write_text(PAPER, encoding="utf-8")
        transcript_file = temp / "quantization.vtt"
        transcript_file.write_text(VTT, encoding="utf-8")
        challenge_file = temp / "challenge.md"
        challenge_file.write_text(CHALLENGE, encoding="utf-8")
        paper = import_local_file(vault, paper_file, kind="paper", source_id="demo-quantization-paper", public_safe=True)
        podcast = import_local_file(vault, transcript_file, kind="transcript", source_id="demo-quantization-podcast", language="en", public_safe=True)
        digest_path = root / podcast["suggested_digest_path"]
        digest_path.parent.mkdir(parents=True, exist_ok=True)
        digest_content = (
            "# Quantization episode notes\n\n"
            f'[[{podcast["evidence_path"].removesuffix(".md")}|Original Transcript]]\n\n'
            "The episode reviews the batch-size-32 throughput condition "
            "(00:00:01–00:00:08), calibration latency (00:00:08–00:00:18), "
            "and the single-device setup (00:00:18–00:00:28).\n\n"
            "Coverage: SEG-0001, SEG-0002, SEG-0003.\n"
        )
        digest_path.write_text(digest_content, encoding="utf-8")
        digest = validate_digest(vault, podcast["source_id"], digest_path)
        if not digest["valid"]:
            raise WikiError(ErrorCode.INVALID_INPUT, "Generated demo digest did not validate", repair_hints={"errors": digest["errors"]})
        prep = prepare_ingest(vault, "local-inference", [paper["source_id"], podcast["source_id"]], title="Local Inference Quantization")
        staging = root / "library" / "_demo-staging"
        staging.mkdir(parents=True, exist_ok=True)
        candidate = staging / "candidate.md"
        summary = staging / "summary.md"
        candidate.write_text(f'''---\ntitle: "Local Inference Quantization"\nsummary: 4-bit throughput depends on batch size and calibration conditions.\ntags: [inference, quantization]\n---\n\nThe paper reports [S1]: "Quantization retained 98.4 percent of accuracy at batch size 32." | condition: batch_size=32\nThe episode states [S2]: "The throughput result applies to the 32-item batch."\n\n## Sources\n- [S1] `demo-quantization-paper` (`{paper["version"]}`): "Quantization retained 98.4 percent of accuracy at batch size 32." | condition: batch_size=32\n- [S2] `demo-quantization-podcast`: "The throughput result applies to the 32-item batch."\n''', encoding="utf-8")
        summary.write_text("Compare the reported accuracy and throughput conditions.\n", encoding="utf-8")
        sealed = seal_proposal(vault, prep["run_id"], candidate, summary)
        published = publish_proposal(vault, sealed["proposal_id"], 1, sealed["seal_sha256"])
        challenge = import_local_file(vault, challenge_file, kind="article", source_id="demo-batch-challenge", public_safe=True)
        dream = prepare_dream(vault, "local-inference", add_source_ids=[challenge["source_id"]])
        candidate.write_text(f'''---\ntitle: "Local Inference Quantization"\nsummary: Batch conditions bound quantization accuracy.\ntags: [inference, quantization]\n---\n\nThe published batch-size-32 result retains 98.4 percent accuracy [S1]. The episode also reports the 32-item batch condition [S2]. New replication evidence says [S3]: "At batch size 32, accuracy dropped to 91.2 percent without activation smoothing."\n\n## Sources\n- [S1] `demo-quantization-paper` (`{paper["version"]}`): "Quantization retained 98.4 percent of accuracy at batch size 32."\n- [S2] `demo-quantization-podcast`: "The throughput result applies to the 32-item batch."\n- [S3] `demo-batch-challenge`: "At batch size 32, accuracy dropped to 91.2 percent without activation smoothing."\n''', encoding="utf-8")
        summary.write_text("Add the replication boundary condition for activation smoothing.\n", encoding="utf-8")
        pending = seal_proposal(vault, dream["run_id"], candidate, summary)
        shutil.rmtree(staging)
    sources = [paper, podcast, challenge]
    return {
        "vault_path": str(root),
        "attachments_dir": str(attachments),
        "obsidian_open_path": str(root),
        "sources": [
            {
                "source_id": source["source_id"],
                "version": source["version"],
                "kind": source["kind"],
                "evidence_path": source["evidence_path"],
            }
            for source in sources
        ],
        "digest": {
            "path": digest["digest_path"],
            "valid": digest["valid"],
            "coverage_ratio": digest.get("coverage", {}).get("coverage_ratio"),
        },
        "published_topic": {
            "topic_id": "local-inference",
            "title": "Local Inference Quantization",
            "path": "wiki/local-inference.md",
            "git_head": published["published_commit"],
            "citation_count": len(published["verified_citations"]),
        },
        "pending_dream_proposal": {
            "proposal_id": pending["proposal_id"],
            "revision": pending["revision"],
            "seal_sha256": pending["seal_sha256"],
            "review_md_path": pending["review_md_path"],
            "dream_status": pending.get("dream_status", dream.get("dream_status")),
        },
        "try_commands": [
            f'folio --vault "{root}" status',
            f'folio --vault "{root}" topics',
            f'folio --vault "{root}" search quantization',
            f'folio --vault "{root}" show local-inference',
            f'folio --vault "{root}" review {pending["proposal_id"]}',
            f'folio --vault "{root}" publish {pending["proposal_id"]} --revision {pending["revision"]} --seal {pending["seal_sha256"]}',
            f'folio --vault "{root}" mcp --print-config claude-desktop',
        ],
    }
