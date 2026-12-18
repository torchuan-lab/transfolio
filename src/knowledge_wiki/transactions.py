"""Journal formal file changes and recover interrupted Git publications."""

from __future__ import annotations

import base64
import re
import uuid
from pathlib import Path
from stat import S_IMODE, S_ISREG
from tempfile import TemporaryDirectory
from typing import Any, Callable

from .errors import ErrorCode, WikiError
from .proposals import _read_json, load_proposal, topic_paths
from .vault import (
    FORMAL_PATHS,
    Vault,
    atomic_write_bytes,
    atomic_write_json,
    check_formal_tree_clean,
    read_git_blob,
    run_git,
    sha256_bytes,
    sha256_file,
    utc_now_iso,
)


def _commit_message(tx: dict[str, Any]) -> str:
    revision = f"{tx['proposal_id']} r{tx['revision']}"
    if tx.get("operation") == "revert":
        return f"docs(wiki): revert {tx['topic_id']} ({tx['reverted_commit'][:12]}, {revision})"
    return f"docs(wiki): publish {tx['topic_id']} ({revision})"


def _conflict(tx: dict[str, Any], paths: list[str]) -> WikiError:
    conflicts = sorted(set(paths))
    return WikiError(
        ErrorCode.GIT_DIRTY_CONFLICT, "Formal files conflict with the publication journal.",
        {"transaction_id": tx["tx_id"], "paths": conflicts, "path": conflicts[0] if conflicts else None},
    )


def _paths(vault: Vault, tx: dict[str, Any]) -> list[str]:
    paths = [entry["path"] for entry in tx["files"]]
    topic = tx["topic_id"]
    expected = [f"wiki/{topic}.md", f".knowledge-wiki/topics/{topic}.json", "wiki/_index.md"]
    # Publications journaled before the timeline log have three formal paths.
    if paths not in (expected, [*expected, "wiki/_log.md"]) or not re.fullmatch(r"tx-[a-zA-Z0-9-]+", tx["tx_id"]):
        raise _conflict(tx, paths)
    try:
        topic_paths(vault, topic)
        for name in paths[2:]:
            vault.checked_path(vault.root / name)
    except WikiError:
        # Report the lexical paths so aliases never become recovery targets.
        conflicts = []
        for name in paths:
            try:
                vault.checked_path(vault.root / name)
            except WikiError:
                conflicts.append(name)
        raise _conflict(tx, conflicts or paths) from None
    deletes = [entry.get("delete") is True for entry in tx["files"]]
    if deletes != [tx.get("revert_action") == "delete_page"] * 2 + [False] * (len(paths) - 2):
        raise _conflict(tx, paths)
    return paths


def _tree_entries(vault: Vault, head: str, paths: list[str], *, git: Callable = run_git) -> dict:
    records = git(vault.root, ["ls-tree", "-r", "-z", head, "--", *paths]).stdout
    entries = {}
    for record in filter(None, records.split("\0")):
        metadata, path = record.split("\t", 1)
        mode, _, blob = metadata.split()
        entries[path] = (mode, blob)
    return entries


def _index_entries(vault: Vault, paths: list[str], *, git: Callable = run_git) -> dict:
    records = git(vault.root, ["ls-files", "--stage", "-z", "--", *paths]).stdout
    entries = {}
    for record in filter(None, records.split("\0")):
        metadata, path = record.split("\t", 1)
        mode, blob, stage = metadata.split()
        entries.setdefault(path, []).append((mode, blob, stage))
    return entries


def _expected_index(entry: tuple[str, str] | None) -> list[tuple[str, str, str]]:
    return [(*entry, "0")] if entry is not None else []


def _committed_head(vault: Vault, tx: dict[str, Any], head: str, *, git: Callable = run_git) -> bool:
    commit = tx.get("commit_id")
    if not commit:
        return False
    parents = git(vault.root, ["rev-list", "--parents", "-n", "1", commit], check=False)
    if parents.returncode or parents.stdout.split() != [commit, tx["old_head"]]:
        return False
    if commit != head and git(vault.root, ["merge-base", "--is-ancestor", commit, head], check=False).returncode:
        return False
    paths = _paths(vault, tx)
    message = git(vault.root, ["log", "-1", "--format=%s", commit]).stdout.strip()
    changed = git(vault.root, ["diff-tree", "--no-commit-id", "--no-renames", "--name-only", "-r", "-z", commit]).stdout
    if message != _commit_message(tx) or not set(filter(None, changed.split("\0"))) <= set(paths):
        return False
    committed = _tree_entries(vault, commit, paths, git=git)
    for entry in tx["files"]:
        actual = committed.get(entry["path"])
        if entry.get("delete"):
            if actual is not None:
                return False
        elif actual is None or actual[1] != entry.get("new_blob") or actual[0] != entry.get("new_git_mode", actual[0]):
            return False
    return True


