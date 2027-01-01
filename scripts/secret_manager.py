#!/usr/bin/env python3
"""Zero-plaintext Secret Management & Redaction — stdlib only.

Pluggable SecretProvider adapters inject secrets ONLY at child-process runtime
via env-var injection.  Secrets are NEVER passed as CLI arguments or written to
plaintext .env files.

Supported backends (--secret-backend):
  keychain   — macOS Keychain via `security find-generic-password`
  sops       — SOPS+age via `sops exec-env`
  dotenvx    — dotenvx via `dotenvx run`
  infisical  — Infisical via `infisical run`
  none       — no-op (use existing environment variables as-is)

SecretRedactor scrubs loaded secret values, bearer tokens, and common API-key
patterns from all output/log/SQLite text before writing.

Usage:
    from secret_manager import build_provider, SecretRedactor

    provider = build_provider("keychain")
    env = provider.inject_env(base_env=os.environ.copy())
    # run subprocess with env — secrets never touch CLI args

    redactor = SecretRedactor(provider)
    safe_text = redactor.scrub(raw_output)
"""
from __future__ import annotations

import abc
import os
import re
import subprocess
import sys
from typing import Dict, List, Optional


# ─── Regex patterns for known API-key shapes ─────────────────────────────────

_STATIC_PATTERNS: List[re.Pattern] = [
    # OpenAI / Anthropic
    re.compile(r'\bsk-[A-Za-z0-9_\-]{20,}\b'),
    # GitHub PAT (classic)
    re.compile(r'\bghp_[A-Za-z0-9]{36}\b'),
    # GitHub fine-grained PAT
    re.compile(r'\bgithub_pat_[A-Za-z0-9_]{82}\b'),
    # AWS access keys (AKIA / ASIA)
    re.compile(r'\b(?:AKIA|ASIA)[A-Z2-7]{16}\b'),
    # Bearer tokens in HTTP headers / curl output
    re.compile(r'(?i)(?:bearer\s+|authorization:\s*bearer\s+)[A-Za-z0-9\-._~+/]+=*'),
    # Generic hex secrets ≥32 chars following common env var names
    re.compile(r'(?i)(?:secret|token|password|passwd|api[_-]?key)\s*[=:]\s*\S{12,}'),
]

_REDACTED = "[REDACTED]"


class SecretRedactor:
    """Scrubs secrets from arbitrary text before logging/writing to DB."""

    def __init__(self, provider: "SecretProvider") -> None:
        self._provider = provider
        self._dynamic: List[re.Pattern] = []

    def register_value(self, secret_value: str) -> None:
        """Register a literal secret value for verbatim scrubbing."""
        if secret_value and len(secret_value) >= 4:
            self._dynamic.append(re.compile(re.escape(secret_value)))

    def scrub(self, text: str) -> str:
        """Return text with all secrets replaced by [REDACTED]."""
        for pat in _STATIC_PATTERNS:
            text = pat.sub(_REDACTED, text)
        for pat in self._dynamic:
            text = pat.sub(_REDACTED, text)
        return text

    def scrub_dict(self, d: dict) -> dict:
        """Scrub all string values in a dict (shallow)."""
        return {k: self.scrub(v) if isinstance(v, str) else v for k, v in d.items()}


# ─── Abstract provider ────────────────────────────────────────────────────────

