"""Regression tests for persistent rate limiting shared by site, forum and Wiki."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from common.rate_limit import PersistentRateLimiter


ROOT = Path(__file__).resolve().parents[1]


class PersistentRateLimiterTests(unittest.TestCase):
    def test_limit_survives_new_instances_and_expires(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "rate_limits.sqlite3"
            first = PersistentRateLimiter(file)
            second = PersistentRateLimiter(file)
            ip = "198.51.100.104"
            self.assertTrue(first.allow(ip, "login", 2, 60, timestamp=1000))
            self.assertTrue(second.allow(ip, "login", 2, 60, timestamp=1001))
            self.assertFalse(first.allow(ip, "login", 2, 60, timestamp=1002))
            # Limits do not leak between scopes or separate visitors.
            self.assertTrue(first.allow(ip, "register", 2, 60, timestamp=1002))
            self.assertTrue(first.allow("198.51.100.105", "login", 2, 60, timestamp=1002))
            # Denied attempts must not extend the window indefinitely.
            self.assertTrue(second.allow(ip, "login", 2, 60, timestamp=1063))
            with closing(sqlite3.connect(file)) as c:
                rows = c.execute("SELECT identity_hash,hits,expires_at FROM rate_attempts").fetchall()
                self.assertEqual(len(rows), 1)  # expired scopes/actors have been pruned
                self.assertEqual(rows[0][1:], (1, 1123))
                self.assertEqual(len(rows[0][0]), 64)
            # IP addresses are not stored in plaintext.
            self.assertNotIn(ip.encode(), file.read_bytes())

    def test_atomic_concurrency_cannot_exceed_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "limits.sqlite3"
            limiter = PersistentRateLimiter(file)

            def attempt(_):
                return limiter.allow("203.0.113.87", "login", 7, 3600, timestamp=5000)

            with ThreadPoolExecutor(max_workers=12) as executor:
                answers = list(executor.map(attempt, range(35)))
            self.assertEqual(answers.count(True), 7)
            self.assertEqual(answers.count(False), 28)
            with closing(sqlite3.connect(file)) as c:
                self.assertEqual(c.execute("SELECT hits FROM rate_attempts").fetchone()[0], 7)

    def test_invalid_inputs_and_broken_storage_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            limiter = PersistentRateLimiter(Path(tmp) / "db.sqlite3")
            self.assertFalse(limiter.allow("", "login", 2, 30))
            self.assertFalse(limiter.allow("127.0.0.1", "login", 0, 30))
            self.assertFalse(limiter.allow("127.0.0.1", "login", 2, 0))
            self.assertFalse(limiter.allow("127.0.0.1", "login", 2, 30.5))
            self.assertFalse(limiter.allow("127.0.0.1", "bad\nscope", 2, 30))
            # Trying to use a directory as the database must deny, not bypass.
            broken = PersistentRateLimiter(Path(tmp))
            self.assertFalse(broken.allow("127.0.0.1", "login", 2, 30))

    def test_site_forum_wiki_keep_limits_across_process_restarts(self):
        services = (
            ("Сайт", "server", "allowed", "OBSIDIAN_DATA_DIR"),
            ("Форум", "app", "ratelimit", "OBFORUM_DATA_DIR"),
            ("Вики", "app", "throttle", "OBWIKI_DATA_DIR"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for folder, module, method, envvar in services:
                with self.subTest(service=folder):
                    data_dir = Path(tmp) / folder
                    env = os.environ.copy()
                    env[envvar] = str(data_dir)
                    script = (
                        f"import {module}; f={module}.{method}; "
                        "print(int(f('192.0.2.47','test-login',2,3600)),"
                        "int(f('192.0.2.47','test-login',2,3600)),"
                        "int(f('192.0.2.47','test-login',2,3600)))"
                    )
                    result = subprocess.run(
                        [sys.executable, "-c", script], cwd=ROOT/folder,
                        env=env, capture_output=True, text=True, timeout=15,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
                    self.assertEqual(result.stdout.strip(), "1 1 0")
                    # Another interpreter using the same service data must see
                    # the exhausted counter without any in-memory state.
                    script2=(
                        f"import {module}; f={module}.{method}; "
                        "print(int(f('192.0.2.47','test-login',2,3600)),"
                        "int(f('192.0.2.48','test-login',2,3600)))"
                    )
                    restarted = subprocess.run(
                        [sys.executable, "-c", script2], cwd=ROOT/folder,
                        env=env, capture_output=True, text=True, timeout=15,
                    )
                    self.assertEqual(restarted.returncode, 0, restarted.stdout+restarted.stderr)
                    self.assertEqual(restarted.stdout.strip(), "0 1")
                    file = data_dir / "rate_limits.sqlite3"
                    self.assertTrue(file.is_file())
                    self.assertNotIn(b"192.0.2.47", file.read_bytes())


if __name__ == "__main__":
    unittest.main()