def _previous_bytes(entry: dict[str, Any]) -> bytes | None:
    value = entry["previous_b64"]
    return None if value is None else base64.b64decode(value, validate=True)


def _new_sha(entry: dict[str, Any]) -> str | None:
    return entry.get("new_b64_sha256", entry.get("new_sha256"))


def _file_state(path: Path) -> tuple[str | None, int | None]:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None, None
    if not S_ISREG(mode):
        raise OSError(f"Expected a regular file: {path}")
    return sha256_file(path), S_IMODE(mode)


def _outside_changes(vault: Vault, paths: list[str]) -> list[str]:
    status = run_git(vault.root, [
        "--no-optional-locks", "status", "--porcelain=v1", "--untracked-files=all", "--no-renames",
        "--ignored=matching", "-z", "--", *FORMAL_PATHS, *(f":(exclude,literal){path}" for path in paths),
    ]).stdout
    return [change[3:] for change in status.split("\0") if change]


def _temporary_prefix(path: Path, tx: dict[str, Any]) -> str:
    return f".{path.name}.{tx['tx_id']}-"


def _reconcile(vault: Vault, tx: dict[str, Any], head: str, *, committed: bool) -> None:
    paths = _paths(vault, tx)
    baseline = _tree_entries(vault, tx["old_head"], paths)
    current_tree = baseline if head == tx["old_head"] else _tree_entries(vault, head, paths)
    index = _index_entries(vault, paths)
    commit = tx.get("commit_id")
    final_tree = _tree_entries(vault, commit, paths) if committed else baseline
    temporary = []
    for name in paths:
        destination = vault.root / name
        temporary.extend(
            path for path in destination.parent.glob(f"{_temporary_prefix(destination, tx)}*.tmp")
            if path.is_file() and not path.is_symlink()
        )
    conflicts = _outside_changes(vault, [*paths, *(vault.relpath(path) for path in temporary)])
    replacements = []
    for entry in tx["files"]:
        name = entry["path"]
        path = vault.root / name
        try:
            current = _file_state(path)
        except OSError:
            conflicts.append(name)
            continue

        previous = _previous_bytes(entry)
        old_state = (sha256_bytes(previous), entry["previous_mode"]) if previous is not None else (None, None)
        new_mode = entry.get("new_mode", entry["previous_mode"] if previous is not None else 0o600)
        new_state = (None, None) if entry.get("delete") else (_new_sha(entry), new_mode)
        before = baseline.get(name)
        after = final_tree.get(name)
        known_index = [_expected_index(before)]
        if entry.get("delete"):
            known_index.append([])
        elif entry.get("new_blob"):
            known_index.append([(entry.get("new_git_mode", "100755" if new_mode & 0o100 else "100644"),
                                 entry["new_blob"], "0")])
        elif current == new_state:
            # M2 could stage a file before recording its object ID.
            blob = run_git(vault.root, ["hash-object", "--", name]).stdout.strip()
            known_index.append([("100755" if new_mode & 0o100 else "100644", blob, "0")])

        if current_tree.get(name) != after:
            if committed and index.get(name, []) == _expected_index(current_tree.get(name)):
                latest = read_git_blob(vault, head, name) if name in current_tree else None
                if latest is None and current == (None, None):
                    continue
                if latest is not None and current[1] is not None and current[0] == sha256_bytes(latest):
                    mode = "100755" if current[1] & 0o100 else "100644"
                    if mode == current_tree[name][0]:
                        continue
            conflicts.append(name)
            continue
        if current not in {old_state, new_state} or index.get(name, []) not in known_index:
            conflicts.append(name)
            continue

        target = new_state if committed else old_state
        if current != target:
            contents = read_git_blob(vault, commit, name) if committed else previous
            if (sha256_bytes(contents) if contents is not None else None) != target[0]:
                conflicts.append(name)
                continue
            replacements.append((path, contents, target[1]))

    if conflicts or vault.git_head() != head:
        raise _conflict(tx, conflicts or paths)
    for path, contents, mode in replacements:
        if contents is None:
            path.unlink()
        else:
            atomic_write_bytes(path, contents, mode=mode, temporary_prefix=_temporary_prefix(path, tx))
    for path in temporary:
        path.unlink(missing_ok=True)
    reset_paths = [
        name for name in paths if index.get(name, []) != _expected_index(current_tree.get(name))
    ]
    if reset_paths:
        run_git(vault.root, ["reset", "-q", head, "--", *reset_paths])


def _rollback(vault: Vault, tx: dict[str, Any], head: str) -> None:
    _reconcile(vault, tx, head, committed=False)


