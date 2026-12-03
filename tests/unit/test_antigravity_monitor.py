from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from codex_account_manager import antigravity_monitor as monitor
from codex_account_manager import antigravity_rotation as rotation
from codex_account_manager.antigravity import AntigravityProfiles
from codex_account_manager.storage.database import connect

EMAIL = "backup@example.test"
OTHER = "desktop@example.test"


def _signin(email: str, token: str) -> bytes:
    return json.dumps({"id_token_email": email, "token": {"fixture": token}}).encode()


def _report() -> dict:
    return {
        "status": "SUCCESS",
        "num_turns": 0,
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "buckets": [{"id": "gemini-weekly", "remaining_fraction": 0.62}],
                    }
                ]
            },
        },
    }


@pytest.mark.skipif(sys.platform != "win32", reason="Windows backup quota provider")
@pytest.mark.parametrize("scenario", ["verified", "wrong-account", "shared-storage", "replaced"])
async def test_refresh_saved_account_verifies_identity_and_keeps_the_desktop_signin(
    scenario,
    migrated_db,
    monkeypatch,
):
    store = AntigravityProfiles()
    await store.save(EMAIL, "Backup")
    await store.save(OTHER, "Desktop")
    original, updated, replacement = (
        _signin(EMAIL, token) for token in ("first", "new", "replacement")
    )
    path = Path("agy.exe")
    homes = []

    # Use a fixture encryption mechanism and disallow desktop keyring operations entirely.
    monkeypatch.setattr(
        monitor.protection, "unprotect", lambda value, _: value.removeprefix(b"encrypted:")
    )
    monkeypatch.setattr(monitor.protection, "protect", lambda value, _: b"encrypted:" + value)

    def desktop_access(*args):
        pytest.fail("Reading backup quota touched the desktop keyring")

    monkeypatch.setattr(rotation, "_current", desktop_access)
    monkeypatch.setattr(rotation, "_activate", desktop_access)

    async def save_signin(value: bytes) -> None:
        async with connect() as db:
            await db.execute(
                "UPDATE antigravity_profiles SET saved_signin = ? WHERE email = ?",
                (b"encrypted:" + value, EMAIL),
            )
            await db.commit()

    async def usage(executable, home):
        assert executable == path
        assert (home / ".gemini/antigravity-cli/antigravity-oauth-token").read_bytes() == original
        homes.append(home)
        profile = home / ".gemini/antigravity-cli"
        identity = OTHER if scenario == "wrong-account" else EMAIL
        mode = (
            "Using Windows Credential Manager"
            if scenario == "shared-storage"
            else monitor._FILE_STORAGE_NOTICE
        )
        (profile / "cli.log").write_text(
            f"app.go:1] {mode}\nx server_oauth.go:226] OAuth: authenticated successfully as {identity}\n",
            encoding="utf-8",
        )
        (profile / "antigravity-oauth-token").write_bytes(updated)
        if scenario == "replaced":
            await save_signin(replacement)
        return _report()

    await save_signin(original)
    monkeypatch.setattr(monitor, "_read_usage", usage)
    if scenario == "verified":
        await monitor.refresh_saved_quota(path, EMAIL)
    else:
        with pytest.raises(rotation.RotationError, match="verify|changed"):
            await monitor.refresh_saved_quota(path, EMAIL)
    profiles = {profile.email: profile for profile in await store.list()}
    assert profiles[OTHER].observed_at is None
    assert len(homes) == 1 and not homes[0].exists()
    if scenario == "verified":
        assert profiles[EMAIL].observed_at and profiles[EMAIL].quota[0].fraction == 0.62
        assert (await rotation._saved_signins())[EMAIL] == b"encrypted:" + updated
    else:
        assert profiles[EMAIL].observed_at is None
        kept = replacement if scenario == "replaced" else original
        assert (await rotation._saved_signins())[EMAIL] == b"encrypted:" + kept


def test_quota_environment_excludes_inherited_accounts_and_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fixture")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "another-provider"))
    monkeypatch.setenv("AGY_ADC_AUTH", "true")
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "desktop"))
    private = tmp_path / "backup"
    env = monitor._probe_environment(private)
    assert env["USERPROFILE"] == str(private) == env["HOME"]
    assert env["APPDATA"] == str(private / "roaming")
    assert "GEMINI_API_KEY" not in env
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in env
    assert "AGY_ADC_AUTH" not in env


@pytest.mark.parametrize(
    ("code", "stdout", "stderr", "expected"),
    [
        (0, json.dumps(_report()).encode(), b"", None),
        (1, b"", b"unexpected error", "Could not read quota"),
        (0, b"non-JSON report", b"", "unreadable quota report"),
        (1, b'{"error":"invalid_grant"}', b"", "Sign in again"),
        (1, b"", b"Authentication required", "Sign in again"),
    ],
)
async def test_quota_cli_uses_the_print_command_supported_before_1_5_22(
    tmp_path, monkeypatch, code, stdout, stderr, expected
):
    class Process:
        returncode = code

        async def communicate(self):
            return stdout, stderr

    async def create(*args, **kwargs):
        # agy 1.5.20 accepts /usage in print mode, but has no usage subcommand.
        assert args[1:] == (
            "--settings",
            rotation._SETTINGS,
            "--print",
            "/usage",
            "--output-format",
            "json",
            "--print-timeout",
            "20s",
        )
        assert kwargs["cwd"] == tmp_path
        return Process()

    monkeypatch.setattr(monitor.asyncio, "create_subprocess_exec", create)
    if expected is None:
        assert await monitor._read_usage(Path("agy.exe"), tmp_path) == _report()
    else:
        with pytest.raises(rotation.RotationError, match=expected):
            await monitor._read_usage(Path("agy.exe"), tmp_path)


def test_abandoned_temp_probe_is_removed_without_touching_recent_or_unrelated_directories(
    migrated_db,
):
    root = migrated_db.data_dir / "antigravity-quota-probes"
    abandoned = root / "probe-old"
    recent = root / "probe-recent"
    unrelated = root / "unrelated"
    for folder in (abandoned, recent, unrelated):
        folder.mkdir(parents=True)
    for folder in (abandoned, unrelated):
        os.utime(folder, (1, 1))
    assert monitor._probe_root() == root.resolve()
    assert not abandoned.exists() and recent.exists() and unrelated.exists()
