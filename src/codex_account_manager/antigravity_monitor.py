"""Read saved account quotas through an isolated, unmodified Antigravity CLI."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from time import time

from codex_account_manager.antigravity import normalize_email, parse_buckets, record_statusline
from codex_account_manager.antigravity_rotation import (
    _PRINT_USAGE_ARGS,
    _PURPOSE,
    _SETTINGS,
    RotationError,
    SignIn,
    _locked,
    _saved_signins,
    _usage_buckets,
)
from codex_account_manager.core import protection
from codex_account_manager.core.files import atomic_write, restrict_access
from codex_account_manager.core.paths import paths

BACKUP_REFRESH_SECONDS = 300
_PROBE_TIMEOUT = 35
_MAX_RESPONSE = 256 * 1024
_MAX_LOG = 512 * 1024
_ABANDONED_AFTER = 3600
_FILE_STORAGE_NOTICE = "Using file-based token storage because SSH session detected"
_AUTHENTICATED = re.compile(
    r"\bserver_oauth\.go:\d+\] OAuth: authenticated successfully as ([^\s]+)$"
)
_SYSTEM_ENV = {
    "COMSPEC",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "PATH",
    "PATHEXT",
    "PROCESSOR_ARCHITECTURE",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMW6432",
    "SYSTEMDRIVE",
    "SYSTEMROOT",
    "WINDIR",
}


def _probe_environment(home: Path) -> dict[str, str]:
    env = {name.upper(): value for name, value in os.environ.items() if name.upper() in _SYSTEM_ENV}
    return {
        **env,
        "USERPROFILE": str(home),
        "HOME": str(home),
        "APPDATA": str(home / "roaming"),
        "LOCALAPPDATA": str(home / "local"),
        "TEMP": str(home),
        "TMP": str(home),
        # Native agy uses a per-home file store in its SSH mode instead of the desktop keyring.
        "SSH_CONNECTION": "127.0.0.1 49152 127.0.0.1 22",
        "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
    }


def _verify_identity(log_path: Path, expected: str) -> None:
    try:
        with log_path.open("r", encoding="utf-8", errors="replace") as stream:
            log = stream.read(_MAX_LOG + 1)
    except FileNotFoundError:
        raise RotationError("Antigravity could not verify the isolated quota account.") from None
    identities = {
        normalize_email(match[1])
        for line in log.splitlines()
        if (match := _AUTHENTICATED.search(line)) is not None
    }
    if len(log) > _MAX_LOG or _FILE_STORAGE_NOTICE not in log or identities != {expected}:
        raise RotationError("Antigravity could not verify the isolated quota account.")


async def _read_usage(executable: Path, home: Path) -> dict:
    process = await asyncio.create_subprocess_exec(
        str(executable),
        *_PRINT_USAGE_ARGS,
        cwd=home,
        env=_probe_environment(home),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        async with asyncio.timeout(_PROBE_TIMEOUT):
            output, error = await process.communicate()
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.communicate()
    if len(output) > _MAX_RESPONSE:
        raise RotationError("Antigravity returned an unreadable quota report.")
    if process.returncode:
        # Some CLI versions place errors in the JSON output instead of stderr.
        message = output.lower() + error[:_MAX_RESPONSE].lower()
        if any(
            marker in message
            for marker in (
                b"authentication required",
                b"not signed in",
                b"invalid_grant",
                b"token has been expired or revoked",
            )
        ):
            raise RotationError(
                "Sign in again to refresh quota for this saved Antigravity account."
            )
        raise RotationError("Could not read quota from the Antigravity CLI.")
    try:
        report = json.loads(output)
    except (ValueError, RecursionError):
        raise RotationError("Antigravity returned an unreadable quota report.") from None
    if not isinstance(report, dict):
        raise RotationError("Antigravity returned an unreadable quota report.")
    return report


def _probe_root() -> Path:
    root = paths.data_dir / "antigravity-quota-probes"
    root.mkdir(exist_ok=True)
    restrict_access(root)
    root = root.resolve(strict=True)
    cutoff = time() - _ABANDONED_AFTER
    for entry in root.glob("probe-*"):
        try:
            info = entry.lstat()
            if (
                stat.S_ISDIR(info.st_mode)
                and not getattr(info, "st_file_attributes", 0) & 0x400
                and info.st_mtime < cutoff
                and entry.resolve(strict=True).parent == root
            ):
                shutil.rmtree(entry)
        except OSError:
            continue
    return root


async def _fetch_quota(executable: Path, signin: SignIn) -> tuple[dict, SignIn]:
    try:
        with tempfile.TemporaryDirectory(prefix="probe-", dir=_probe_root()) as folder:
            home = Path(folder).resolve(strict=True)
            restrict_access(home)
            profile = home / ".gemini/antigravity-cli"
            token = profile / "antigravity-oauth-token"
            atomic_write(token, signin.blob)
            atomic_write(profile / "settings.json", _SETTINGS.encode())
            report = await _read_usage(executable, home)
            _verify_identity(profile / "cli.log", signin.email)
            updated = SignIn.from_blob(token.read_bytes())
            if updated.email != signin.email:
                raise RotationError("Antigravity could not verify the isolated quota account.")
            buckets = _usage_buckets(report)
            if report.get("num_turns") != 0 or not parse_buckets(buckets):
                raise RotationError("agy did not return any usable Antigravity quota windows.")
            return buckets, updated
    except TimeoutError:
        raise RotationError("Antigravity quota check could not complete.") from None
    except OSError:
        raise RotationError(
            "QuotaCrew could not access the local files needed to refresh backup quota."
        ) from None


async def refresh_saved_quota(executable: Path, email: str) -> None:
    """Verify a saved account's quota without replacing the Windows sign-in."""
    if sys.platform != "win32":
        raise RotationError("Reading saved Antigravity account quota requires Windows.")
    with _locked():
        encrypted = (await _saved_signins()).get(email)
        if encrypted is None:
            raise RotationError("Save the Antigravity sign-in before refreshing this account.")
        try:
            original = SignIn.from_blob(protection.unprotect(encrypted, _PURPOSE))
            if original.email != email:
                raise RotationError("Antigravity could not verify the isolated quota account.")
            buckets, updated = await _fetch_quota(executable, original)
            refreshed = protection.protect(updated.blob, _PURPOSE) if updated != original else None
            saved = await asyncio.to_thread(
                record_statusline,
                {"product": "antigravity", "email": email, "quota": buckets},
                expected_signin=encrypted,
                refreshed_signin=refreshed,
            )
        except protection.CredentialProtectionError:
            raise RotationError(
                "Sign in again to refresh quota for this saved Antigravity account."
            ) from None
        except sqlite3.Error:
            raise RotationError(
                "Antigravity quota could not be saved. Try refreshing again."
            ) from None
        if not saved:
            raise RotationError("The saved Antigravity account changed during the quota check.")
