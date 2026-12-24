import json
import os
from pathlib import Path
import stat
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
REPLY = ROOT / "scripts" / "feishu-reply.sh"
POST = ROOT / "scripts" / "proactive-post.sh"
FAKE_LARK = ROOT / "tests" / "fakes" / "lark-cli"


class WrapperTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.env = dict(os.environ)
        self.env.update(
            {"FEISHU_OUTBOX_DIR": str(self.base / "outbox"), "LARK_CLI": str(FAKE_LARK)}
        )

    def tearDown(self):
        self.temp.cleanup()

    def run_cmd(self, script, *args, input_text=None, env=None):
        return subprocess.run(
            [str(script), *args],
            input=input_text,
            text=True,
            capture_output=True,
            env=env or self.env,
            cwd=ROOT,
            check=False,
        )

    def test_reply_validates_ids(self):
        self.assertEqual(self.run_cmd(REPLY, "bad", "om_Message1", "text").returncode, 2)
        self.assertEqual(self.run_cmd(REPLY, "oc_Chat1", "bad", "text").returncode, 2)

    def test_reply_stdin_atomic_mode_0600(self):
        result = self.run_cmd(
            REPLY, "oc_Chat1", "om_Message1", "--stdin", input_text="line one\nline two\n"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        files = list((self.base / "outbox").glob("*.md"))
        self.assertEqual(len(files), 1)
        self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)
        self.assertEqual(list((self.base / "outbox").glob(".tmp*")), [])
        text = files[0].read_text(encoding="utf-8")
        self.assertIn("source: feishu", text)
        self.assertIn("line one\nline two", text)

    def test_operator_user_and_chat_routing(self):
        log = self.base / "lark.jsonl"
        env = dict(self.env, FAKE_LARK_LOG=str(log))
        for mode, target, flag in [
            ("--user", "ou_Operator1", "--user-id"),
            ("--chat", "oc_StatusChat1", "--chat-id"),
        ]:
            with self.subTest(mode=mode):
                result = self.run_cmd(POST, mode, target, "status", env=env)
                self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(calls[0][calls[0].index("--user-id") + 1], "ou_Operator1")
        self.assertEqual(calls[1][calls[1].index("--chat-id") + 1], "oc_StatusChat1")

    def test_operator_stdin_and_validation(self):
        log = self.base / "lark.jsonl"
        env = dict(self.env, FAKE_LARK_LOG=str(log))
        result = self.run_cmd(POST, "--user", "ou_Operator1", "--stdin", input_text="two\nlines", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        call = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(call[call.index("--markdown") + 1], "two\nlines")
        self.assertEqual(self.run_cmd(POST, "--user", "oc_WrongKind", "text").returncode, 2)

    def test_dry_run_exposes_neither_target_nor_body(self):
        body = "PRIVATE_MESSAGE_BODY_123"
        env = dict(self.env, DRY_RUN="1", FAKE_LARK_LOG=str(self.base / "must-not-exist"))
        result = self.run_cmd(POST, "--user", "ou_Operator1", body, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        combined = result.stdout + result.stderr
        self.assertNotIn(body, combined)
        self.assertNotIn("ou_Operator1", combined)
        self.assertFalse((self.base / "must-not-exist").exists())

    def test_consult_agy_dry_run_round_cap_and_fake_exec(self):
        script = self.base / "scripts/consult-agy.sh"
        script.parent.mkdir()
        shutil.copy2(ROOT / "scripts/consult-agy.sh", script)
        # 1. Dry-run succeeds without calling agy
        env = dict(os.environ, DRY_RUN="1")
        r = subprocess.run(
            [str(script), "--task-id", "t-collab-1", "--mode", "design", "--round", "1", "--stdin"],
            input="Propose a clean caching strategy\n", text=True, capture_output=True, env=env,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("dry-run: consult-agy task=t-collab-1 mode=design round=1/3", r.stdout)

        # 2. Exceeding max-rounds fails closed with exit code 3
        r_cap = subprocess.run(
            [str(script), "--task-id", "t-collab-1", "--mode", "debate", "--round", "4", "--max-rounds", "3", "--stdin"],
            input="Another round\n", text=True, capture_output=True, env=env,
        )
        self.assertEqual(r_cap.returncode, 3)
        self.assertIn("exceeds max_rounds", r_cap.stderr)

        # 3. Fake agy binary executes in read-only plan mode and appends to work/<task>/COLLAB.md
        fake_agy = self.base / "fake-agy"
        fake_agy.write_text("#!/usr/bin/env bash\necho \"APPROVE: args=$*\"\n", encoding="utf-8")
        fake_agy.chmod(0o755)
        env2 = dict(os.environ, AGY_BIN=str(fake_agy), DRY_RUN="0")
        task_id = "test-fake-agy-unit"
        collab_dir = self.base / "work" / task_id
        try:
            r_exec = subprocess.run(
                [str(script), "--task-id", task_id, "--mode", "review", "--round", "2", "--stdin"],
                input="Check this diff\n", text=True, capture_output=True, env=env2,
            )
            self.assertEqual(r_exec.returncode, 0, r_exec.stderr)
            self.assertIn("APPROVE:", r_exec.stdout)
            self.assertIn("--mode plan", r_exec.stdout)
            collab_md = (collab_dir / "COLLAB.md").read_text(encoding="utf-8")
            self.assertIn("Round 2/3 — review", collab_md)
            self.assertIn("Check this diff", collab_md)
            self.assertIn("APPROVE:", collab_md)
        finally:
            if collab_dir.exists():
                shutil.rmtree(collab_dir)


if __name__ == "__main__":
    unittest.main()