class SecretProvider(abc.ABC):
    """Injects secrets into a subprocess environment dict at runtime."""

    def inject_env(self, base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        """Return a new env dict with secrets injected.

        Subclasses override _load_secrets() to populate self._loaded.
        """
        env = dict(base_env) if base_env is not None else dict(os.environ)
        secrets = self._load_secrets()
        env.update(secrets)
        return env

    @abc.abstractmethod
    def _load_secrets(self) -> Dict[str, str]:
        """Return {ENV_VAR: value} dict.  Called once per inject_env()."""

    def loaded_values(self) -> List[str]:
        """Return list of secret values loaded (for redactor registration)."""
        return list(self._load_secrets().values())


# ─── None provider (passthrough) ─────────────────────────────────────────────

class NoneProvider(SecretProvider):
    """No-op: use whatever is already in the environment."""

    def _load_secrets(self) -> Dict[str, str]:
        return {}


# ─── macOS Keychain provider ──────────────────────────────────────────────────

class KeychainProvider(SecretProvider):
    """Reads secrets from macOS Keychain using `security find-generic-password`.

    Expects a JSON blob stored under service "autonomous-wave-loop" with account
    "secrets", formatted as {"ENV_VAR": "value", ...}.
    Alternatively, pass explicit (service, account) pairs via items=[...].
    """

    def __init__(
        self,
        service: str = "autonomous-wave-loop",
        account: str = "secrets",
        items: Optional[List[Dict[str, str]]] = None,
    ) -> None:
        self._service = service
        self._account = account
        self._items = items or []

    def _load_secrets(self) -> Dict[str, str]:
        if sys.platform != "darwin":
            return {}
        result: Dict[str, str] = {}

        # Single-blob mode (JSON stored under service/account)
        if not self._items:
            val = self._keychain_get(self._service, self._account)
            if val:
                try:
                    import json
                    blob = json.loads(val)
                    if isinstance(blob, dict):
                        result.update({k: str(v) for k, v in blob.items()})
                except Exception:
                    pass
        else:
            for item in self._items:
                val = self._keychain_get(item["service"], item["account"])
                if val and "env_var" in item:
                    result[item["env_var"]] = val
        return result

    @staticmethod
    def _keychain_get(service: str, account: str) -> Optional[str]:
        try:
            proc = subprocess.run(
                [
                    "security", "find-generic-password",
                    "-s", service, "-a", account, "-w",
                ],
                capture_output=True, text=True, timeout=10, check=False,
            )
            if proc.returncode == 0:
                return proc.stdout.strip()
        except Exception:
            pass
        return None


# ─── SOPS + age provider ──────────────────────────────────────────────────────

class SOPSProvider(SecretProvider):
    """Loads secrets via `sops exec-env <secrets-file> env`.

    sops decrypts the file and exports variables into a subprocess env.
    We capture the env output by running `env` inside sops exec-env.
    """

    def __init__(self, secrets_file: str = ".secrets.enc.yaml") -> None:
        self._secrets_file = secrets_file

    def _load_secrets(self) -> Dict[str, str]:
        try:
            proc = subprocess.run(
                ["sops", "exec-env", self._secrets_file, "env"],
                capture_output=True, text=True, timeout=30, check=False,
            )
            if proc.returncode != 0:
                return {}
            return _parse_env_output(proc.stdout)
        except FileNotFoundError:
            return {}
        except Exception:
            return {}


# ─── dotenvx provider ─────────────────────────────────────────────────────────

class DotenvxProvider(SecretProvider):
    """Loads secrets via `dotenvx run -- env`.

    dotenvx decrypts .env.vault/.env and exports variables.
    """

    def __init__(self, env_file: str = ".env") -> None:
        self._env_file = env_file

    def _load_secrets(self) -> Dict[str, str]:
        try:
            proc = subprocess.run(
                ["dotenvx", "run", "-f", self._env_file, "--", "env"],
                capture_output=True, text=True, timeout=30, check=False,
            )
            if proc.returncode != 0:
                return {}
            return _parse_env_output(proc.stdout)
        except FileNotFoundError:
            return {}
        except Exception:
            return {}


# ─── Infisical provider ───────────────────────────────────────────────────────

class InfisicalProvider(SecretProvider):
    """Loads secrets via `infisical run -- env`.

    Requires `infisical` CLI and a valid .infisical.json / auth token.
    """

    def __init__(self, project_id: Optional[str] = None, env: str = "dev") -> None:
        self._project_id = project_id
        self._env = env

    def _load_secrets(self) -> Dict[str, str]:
        cmd = ["infisical", "run", "--env", self._env, "--", "env"]
        if self._project_id:
            cmd = ["infisical", "run", "--projectId", self._project_id, "--env", self._env, "--", "env"]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=30, check=False,
            )
            if proc.returncode != 0:
                return {}
            return _parse_env_output(proc.stdout)
        except FileNotFoundError:
            return {}
        except Exception:
            return {}


