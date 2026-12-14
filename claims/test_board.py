"""Exercise the board using real Git processes and a disposable remote."""

import os
import subprocess
import sys
import tempfile
import unittest
from argparse import Namespace
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import board as client


CLIENT = Path(__file__).with_name("board.py").resolve()
REF = "refs/heads/coordination/claims"


@unittest.skipUnless(os.name == "posix", "The contention test uses a POSIX Git receive hook.")
class BoardIntegrationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="claims-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.remote = self.root / "remote.git"
        self.codex = self.root / "codex"
        self.claude = self.root / "claude"
        self.git(self.root, "init", "--bare", "--quiet", str(self.remote))
        self.git(self.remote, "config", "receive.denyNonFastForwards", "true")
        self.git(self.root, "clone", "--quiet", str(self.remote), str(self.codex))
        self.git(self.codex, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "--allow-empty", "--quiet", "-m", "Create test checkout")
        self.git(self.codex, "push", "--quiet", "origin", "HEAD")
        self.git(self.root, "clone", "--quiet", str(self.remote), str(self.claude))
        self.board(self.codex, "init")

    def git(self, directory, *args):
        return subprocess.run(
            ["git", *args], cwd=directory, text=True, capture_output=True, check=True, timeout=15,
        ).stdout.strip()

    def board(self, directory, *args, success=True):
        result = subprocess.run(
            [sys.executable, str(CLIENT), *args], cwd=directory, text=True,
            capture_output=True, timeout=20,
        )
        self.assertEqual(result.returncode == 0, success, result.stderr)
        return result.stdout.strip() if success else result.stderr

    def race(self, first_path, second_path):
        # Both clients must reach receive with the same old tip before either push proceeds.
        tip = self.git(self.remote, "rev-parse", REF)
        gate = self.remote / "hooks" / tip
        gate.mkdir()
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text(
            '#!/bin/sh\n'
            'set -eu\n'
            'read -r old new ref\n'
            'gate="hooks/$old"\n'
            '[ -d "$gate" ] || exit 0\n'
            'touch "$gate/$new"\n'
            'for retry in 1 2 3 4 5 6 7 8 9 10; do\n'
            '  set -- "$gate"/*\n'
            '  [ "$#" -lt 2 ] || exit 0\n'
            '  sleep 1\n'
            'done\n'
            'exit 1\n', encoding="utf-8",
        )
        hook.chmod(0o755)
        processes = [
            subprocess.Popen(
                [sys.executable, str(CLIENT), "claim", "--owner", owner,
                 "--task", "Concurrency test", path],
                cwd=directory, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            for owner, directory, path in (
                ("codex-test", self.codex, first_path), ("claude-test", self.claude, second_path),
            )
        ]
        try:
            outputs = [process.communicate(timeout=25) for process in processes]
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
        self.assertEqual(len(list(gate.iterdir())), 2)
        return [(process.returncode, stdout, stderr) for process, (stdout, stderr) in zip(processes, outputs)]

    def test_overlapping_writers_get_one_claim(self):
        results = self.race("src/app", "SRC/app/page.tsx")
        self.assertEqual(sorted(code for code, _, _ in results), [0, 1], results)
        self.assertIn("overlaps", next(error for code, _, error in results if code))
        self.assertIn("Concurrency test", self.board(self.claude, "status"))

    def test_disjoint_writers_both_keep_their_claim(self):
        results = self.race("src/app", "src/apple")
        self.assertEqual([code for code, _, _ in results], [0, 0], results)
        status = self.board(self.claude, "status")
        for _, claim_id, _ in results:
            self.assertIn(claim_id.strip(), status)

    def test_lifecycle_and_conflicting_extension(self):
        linked = self.root / "linked"
        self.git(self.codex, "worktree", "add", "--quiet", "--detach", str(linked), "HEAD")
        codex = self.board(self.codex, "claim", "--owner", "codex", "--task", "Docs", "docs")
        claude = self.board(self.claude, "claim", "--owner", "claude", "--task", "Tests", "tests")
        self.board(linked, "extend", "--owner", "codex", codex, "tests/unit", "README.md", success=False)
        self.assertNotIn("README.md", self.board(linked, "status"))
        self.board(linked, "extend", "--owner", "codex", codex, "README.md")
        self.board(linked, "heartbeat", "--owner", "codex", codex)
        self.board(linked, "done", "--owner", "codex", "--proof", "Wrong owner", claude, success=False)
        self.board(linked, "done", "--owner", "codex", "--proof", "Docs checks passed", codex)
        self.board(linked, "release", "--approval", "Owner approved", "--proof", "Writer stopped", claude)
        status = self.board(self.claude, "status")
        for value in ("Docs checks passed", "Owner approved", "Writer stopped", "README.md"):
            self.assertIn(value, status)
        self.board(self.claude, "claim", "--owner", "claude-new", "--task", "Next", "docs/guide.md")
        self.assertFalse(self.git(self.codex, "status", "--porcelain"))
        self.assertFalse(self.git(self.claude, "status", "--porcelain"))

    def test_idle_claim_still_blocks_edits(self):
        with tempfile.TemporaryDirectory(dir=self.root) as scratch, patch.object(
            client, "now", return_value=client.now() - timedelta(hours=3),
        ):
            self.git(scratch, "init", "--quiet", "--bare")
            tip, state = client.read_board(scratch, str(self.remote))
            client.apply_change(
                Namespace(action="claim", owner="codex", task="Older task", paths=["docs"]),
                state, "old-claim", "fixture",
            )
            self.assertTrue(client.publish(scratch, str(self.remote), tip, state, "Add idle fixture"))
        result = subprocess.run(
            [sys.executable, str(CLIENT), "status"], cwd=self.claude,
            text=True, capture_output=True, check=True, timeout=20,
        )
        self.assertIn("still held: old-claim", result.stderr)
        error = self.board(self.claude, "claim", "--owner", "claude", "--task", "New task", "docs", success=False)
        self.assertIn("held by codex", error)


if __name__ == "__main__":
    unittest.main(verbosity=2)
