from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from knowledge_wiki.demo import create_demo_vault
from knowledge_wiki.errors import ErrorCode, WikiError
from knowledge_wiki.human_format import render_human_error
from knowledge_wiki.vault import init_vault, run_git


class DemoCliTests(unittest.TestCase):
    def run_cli(self, root: Path, *args: str, env_extra=None):
        repo = Path(__file__).resolve().parents[1]
        env = dict(os.environ, PYTHONPATH=str(repo / "src"), GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
        if env_extra: env.update(env_extra)
        return subprocess.run([sys.executable, "-m", "knowledge_wiki", *args], cwd=root, env=env, capture_output=True, text=True, timeout=30)
    def test_create_demo_and_refuse_existing_directory(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td); vault = work / "demo"
            proc = self.run_cli(work, "demo", str(vault)); self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            result = json.loads(proc.stdout)["data"]
            self.assertTrue(result["digest"]["valid"])
            self.assertEqual(result["published_topic"]["topic_id"], "local-inference")
            self.assertTrue((vault / result["pending_dream_proposal"]["review_md_path"]).is_file())
            try_commands = result["try_commands"]
            self.assertFalse(any("--uvx" in cmd for cmd in try_commands))
            pending = result["pending_dream_proposal"]
            expected_publish_cmd = (
                f'folio --vault "{vault.resolve()}" publish {pending["proposal_id"]} '
                f'--revision {pending["revision"]} --seal {pending["seal_sha256"]}'
            )
            self.assertIn(expected_publish_cmd, try_commands)
            for command in (("search", "quantization"), ("show", "local-inference"), ("status",), ("proposals",), ("review", result["pending_dream_proposal"]["proposal_id"])):
                check = self.run_cli(work, "--vault", str(vault), *command)
                self.assertEqual(check.returncode, 0, check.stderr + check.stdout)
            self.assertEqual(self.run_cli(work, "--vault", str(vault), "topics").returncode, 0)
            clean = subprocess.run(["git", "-C", str(vault), "status", "--short"], capture_output=True, text=True, timeout=30)
            self.assertEqual(clean.returncode, 0, clean.stderr)
            self.assertEqual(clean.stdout, "")
            self.assertFalse((vault / "demo-candidate.md").exists())
            self.assertFalse((vault / "demo-summary.md").exists())
            self.assertNotEqual(self.run_cli(work, "demo", str(vault)).returncode, 0)
            self.assertEqual(self.run_cli(work, "demo", str(vault), "--force").returncode, 0)

    def test_force_preserves_user_files_in_sibling_backups(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td).resolve()
            vault = work / "demo"
            attachments = work / "demo-attachments"
            created = self.run_cli(work, "demo", str(vault))
            self.assertEqual(created.returncode, 0, created.stderr)
            note_bytes = b"a user's demo notes\n"
            attachment_bytes = b"\x00\xd1\xff"
            (vault / "notes.md").write_bytes(note_bytes)
            (attachments / "audio.bin").write_bytes(attachment_bytes)

            rebuilt = self.run_cli(work, "demo", str(vault), "--force")
            self.assertEqual(rebuilt.returncode, 0, rebuilt.stderr)
            backups = {key: Path(value) for key, value in json.loads(rebuilt.stdout)["data"]["backup_paths"].items()}
            self.assertEqual({backup.parent for backup in backups.values()}, {work})
            self.assertEqual((backups["vault"] / "notes.md").read_bytes(), note_bytes)
            self.assertEqual((backups["attachments"] / "audio.bin").read_bytes(), attachment_bytes)
            self.assertFalse((vault / "notes.md").exists())
            self.assertFalse((attachments / "audio.bin").exists())
            shown = self.run_cli(work, "--vault", str(vault), "show", "local-inference")
            self.assertEqual(shown.returncode, 0, shown.stderr)

            human = self.run_cli(work, "demo", str(vault), "--force", "--human")
            self.assertEqual(human.returncode, 0, human.stderr)
            for original, backup in ((vault, backups["vault"]), (attachments, backups["attachments"])):
                later_backup, = set(work.glob(f"{original.name}.backup-*")) - {backup}
                self.assertIn(str(later_backup), human.stdout)

    def test_force_restores_vault_when_attachments_backup_fails(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td).resolve()
            vault = work / "demo"
            attachments = work / "demo-attachments"
            created = self.run_cli(work, "demo", str(vault))
            self.assertEqual(created.returncode, 0, created.stderr)
            (vault / "notes.md").write_bytes(b"original note")
            (attachments / "audio.bin").write_bytes(b"original attachment")

            rename = Path.rename

            def fail_attachments(path, target):
                if path == attachments:
                    raise OSError("attachments backup failed")
                return rename(path, target)

            with patch.object(Path, "rename", autospec=True, side_effect=fail_attachments):
                with self.assertRaises(WikiError) as failure:
                    create_demo_vault(vault, force=True)
            self.assertIn("attachments backup failed", failure.exception.message)
            self.assertEqual((vault / "notes.md").read_bytes(), b"original note")
            self.assertEqual((attachments / "audio.bin").read_bytes(), b"original attachment")
            self.assertEqual(set(work.iterdir()), {vault, attachments})

    def test_force_reports_backups_when_rebuild_fails(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td).resolve()
            vault = work / "demo"
            attachments = work / "demo-attachments"
            created = self.run_cli(work, "demo", str(vault))
            self.assertEqual(created.returncode, 0, created.stderr)
            (vault / "notes.md").write_bytes(b"original note")
            (attachments / "audio.bin").write_bytes(b"original attachment")

            def fail_init(*args):
                (vault / "new-file").write_bytes(b"created during rebuild")
                raise WikiError(ErrorCode.GIT_DIRTY_CONFLICT, "Git init failed")

            with patch("knowledge_wiki.demo.run_git", side_effect=fail_init):
                with self.assertRaises(WikiError) as failure:
                    create_demo_vault(vault, force=True)
            self.assertEqual(failure.exception.error_code, ErrorCode.GIT_DIRTY_CONFLICT)
            backups = failure.exception.repair_hints["backup_paths"]
            self.assertEqual((Path(backups["vault"]) / "notes.md").read_bytes(), b"original note")
            self.assertEqual((Path(backups["attachments"]) / "audio.bin").read_bytes(), b"original attachment")
            self.assertEqual((vault / "new-file").read_bytes(), b"created during rebuild")
            for path in backups.values():
                self.assertIn(path, render_human_error("demo", failure.exception))

    def test_force_keeps_backup_if_original_path_is_occupied_during_rollback(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td).resolve()
            vault = work / "demo"
            attachments = work / "demo-attachments"
            created = self.run_cli(work, "demo", str(vault))
            self.assertEqual(created.returncode, 0, created.stderr)
            (vault / "notes.md").write_bytes(b"original note")

            rename = Path.rename

            def occupy_vault(path, target):
                if path == attachments:
                    vault.mkdir()
                    (vault / "new-note.md").write_bytes(b"new note")
                    raise OSError("attachments backup failed")
                return rename(path, target)

            with patch.object(Path, "rename", autospec=True, side_effect=occupy_vault):
                with self.assertRaises(WikiError) as failure:
                    create_demo_vault(vault, force=True)
            backup = Path(failure.exception.repair_hints["backup_paths"]["vault"])
            self.assertEqual((backup / "notes.md").read_bytes(), b"original note")
            self.assertEqual((vault / "new-note.md").read_bytes(), b"new note")

    def test_force_refuses_symlinked_vault_or_attachments(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td).resolve()
            vault = work / "demo"
            attachments = work / "demo-attachments"
            created = self.run_cli(work, "demo", str(vault))
            self.assertEqual(created.returncode, 0, created.stderr)
            (vault / "notes.md").write_bytes(b"original note")
            (attachments / "audio.bin").write_bytes(b"original attachment")

            alias = work / "demo-alias"
            alias.symlink_to(vault, target_is_directory=True)
            rejected = self.run_cli(work, "demo", str(alias), "--force")
            self.assertNotEqual(rejected.returncode, 0)
            self.assertEqual(json.loads(rejected.stdout)["error_code"], "INVALID_INPUT")
            archived = attachments.rename(work / "elsewhere")
            attachments.symlink_to(archived, target_is_directory=True)
            rejected = self.run_cli(work, "demo", str(vault), "--force")
            self.assertNotEqual(rejected.returncode, 0)
            self.assertEqual(json.loads(rejected.stdout)["error_code"], "INVALID_INPUT")
            self.assertEqual((vault / "notes.md").read_bytes(), b"original note")
            self.assertEqual((archived / "audio.bin").read_bytes(), b"original attachment")
            self.assertEqual(list(work.glob("*.backup-*")), [])

    def test_force_refuses_user_vault_and_non_demo_directory_without_touching_files(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            user_vault = work / "user-vault"
            user_vault.mkdir()
            run_git(user_vault, ["init", "-b", "main"])
            run_git(user_vault, ["config", "user.name", "Test User"])
            run_git(user_vault, ["config", "user.email", "test@example.com"])
            init_vault(user_vault)
            user_note = user_vault / "personal.md"
            user_note.write_text("private note\n", encoding="utf-8")
            vault_attachment_dir = work / "user-vault-attachments"
            attachment = vault_attachment_dir / "keep.bin"
            vault_attachment_dir.mkdir(exist_ok=True)
            attachment.write_bytes(b"user attachment")
            before_vault = {p.relative_to(user_vault): p.read_bytes() for p in user_vault.rglob("*") if p.is_file()}
            before_attachments = {p.relative_to(vault_attachment_dir): p.read_bytes() for p in vault_attachment_dir.rglob("*") if p.is_file()}
            proc = self.run_cli(work, "demo", str(user_vault), "--force")
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["error_code"], "INVALID_INPUT")
            self.assertEqual({p.relative_to(user_vault): p.read_bytes() for p in user_vault.rglob("*") if p.is_file()}, before_vault)
            self.assertEqual({p.relative_to(vault_attachment_dir): p.read_bytes() for p in vault_attachment_dir.rglob("*") if p.is_file()}, before_attachments)

            user_dir = work / "notes"
            user_dir.mkdir()
            note = user_dir / "keep.md"
            note.write_text("another personal note\n", encoding="utf-8")
            companion = work / "notes-attachments"
            companion.mkdir()
            companion_file = companion / "keep.bin"
            companion_file.write_bytes(b"another attachment")
            proc = self.run_cli(work, "demo", str(user_dir), "--force")
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["error_code"], "INVALID_INPUT")
            self.assertEqual(note.read_text(encoding="utf-8"), "another personal note\n")
            self.assertEqual(companion_file.read_bytes(), b"another attachment")

    def test_refuses_unmanaged_companion_attachments_on_create_and_force(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)

            vault = work / "demo"
            attachments = work / "demo-attachments"
            attachments.mkdir()
            keep_file = attachments / "keep.bin"
            keep_file.write_bytes(b"keep this exactly")
            proc = self.run_cli(work, "demo", str(vault))
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["error_code"], "INVALID_INPUT")
            self.assertFalse(vault.exists())
            self.assertEqual(keep_file.read_bytes(), b"keep this exactly")
            self.assertEqual(list(attachments.iterdir()), [keep_file])

            vault2 = work / "demo2"
            proc = self.run_cli(work, "demo", str(vault2))
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            attachments2 = work / "demo2-attachments"
            import shutil
            shutil.rmtree(attachments2)
            attachments2.mkdir()
            secret_file = attachments2 / "user-secret.bin"
            secret_file.write_bytes(b"user secret")
            vault_before = {p.relative_to(vault2): p.read_bytes() for p in vault2.rglob("*") if p.is_file()}
            proc = self.run_cli(work, "demo", str(vault2), "--force")
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["error_code"], "INVALID_INPUT")
            self.assertEqual(secret_file.read_bytes(), b"user secret")
            self.assertEqual({p.relative_to(vault2): p.read_bytes() for p in vault2.rglob("*") if p.is_file()}, vault_before)

            vault3 = work / "demo3"
            proc = self.run_cli(work, "demo", str(vault3))
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            marker_data = {"managed_by": "transfolio-demo", "version": 1}
            self.assertEqual(json.loads((vault3 / ".knowledge-wiki" / "demo-marker.json").read_text(encoding="utf-8")), marker_data)
            self.assertEqual(json.loads((work / "demo3-attachments" / ".transfolio-demo-attachments.json").read_text(encoding="utf-8")), marker_data)
            proc = self.run_cli(work, "demo", str(vault3), "--force")
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