def _finish(
    tx_path: Path, tx: dict[str, Any], proposal_path: Path, proposal: dict[str, Any],
    *, write_json: Callable = atomic_write_json,
) -> None:
    commit = tx["commit_id"]
    tx.update(status="committed", new_head=commit, committed_at=tx.get("committed_at") or utc_now_iso())
    write_json(tx_path, tx)
    proposal.update(status="published", published_commit=commit, published_at=tx["committed_at"])
    write_json(proposal_path, proposal)


def _mark_rolled_back(
    tx_path: Path, tx: dict[str, Any], *, write_json: Callable = atomic_write_json,
) -> None:
    tx.update(status="rolled_back", rolled_back_at=utc_now_iso())
    write_json(tx_path, tx)


def transaction_result(vault: Vault, tx_path: Path, tx: dict[str, Any]) -> dict[str, Any]:
    return {
        "proposal_id": tx["proposal_id"], "revision": tx["revision"], "seal_sha256": tx["seal_sha256"],
        "git_head": tx.get("new_head", tx["old_head"]), "tx_id": tx["tx_id"], "status": tx["status"],
        "transaction_path": vault.relpath(tx_path),
    }


def _recover_auto_published(vault: Vault, tx: dict[str, Any], proposal: dict[str, Any]) -> None:
    operation = tx.get("operation", "ingest")
    if (
        operation not in {"ingest", "dream"}
        or operation != proposal.get("operation", "ingest")
        or tx["topic_id"] != proposal["topic_id"]
    ):
        return
    # The commit can outlive an interrupted proposal metadata update.
    old_log = read_git_blob(vault, tx["old_head"], "wiki/_log.md") or b"# Knowledge Wiki Log\n\n"
    new_log = read_git_blob(vault, tx["commit_id"], "wiki/_log.md")
    if not new_log or not new_log.startswith(old_log):
        return
    suffix = f" publish | {tx['topic_id']} (r{tx['revision']}) [auto]\n\n".encode("utf-8")
    if re.fullmatch(rb"\n{0,2}## \[\d{4}-\d{2}-\d{2}\]" + re.escape(suffix), new_log[len(old_log):]):
        proposal["auto_published"] = True


def recover_vault_locked(vault: Vault) -> dict[str, Any]:
    """Reconcile unfinished publications while the caller holds the Vault lock."""
    head = vault.git_head()
    finalized, rolled_back = [], []
    for path in sorted(vault.checked_path(vault.transactions_dir).glob("*.json")):
        tx_path = vault.checked_path(path)
        tx = _read_json(tx_path)
        if tx["status"] not in {"prepared", "committed"}:
            continue
        proposal, proposal_path = load_proposal(vault, tx["proposal_id"], tx["revision"])
        is_published = proposal["status"] == "published" and proposal.get("published_commit") == tx.get("commit_id")
        if tx["status"] == "committed" and is_published and proposal["seal_sha256"] == tx["seal_sha256"]:
            continue
        if not (proposal["status"] == "pending" or is_published) or proposal.get("seal_sha256") != tx["seal_sha256"]:
            raise _conflict(tx, _paths(vault, tx))
        if _committed_head(vault, tx, head):
            _reconcile(vault, tx, head, committed=True)
            _recover_auto_published(vault, tx, proposal)
            _finish(tx_path, tx, proposal_path, proposal)
            finalized.append(transaction_result(vault, tx_path, tx))
        elif tx["status"] == "prepared" and not is_published:
            _rollback(vault, tx, head)
            _mark_rolled_back(tx_path, tx)
            rolled_back.append(transaction_result(vault, tx_path, tx))
        else:
            raise _conflict(tx, _paths(vault, tx))
    return {"git_head": head, "finalized": finalized, "rolled_back": rolled_back,
            "recovered_count": len(finalized) + len(rolled_back)}


def recover_vault(vault: Vault) -> dict[str, Any]:
    """Recover all interrupted publications under the Vault write lock."""
    with vault.write_lock():
        return recover_vault_locked(vault)


def published_transaction(vault: Vault, proposal: dict[str, Any]) -> dict[str, Any]:
    """Return the verified receipt for a revision recovered or published earlier."""
    identity = ("proposal_id", "revision", "seal_sha256")
    head = vault.git_head()
    for path in sorted(vault.checked_path(vault.transactions_dir).glob("*.json")):
        tx_path = vault.checked_path(path)
        tx = _read_json(tx_path)
        if (
            tx["status"] == "committed" and tx["commit_id"] == proposal["published_commit"]
            and all(tx[key] == proposal[key] for key in identity)
            and _committed_head(vault, tx, head)
        ):
            return transaction_result(vault, tx_path, tx)
    raise WikiError(ErrorCode.GIT_DIRTY_CONFLICT, "Published revision has no matching commit in Git HEAD history.")


