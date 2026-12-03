from __future__ import annotations
import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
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