# ─── Factory ──────────────────────────────────────────────────────────────────

def build_provider(backend: str, **kwargs) -> SecretProvider:
    """Build a SecretProvider by backend name.

    Args:
        backend: one of 'keychain', 'sops', 'dotenvx', 'infisical', 'none'
        **kwargs: forwarded to the provider constructor
    """
    backend = backend.lower().strip()
    if backend == "keychain":
        return KeychainProvider(**kwargs)
    if backend == "sops":
        return SOPSProvider(**kwargs)
    if backend == "dotenvx":
        return DotenvxProvider(**kwargs)
    if backend == "infisical":
        return InfisicalProvider(**kwargs)
    if backend == "none":
        return NoneProvider()
    raise ValueError(f"Unknown secret backend: {backend!r}. "
                     f"Choose from: keychain, sops, dotenvx, infisical, none")


def build_redactor(provider: SecretProvider) -> SecretRedactor:
    """Build a SecretRedactor pre-loaded with secrets from the provider."""
    redactor = SecretRedactor(provider)
    for val in provider.loaded_values():
        redactor.register_value(val)
    return redactor


# ─── SQLite redaction helper ──────────────────────────────────────────────────

def scrub_sqlite_text_columns(db_path: str, redactor: SecretRedactor, tables_cols: Dict[str, List[str]]) -> int:
    """Scrub secret patterns from text columns in an existing SQLite database.

    Returns number of rows updated.

    Args:
        db_path: path to SQLite file
        redactor: SecretRedactor instance
        tables_cols: {table_name: [col1, col2, ...]} mapping
    """
    import sqlite3
    updated = 0
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        for table, cols in tables_cols.items():
            rows = conn.execute(f"SELECT rowid AS _rid_, * FROM {table}").fetchall()  # noqa: S608
            for row in rows:
                new_vals: Dict[str, str] = {}
                for col in cols:
                    try:
                        original = row[col]
                    except IndexError:
                        continue
                    if isinstance(original, str):
                        scrubbed = redactor.scrub(original)
                        if scrubbed != original:
                            new_vals[col] = scrubbed
                if new_vals:
                    sets = ", ".join(f"{c} = ?" for c in new_vals)
                    conn.execute(
                        f"UPDATE {table} SET {sets} WHERE rowid = ?",  # noqa: S608
                        [*new_vals.values(), row["_rid_"]],
                    )
                    updated += 1
        conn.commit()
    return updated


# ─── CLI entrypoint ───────────────────────────────────────────────────────────

def _parse_env_output(text: str) -> Dict[str, str]:
    """Parse `env` command output into a dict (handles multi-line values poorly — best-effort)."""
    result: Dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            result[k] = v
    return result


if __name__ == "__main__":
    import argparse
    import json

    ap = argparse.ArgumentParser(description="Secret management CLI")
    ap.add_argument("--secret-backend", default="none",
                    choices=["keychain", "sops", "dotenvx", "infisical", "none"])
    ap.add_argument("--scrub", metavar="TEXT", help="Scrub secrets from TEXT and print result")
    ap.add_argument("--list-env-keys", action="store_true",
                    help="Print injected env var names (not values)")
    args = ap.parse_args()

    provider = build_provider(args.secret_backend)
    redactor = build_redactor(provider)

    if args.scrub:
        print(redactor.scrub(args.scrub))
    elif args.list_env_keys:
        env = provider.inject_env(base_env={})
        print(json.dumps(sorted(env.keys()), indent=2))
    else:
        ap.print_help()