def _prepare_commit(vault: Vault, tx: dict[str, Any], artifacts: dict[Path, bytes | None], *, git: Callable) -> str:
    """Build a scoped commit and record expected blobs before mutating the formal tree."""
    with TemporaryDirectory(prefix=".publish-", dir=vault.checked_path(vault.transactions_dir)) as tmp:
        index = Path(tmp) / "index"
        stage = Path(tmp) / "contents"
        git(vault.root, ["read-tree", tx["old_head"]], index_file=index)
        for contents, entry in zip(artifacts.values(), tx["files"], strict=True):
            name = entry["path"]
            if contents is None:
                git(vault.root, ["update-index", "--force-remove", "--", name], index_file=index)
                continue
            stage.write_bytes(contents)
            blob = git(vault.root, ["hash-object", "-w", "--no-filters", "--", str(stage)]).stdout.strip()
            mode = "100755" if entry["new_mode"] & 0o100 else "100644"
            git(vault.root, ["update-index", "--add", "--cacheinfo", f"{mode},{blob},{name}"], index_file=index)
            entry.update(new_blob=blob, new_git_mode=mode)
        tree = git(vault.root, ["write-tree"], index_file=index).stdout.strip()
    return git(vault.root, ["commit-tree", tree, "-p", tx["old_head"], "-m", _commit_message(tx)]).stdout.strip()


def commit_publication(
    vault: Vault, proposal_path: Path, proposal: dict[str, Any], artifacts: dict[Path, bytes | None],
    *, verify_baseline: Callable[[], None], git: Callable = run_git, write_json: Callable = atomic_write_json,
    write_bytes: Callable = atomic_write_bytes,
) -> dict[str, Any]:
    """Publish a validated file set using a pre-write journal and a compare-and-swap of HEAD."""
    tx_id = f"tx-{uuid.uuid4().hex}"
    tx_path = vault.checked_path(vault.transactions_dir / f"{tx_id}.json")
    head = proposal["base_commit"]
    files = []
    for path, contents in artifacts.items():
        digest, mode = _file_state(path)
        previous = base64.b64encode(path.read_bytes()).decode("ascii") if digest is not None else None
        entry = {"path": vault.relpath(path), "previous_b64": previous, "previous_mode": mode}
        if contents is None:
            entry["delete"] = True
        else:
            entry.update(new_b64_sha256=sha256_bytes(contents), new_mode=0o600 if mode is None else mode)
        files.append(entry)
    tx = {
        "tx_id": tx_id, "status": "prepared", "old_head": head, "created_at": utc_now_iso(), "files": files,
        **{key: proposal[key] for key in ("proposal_id", "revision", "seal_sha256", "topic_id")},
        **{key: proposal[key] for key in ("operation", "reverted_commit", "revert_action") if key in proposal},
    }
    paths = _paths(vault, tx)
    # Record even the earliest interruption, before Git objects or formal files are created.
    write_json(tx_path, tx)
    try:
        verify_baseline()
        check_formal_tree_clean(vault)
    except Exception:
        _mark_rolled_back(tx_path, tx, write_json=write_json)
        raise
    try:
        tx["commit_id"] = _prepare_commit(vault, tx, artifacts, git=git)
        if not _committed_head(vault, tx, tx["commit_id"], git=git):
            raise _conflict(tx, paths)
        write_json(tx_path, tx)
        verify_baseline()
        check_formal_tree_clean(vault)
        for (path, contents), entry in zip(artifacts.items(), files, strict=True):
            if contents is None:
                path.unlink(missing_ok=True)
            else:
                write_bytes(path, contents, mode=entry["new_mode"], temporary_prefix=_temporary_prefix(path, tx))
        git(vault.root, ["reset", "-q", tx["commit_id"], "--", *paths])
        staged = _index_entries(vault, paths, git=git)
        expected = _tree_entries(vault, tx["commit_id"], paths, git=git)
        conflicts = [
            name for name, entry in zip(paths, files, strict=True)
            if staged.get(name, []) != _expected_index(expected.get(name))
            or _file_state(vault.root / name) != (_new_sha(entry), entry.get("new_mode"))
        ]
        if conflicts:
            raise _conflict(tx, conflicts)
        git(vault.root, ["update-ref", "-m", _commit_message(tx), "HEAD", tx["commit_id"], head])
    except Exception:
        current = vault.git_head()
        if not _committed_head(vault, tx, current):
            _rollback(vault, tx, current)
            _mark_rolled_back(tx_path, tx, write_json=write_json)
            if current != head:
                raise WikiError(ErrorCode.STALE_BASELINE, "Git HEAD changed during publication.",
                                {"stale_reasons": ["base_commit changed"]}) from None
            raise
        _reconcile(vault, tx, current, committed=True)
    _finish(tx_path, tx, proposal_path, proposal, write_json=write_json)
    return {**transaction_result(vault, tx_path, tx), **proposal}
