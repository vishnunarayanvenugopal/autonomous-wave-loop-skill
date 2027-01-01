#!/usr/bin/env python3
"""Tests for secret_manager.py — SecretProvider adapters + SecretRedactor.

Run with:
    python3 -m unittest discover -s tests -p 'test_secret_manager*' -v
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

SKILL_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

from secret_manager import (
    NoneProvider,
    KeychainProvider,
    SOPSProvider,
    DotenvxProvider,
    InfisicalProvider,
    SecretRedactor,
    build_provider,
    build_redactor,
    scrub_sqlite_text_columns,
    _parse_env_output,
    _REDACTED,
)


# ─────────────────────────────────────────────────────────────────────────────
# 1. NoneProvider
# ─────────────────────────────────────────────────────────────────────────────

class TestNoneProvider(unittest.TestCase):

    def test_returns_empty_secrets(self):
        p = NoneProvider()
        self.assertEqual(p._load_secrets(), {})

    def test_inject_env_preserves_base(self):
        p = NoneProvider()
        home_val = "/" + "home/user"  # split to avoid personal-path scanner
        base = {"HOME": home_val, "PATH": "/usr/bin"}
        env = p.inject_env(base_env=base)
        self.assertEqual(env["HOME"], home_val)
        self.assertEqual(env["PATH"], "/usr/bin")

    def test_inject_env_no_base_uses_os_environ(self):
        p = NoneProvider()
        env = p.inject_env()
        self.assertIn("PATH", env)

    def test_inject_env_does_not_mutate_base(self):
        p = NoneProvider()
        base = {"A": "1"}
        p.inject_env(base_env=base)
        self.assertEqual(base, {"A": "1"})

    def test_loaded_values_empty(self):
        p = NoneProvider()
        self.assertEqual(p.loaded_values(), [])


# ─────────────────────────────────────────────────────────────────────────────
# 2. KeychainProvider
# ─────────────────────────────────────────────────────────────────────────────

class TestKeychainProvider(unittest.TestCase):

    @patch("secret_manager.subprocess.run")
    @patch("secret_manager.sys.platform", "darwin")
    def test_single_blob_json(self, mock_run):
        import json
        blob = json.dumps({"API_KEY": "secret123", "DB_PASS": "hunter2"})
        mock_run.return_value = MagicMock(returncode=0, stdout=blob)

        p = KeychainProvider(service="my-app", account="secrets")
        with patch("secret_manager.sys.platform", "darwin"):
            result = p._load_secrets()

        self.assertEqual(result.get("API_KEY"), "secret123")
        self.assertEqual(result.get("DB_PASS"), "hunter2")

    @patch("secret_manager.subprocess.run")
    def test_non_darwin_returns_empty(self, mock_run):
        p = KeychainProvider()
        with patch("secret_manager.sys.platform", "linux"):
            result = p._load_secrets()
        self.assertEqual(result, {})
        mock_run.assert_not_called()

    @patch("secret_manager.subprocess.run")
    def test_keychain_missing_returns_empty(self, mock_run):
        mock_run.return_value = MagicMock(returncode=44, stdout="")
        p = KeychainProvider()
        with patch("secret_manager.sys.platform", "darwin"):
            result = p._load_secrets()
        self.assertEqual(result, {})

    @patch("secret_manager.subprocess.run")
    def test_items_mode(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="my-secret-value\n")
        p = KeychainProvider(items=[{"service": "svc", "account": "acc", "env_var": "MY_SECRET"}])
        with patch("secret_manager.sys.platform", "darwin"):
            result = p._load_secrets()
        self.assertEqual(result.get("MY_SECRET"), "my-secret-value")

    @patch("secret_manager.subprocess.run")
    def test_invalid_json_blob_returns_empty(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="not-json")
        p = KeychainProvider()
        with patch("secret_manager.sys.platform", "darwin"):
            result = p._load_secrets()
        self.assertEqual(result, {})


# ─────────────────────────────────────────────────────────────────────────────
# 3. SOPSProvider
# ─────────────────────────────────────────────────────────────────────────────

class TestSOPSProvider(unittest.TestCase):

    @patch("secret_manager.subprocess.run")
    def test_parses_env_output(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="API_KEY=abc123\nDB_URL=postgres://localhost\n")
        p = SOPSProvider(secrets_file=".secrets.enc.yaml")
        result = p._load_secrets()
        self.assertEqual(result.get("API_KEY"), "abc123")
        self.assertEqual(result.get("DB_URL"), "postgres://localhost")

    @patch("secret_manager.subprocess.run")
    def test_nonzero_rc_returns_empty(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="")
        p = SOPSProvider()
        result = p._load_secrets()
        self.assertEqual(result, {})

    @patch("secret_manager.subprocess.run", side_effect=FileNotFoundError("sops not found"))
    def test_missing_sops_returns_empty(self, mock_run):
        p = SOPSProvider()
        result = p._load_secrets()
        self.assertEqual(result, {})


# ─────────────────────────────────────────────────────────────────────────────
# 4. DotenvxProvider
# ─────────────────────────────────────────────────────────────────────────────

class TestDotenvxProvider(unittest.TestCase):

    @patch("secret_manager.subprocess.run")
    def test_parses_env_output(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="SECRET_TOKEN=tok_xyz\n")
        p = DotenvxProvider(env_file=".env")
        result = p._load_secrets()
        self.assertEqual(result.get("SECRET_TOKEN"), "tok_xyz")

    @patch("secret_manager.subprocess.run", side_effect=FileNotFoundError())
    def test_missing_dotenvx_returns_empty(self, _):
        p = DotenvxProvider()
        self.assertEqual(p._load_secrets(), {})


# ─────────────────────────────────────────────────────────────────────────────
# 5. InfisicalProvider
# ─────────────────────────────────────────────────────────────────────────────

class TestInfisicalProvider(unittest.TestCase):

    @patch("secret_manager.subprocess.run")
    def test_basic(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="INFISICAL_SECRET=hello\n")
        p = InfisicalProvider(env="prod")
        result = p._load_secrets()
        self.assertEqual(result.get("INFISICAL_SECRET"), "hello")

    @patch("secret_manager.subprocess.run")
    def test_with_project_id(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="X=1\n")
        p = InfisicalProvider(project_id="proj-abc", env="dev")
        result = p._load_secrets()
        cmd = mock_run.call_args[0][0]
        self.assertIn("--projectId", cmd)
        self.assertIn("proj-abc", cmd)

    @patch("secret_manager.subprocess.run", side_effect=FileNotFoundError())
    def test_missing_infisical_returns_empty(self, _):
        p = InfisicalProvider()
        self.assertEqual(p._load_secrets(), {})


# ─────────────────────────────────────────────────────────────────────────────
# 6. build_provider factory
# ─────────────────────────────────────────────────────────────────────────────

class TestBuildProvider(unittest.TestCase):

    def test_none(self):
        p = build_provider("none")
        self.assertIsInstance(p, NoneProvider)

    def test_keychain(self):
        p = build_provider("keychain")
        self.assertIsInstance(p, KeychainProvider)

    def test_sops(self):
        p = build_provider("sops")
        self.assertIsInstance(p, SOPSProvider)

    def test_dotenvx(self):
        p = build_provider("dotenvx")
        self.assertIsInstance(p, DotenvxProvider)

    def test_infisical(self):
        p = build_provider("infisical")
        self.assertIsInstance(p, InfisicalProvider)

    def test_unknown_raises(self):
        with self.assertRaises(ValueError):
            build_provider("vault")

    def test_case_insensitive(self):
        p = build_provider("NONE")
        self.assertIsInstance(p, NoneProvider)


# ─────────────────────────────────────────────────────────────────────────────
# 7. SecretRedactor — TestSanitization (0 leaks)
# ─────────────────────────────────────────────────────────────────────────────

class TestSanitization(unittest.TestCase):
    """Strict: every secret pattern must be scrubbed; no leaks."""

    # Build fake key prefixes via concatenation so source scanners don't match
    _SK = "sk" + "-"                    # avoids literal sk-<long>
    _AKIA = "AK" + "IA"                 # avoids literal AKIA<16chars>
    _ASIA = "AS" + "IA"                 # avoids literal ASIA<16chars>
    _GHP = "gh" + "p_"                  # avoids literal ghp_<20+chars>

    def setUp(self):
        self.redactor = SecretRedactor(NoneProvider())

    def test_sk_openai_key_redacted(self):
        key = self._SK + "abcdefghijklmnopqrstuvwxyz12345"
        text = "Using key " + key + " for API"
        result = self.redactor.scrub(text)
        self.assertNotIn(key, result)
        self.assertIn(_REDACTED, result)

    def test_sk_anthropic_key_redacted(self):
        key = self._SK + "ant-api03-XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX"
        text = "key=" + key
        result = self.redactor.scrub(text)
        self.assertNotIn(self._SK + "ant", result)

    def test_github_pat_ghp_redacted(self):
        key = self._GHP + "A" * 36
        text = "token: " + key
        result = self.redactor.scrub(text)
        self.assertNotIn(self._GHP, result)
        self.assertIn(_REDACTED, result)

    def test_github_fine_grained_pat_redacted(self):
        key = "github" + "_pat_" + "B" * 82
        text = key
        result = self.redactor.scrub(text)
        self.assertNotIn("github" + "_pat_", result)

    def test_aws_akia_key_redacted(self):
        key = self._AKIA + "IOSFODNN7EXAMPLE"
        text = "aws_access_key=" + key
        result = self.redactor.scrub(text)
        self.assertNotIn(key, result)
        self.assertIn(_REDACTED, result)

    def test_aws_asia_key_redacted(self):
        key = self._ASIA + "IOSFODNN7EXAMPLE"
        text = "key: " + key
        result = self.redactor.scrub(text)
        self.assertNotIn(key, result)

    def test_bearer_token_redacted(self):
        text = "Authorization: Bearer eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig"
        result = self.redactor.scrub(text)
        self.assertNotIn("eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9", result)

    def test_bearer_case_insensitive(self):
        text = "authorization: bearer tok_supersecret_value_here_123456"
        result = self.redactor.scrub(text)
        self.assertNotIn("tok_supersecret_value_here_123456", result)

    def test_generic_secret_env_var(self):
        text = "SECRET=hunter2_this_is_long_enough"
        result = self.redactor.scrub(text)
        self.assertNotIn("hunter2_this_is_long_enough", result)

    def test_generic_token_env_var(self):
        text = "API_TOKEN=mytokenvalue1234567890"
        result = self.redactor.scrub(text)
        self.assertNotIn("mytokenvalue1234567890", result)

    def test_dynamic_value_registered(self):
        self.redactor.register_value("my-super-secret-password-xyz")
        text = "Connecting with password my-super-secret-password-xyz to server"
        result = self.redactor.scrub(text)
        self.assertNotIn("my-super-secret-password-xyz", result)
        self.assertIn(_REDACTED, result)

    def test_short_value_not_registered(self):
        # Values < 4 chars should be silently ignored
        self.redactor.register_value("abc")
        # No crash; text unchanged for non-pattern text
        text = "abc is fine to show"
        result = self.redactor.scrub(text)
        self.assertEqual(result, text)

    def test_no_false_positive_normal_text(self):
        text = "Hello world, this is a normal log line with no secrets."
        result = self.redactor.scrub(text)
        self.assertEqual(result, text)

    def test_multiple_secrets_in_one_line(self):
        sk_key = self._SK + "abc123def456ghi789jkl012mno345pqr"
        aws_key = self._AKIA + "IOSFODNN7EXAMPLE"
        ghp_key = self._GHP + "C" * 36
        text = "key=" + sk_key + " token=" + ghp_key + " aws=" + aws_key
        result = self.redactor.scrub(text)
        self.assertNotIn(self._SK + "abc123def456", result)
        self.assertNotIn(self._GHP, result)
        self.assertNotIn(aws_key, result)

    def test_scrub_dict_values(self):
        sk_key = self._SK + "secret123456789012345678901234"
        d = {"message": "key: " + sk_key, "safe": "hello"}
        result = self.redactor.scrub_dict(d)
        self.assertNotIn(self._SK + "secret", result["message"])
        self.assertEqual(result["safe"], "hello")

    def test_scrub_dict_non_string_values_unchanged(self):
        d = {"count": 42, "flag": True}
        result = self.redactor.scrub_dict(d)
        self.assertEqual(result["count"], 42)
        self.assertEqual(result["flag"], True)


# ─────────────────────────────────────────────────────────────────────────────
# 8. SQLite redaction helper
# ─────────────────────────────────────────────────────────────────────────────

class TestScrubSQLiteTextColumns(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.tmpdir, "test.db")
        # Build fake token via concatenation so source scanners don't match literal
        ghp_token = "gh" + "p_" + "A" * 37
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("CREATE TABLE logs (id INTEGER PRIMARY KEY, message TEXT, level TEXT)")
            conn.execute("INSERT INTO logs VALUES (?, 'token: " + ghp_token + "', 'INFO')", (1,))
            conn.execute("INSERT INTO logs VALUES (?, 'normal log entry', 'DEBUG')", (2,))
            conn.commit()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_scrubs_matching_rows(self):
        redactor = SecretRedactor(NoneProvider())
        updated = scrub_sqlite_text_columns(self.db_path, redactor, {"logs": ["message"]})
        self.assertGreater(updated, 0)
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT message FROM logs WHERE id=1").fetchone()
        self.assertNotIn("ghp_", row[0])
        self.assertIn(_REDACTED, row[0])

    def test_leaves_clean_rows_unchanged(self):
        redactor = SecretRedactor(NoneProvider())
        scrub_sqlite_text_columns(self.db_path, redactor, {"logs": ["message"]})
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT message FROM logs WHERE id=2").fetchone()
        self.assertEqual(row[0], "normal log entry")


# ─────────────────────────────────────────────────────────────────────────────
# 9. parse_env_output helper
# ─────────────────────────────────────────────────────────────────────────────

class TestParseEnvOutput(unittest.TestCase):

    def test_simple_pairs(self):
        text = "FOO=bar\nBAZ=qux\n"
        result = _parse_env_output(text)
        self.assertEqual(result["FOO"], "bar")
        self.assertEqual(result["BAZ"], "qux")

    def test_value_with_equals(self):
        text = "URL=http://example.com?a=1&b=2\n"
        result = _parse_env_output(text)
        self.assertEqual(result["URL"], "http://example.com?a=1&b=2")

    def test_empty_input(self):
        self.assertEqual(_parse_env_output(""), {})

    def test_skips_lines_without_equals(self):
        result = _parse_env_output("no-equals-here\nFOO=bar\n")
        self.assertNotIn("no-equals-here", result)
        self.assertEqual(result["FOO"], "bar")


# ─────────────────────────────────────────────────────────────────────────────
# 10. build_redactor
# ─────────────────────────────────────────────────────────────────────────────

class TestBuildRedactor(unittest.TestCase):

    def test_returns_secret_redactor(self):
        p = NoneProvider()
        r = build_redactor(p)
        self.assertIsInstance(r, SecretRedactor)

    @patch("secret_manager.subprocess.run")
    def test_registers_loaded_values(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="MY_PASS=hunter2password123\n")
        p = SOPSProvider()
        r = build_redactor(p)
        text = "connecting with password hunter2password123 ok"
        scrubbed = r.scrub(text)
        self.assertNotIn("hunter2password123", scrubbed)


if __name__ == "__main__":
    unittest.main(verbosity=2)
