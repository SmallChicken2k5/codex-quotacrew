from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime
from io import BytesIO, StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from codex_account_manager import antigravity_rotation as rotation
from codex_account_manager.antigravity import AntigravityProfiles
from codex_account_manager.antigravity_acp import AntigravityACP, AntigravityACPError
from codex_account_manager.antigravity_interruption import (
    HOOK_NAME,
    configure_hook,
    parse_stop,
    stop_hook,
    transcript,
)
from codex_account_manager.storage.database import connect


def _signin(email: str) -> rotation.SignIn:
    return rotation.SignIn.from_blob(
        json.dumps({"id_token_email": email, "token": {"fixture": email}}).encode()
    )


def _report(weekly: float, five_hour: float) -> dict:
    return {
        "status": "SUCCESS",
        "num_turns": 0,
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "buckets": [
                            {"id": "gemini-weekly", "remaining_fraction": weekly},
                            {"id": "gemini-5h", "remaining_fraction": five_hour},
                        ]
                    }
                ]
            },
        },
    }


@pytest.mark.parametrize(
    "weekly,five_hour,expected", [(0.3, 0.2, True), (0, 0.2, False), (0.3, 0, False)]
)
def test_checks_both_model_quota_windows(weekly, five_hour, expected):
    buckets = rotation._usage_buckets(_report(weekly, five_hour))
    assert rotation._remaining(buckets, "gemini", datetime.now(UTC)) is expected
    assert rotation._remaining(buckets, "3p", datetime.now(UTC)) is None


def test_expired_reset_cannot_trigger_a_switch():
    buckets = rotation._usage_buckets(_report(0, 0.8))
    buckets["gemini-weekly"]["reset_time"] = "2025-01-01T00:00:00Z"
    assert rotation._remaining(buckets, "gemini", datetime.now(UTC)) is None


@pytest.fixture
def failed_desktop_turn(tmp_path):
    ident = str(uuid4())
    root = tmp_path / ".gemini/antigravity"
    path = transcript(root, ident)
    path.parent.mkdir(parents=True)
    prompt = "Continue building the test feature."
    full_path = path.with_name("transcript_full.jsonl")
    content = f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nFixture\n</ADDITIONAL_METADATA>"
    for log in (path, full_path):
        log.write_text(
            json.dumps({"type": "USER_INPUT", "step_index": 4, "content": content}) + "\n",
            encoding="utf-8",
        )
    with closing(sqlite3.connect(root / "conversation_summaries.db")) as db, db:
        db.execute(
            "CREATE TABLE conversation_summaries (conversation_id, status, not_fully_idle, last_user_input_step_index)"
        )
        db.execute(
            "INSERT INTO conversation_summaries VALUES (?, 'CASCADE_RUN_STATUS_IDLE', 0, 4)",
            (ident,),
        )
    return {
        "hookEventName": "Stop",
        "terminationReason": "ERROR",
        "fullyIdle": True,
        "continuationActive": False,
        "error": "ResourceExhausted: You have exhausted your capacity on this model. Your quota will reset after 10m.",
        "conversationId": ident,
        "modelName": "gemini-4-neon-high",
        "transcriptPath": str(full_path),
        "lastUserInput": prompt,
        "cwd": str(tmp_path),
    }


@pytest.mark.parametrize(
    "patch",
    [
        {"error": "HTTP 429: capacity temporarily unavailable"},
        {"error": "image generation quota exceeded"},
        {"error": "context window quota exceeded"},
        {"terminationReason": "USER_CANCELED"},
        {"fullyIdle": False},
        {"continuationActive": True},
        {"lastUserInput": "Later request"},
    ],
)
def test_stop_hook_rejects_ambiguous_or_unrelated_failures(failed_desktop_turn, patch, tmp_path):
    args = "first@example.com", tmp_path / ".gemini"
    assert parse_stop(failed_desktop_turn, *args) is not None
    assert parse_stop({**failed_desktop_turn, **patch}, *args) is None


def test_stop_hook_config_preserves_existing_hooks(tmp_path):
    directory = tmp_path / "config"
    directory.mkdir()
    config = directory / "hooks.json"
    existing = {"keep": {"Stop": [{"command": "another-handler"}]}}
    config.write_text(json.dumps(existing), encoding="utf-8")
    exe = tmp_path / "Program with spaces" / "cx.exe"
    configure_hook(exe, enabled=True, gemini=tmp_path)
    with_hook = json.loads(config.read_text(encoding="utf-8"))
    assert with_hook["keep"] == existing["keep"]
    assert with_hook[HOOK_NAME]["Stop"][0]["command"] == f'"{exe}" antigravity-stop'
    configure_hook(exe, enabled=False, gemini=tmp_path)
    assert json.loads(config.read_text(encoding="utf-8")) == existing


async def test_acp_continuation_returns_if_the_transport_stalls():
    reader = asyncio.StreamReader()
    writer = SimpleNamespace(write=lambda _: None, drain=AsyncMock())
    client = AntigravityACP(SimpleNamespace(stdin=writer, stdout=reader))
    with pytest.raises(AntigravityACPError, match="did not confirm"):
        await client.request("session/prompt", {}, timeout=0.01, idle_timeout=True)


@pytest.mark.parametrize(
    "scenario", ["success", "full-only", "uncertain", "wrong-id", "other-busy", "newer-turn"]
)
async def test_desktop_quota_failover_continues_original_turn_at_most_once(
    scenario, failed_desktop_turn, migrated_db, accounts, monkeypatch, tmp_path
):
    first, second, active, writes = accounts
    await rotation.capture_signin()
    active[0] = second
    await rotation.capture_signin()
    active[0] = first
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(rotation.antigravity_ide, "running", lambda: False)
    ident = failed_desktop_turn["conversationId"]
    payload = json.dumps(failed_desktop_turn).encode()
    for _ in range(2):
        out = StringIO()
        stop_hook(BytesIO(payload), out)
        assert json.loads(out.getvalue()) == {"decision": "stop"}
    events = []

    async def quota(_, email, group):
        assert group == "gemini" and active[0].email == email
        return email == second.email

    async def close(_):
        events.append("closed")
        return True

    @asynccontextmanager
    async def acp(_, workspace, env, *, app_data_dir):
        assert workspace == tmp_path and app_data_dir == "antigravity"
        assert active[0].email == second.email

        async def request(method, params, **kwargs):
            if method == "initialize":
                return {
                    "result": {
                        "protocolVersion": 1,
                        "agentCapabilities": {"sessionCapabilities": {"resume": {}}},
                    }
                }
            assert params["sessionId"] == ident
            events.append(method)
            if method == "session/resume":
                return {
                    "result": {
                        "sessionId": str(uuid4()) if scenario == "wrong-id" else ident,
                        "models": {"currentModelId": "gemini-4-neon-high"},
                    }
                }
            assert method == "session/prompt"
            assert "Continue the unfinished work" in params["prompt"][0]["text"]
            if scenario == "uncertain":
                raise AntigravityACPError("connection lost")
            return {"result": {"stopReason": "end_turn"}}

        client = AntigravityACP(None)
        monkeypatch.setattr(client, "request", request)
        yield client

    monkeypatch.setattr(rotation, "_quota", quota)
    monkeypatch.setattr(rotation, "connect_acp", acp)
    monkeypatch.setattr(rotation.antigravity_app, "processes", lambda _: {1: 1})
    monkeypatch.setattr(rotation.antigravity_app, "close_for_switch", close)
    monkeypatch.setattr(rotation.antigravity_app, "reopen", lambda _: events.append("reopened"))
    if scenario == "full-only":
        Path(failed_desktop_turn["transcriptPath"]).with_name("transcript.jsonl").unlink()
    if scenario == "other-busy":
        database = tmp_path / ".gemini/antigravity/conversation_summaries.db"
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("INSERT INTO conversation_summaries VALUES ('another', 'RUNNING', 1, 1)")
    if scenario == "newer-turn":
        path = Path(failed_desktop_turn["transcriptPath"]).with_name("transcript.jsonl")
        with path.open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps({"type": "USER_INPUT", "step_index": 5, "content": "New turn"}) + "\n"
            )
    args = tmp_path / "agy.exe", tmp_path / "Antigravity.exe", first.email
    if scenario == "wrong-id":
        with pytest.raises(rotation.RotationError, match="original Antigravity conversation"):
            await rotation.continue_desktop(*args)
        assert writes == [second.email, first.email]
        assert events == ["closed", "session/resume", "reopened"]
    elif scenario in {"other-busy", "newer-turn"}:
        assert await rotation.continue_desktop(*args) == rotation.Rotation(first.email, False)
        assert events == writes == []
    else:
        assert await rotation.continue_desktop(*args) == rotation.Rotation(
            second.email, True, scenario != "uncertain"
        )
        assert writes == [second.email]
        assert events == ["closed", "session/resume", "session/prompt", "reopened"]
        active[0] = first
        stop_hook(BytesIO(payload), StringIO())
        assert await rotation.continue_desktop(*args) == rotation.Rotation(first.email, False)
        assert events.count("session/prompt") == 1


@pytest.mark.parametrize("failure", ["Model quota exhausted", "HTTP 429: overloaded"])
async def test_managed_cli_continues_only_the_verified_interrupted_turn(
    failure, migrated_db, accounts, monkeypatch, tmp_path, capsys
):
    first, second, _, _ = accounts
    ident = str(uuid4())
    model = "gemini-4-neon-high"
    prompt = "Complete task in the temporary work directory."
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    log = transcript(tmp_path / ".gemini/antigravity-cli", ident)
    log.parent.mkdir(parents=True)
    log.write_text(
        json.dumps(
            {
                "type": "USER_INPUT",
                "step_index": 0,
                "content": f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    async def start(*args, **kwargs):
        assert args[-4:] == ("--print", prompt, "--output-format", "json")
        data = {"status": "ERROR", "conversation_id": ident, "error": failure}
        return SimpleNamespace(
            returncode=1, communicate=AsyncMock(return_value=(json.dumps(data).encode(), None))
        )

    failover = AsyncMock(return_value=rotation.Rotation(second.email, True, True))
    monkeypatch.setattr(rotation.asyncio, "create_subprocess_exec", start)
    monkeypatch.setattr(
        rotation, "_rotate", AsyncMock(return_value=rotation.Rotation(first.email, False))
    )
    monkeypatch.setattr(rotation, "_continue_interrupted", failover)
    path = tmp_path / "agy.exe"
    result = await rotation.run_turn(path, "gemini", model, prompt, continue_on_quota=True)
    if failure.startswith("Model"):
        assert result == 0
        executable, account, turn = failover.await_args.args
        assert (executable, account, turn.key, turn.model) == (
            path,
            first,
            ("antigravity-cli", ident, 0),
            model,
        )
        assert "Continued the same Antigravity conversation" in capsys.readouterr().err
    else:
        assert result == 1
        failover.assert_not_awaited()


@pytest.fixture
def accounts(monkeypatch):
    first = _signin("first@example.com")
    second = _signin("second@example.com")
    active = [first]
    writes = []

    def activate(_executable, expected, signin):
        assert active[0].email == expected
        active[0] = signin
        writes.append(signin.email)

    monkeypatch.setattr(rotation, "_current", lambda: active[0])
    monkeypatch.setattr(rotation, "_activate", activate)
    monkeypatch.setattr(rotation, "_require_clients_closed", lambda *args: None)
    return first, second, active, writes


async def test_capture_encrypts_and_retains_the_account_label(migrated_db, accounts):
    first, _, _, _ = accounts
    await AntigravityProfiles().save(first.email, "My account")

    assert await rotation.capture_signin() == first.email
    async with connect() as db:
        row = await (
            await db.execute("SELECT alias, saved_signin FROM antigravity_profiles")
        ).fetchone()
    assert row[0] == "My account"
    if rotation.protection.available():
        assert row[1].startswith(rotation.protection.MAGIC)
        assert first.blob not in row[1]


async def test_refresh_active_quota_never_activates_a_different_signin(
    accounts, monkeypatch, tmp_path
):
    first, _, active, writes = accounts
    probe = AsyncMock(return_value=False)
    monkeypatch.setattr(rotation, "_quota", probe)
    agy = tmp_path / "agy.exe"
    assert await rotation.refresh_quota(agy, "gemini") == rotation.QuotaRefresh(first.email, False)
    with pytest.raises(rotation.RotationError, match="account changed"):
        await rotation.refresh_quota(agy, "gemini", expected_email="other@example.test")
    probe.assert_awaited_once_with(agy, first.email, "gemini")
    assert active[0] == first and writes == []


async def test_active_quota_uses_temporary_home_without_replacing_the_windows_signin(
    migrated_db, accounts, monkeypatch, tmp_path
):
    first, _, active, writes = accounts
    home = None

    async def communicate():
        return json.dumps(_report(0.5, 0.5)).encode(), None

    async def start(*args, cwd, env, **kwargs):
        nonlocal home
        home = Path(cwd)
        assert env["USERPROFILE"] == env["HOME"] == cwd
        assert home.is_dir()
        assert args[1:] == rotation._PRINT_USAGE_ARGS
        return SimpleNamespace(returncode=0, communicate=communicate)

    monkeypatch.setattr(rotation, "_cli_env", lambda: {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"})
    monkeypatch.setattr(rotation.asyncio, "create_subprocess_exec", start)
    assert await rotation.refresh_quota(tmp_path / "agy.exe", "gemini") == rotation.QuotaRefresh(
        first.email, True
    )
    assert home is not None and not home.exists()
    assert active[0] == first and writes == []


@pytest.mark.parametrize("candidate_quota", [True, False, None])
async def test_rotation_checks_destination_and_restores_on_failure(
    migrated_db, accounts, monkeypatch, tmp_path, candidate_quota
):
    first, second, active, writes = accounts
    await rotation.capture_signin()
    active[0] = second
    await rotation.capture_signin()
    active[0] = first

    async def quota(_executable, email, _group):
        return False if email == first.email else candidate_quota

    monkeypatch.setattr(rotation, "_quota", quota)
    agy = tmp_path / "agy.exe"
    if candidate_quota is True:
        assert await rotation.rotate(agy, "gemini") == rotation.Rotation(second.email, True)
        assert writes == [second.email]
    else:
        with pytest.raises(rotation.RotationError, match="no captured account"):
            await rotation.rotate(agy, "gemini")
        assert active[0] == first
        assert writes == [second.email, first.email]


async def test_failed_model_turn_switches_for_next_run_without_replaying(
    migrated_db, accounts, monkeypatch, tmp_path
):
    first, second, active, writes = accounts
    await rotation.capture_signin()
    active[0] = second
    await rotation.capture_signin()
    active[0] = first
    monkeypatch.setattr(rotation, "_quota", AsyncMock(side_effect=[True, False, True]))
    commands = []

    def failed(args, **kwargs):
        commands.append(args)
        return subprocess.CompletedProcess(args, 1)

    monkeypatch.setattr(rotation.subprocess, "run", failed)
    assert await rotation.run_turn(tmp_path / "agy.exe", "gemini", "model", "do work") == 1
    assert len(commands) == 1
    assert commands[0][-1] == "do work"
    assert writes == [second.email]


@pytest.mark.parametrize(
    "immediate,valid,reopen_fails",
    [(True, True, False), (True, False, False), (False, True, False), (True, True, True)],
)
async def test_desktop_switch_closes_probes_and_reopens(
    migrated_db, accounts, monkeypatch, tmp_path, caplog, immediate, valid, reopen_fails
):
    first, second, active, writes = accounts
    await rotation.capture_signin()
    active[0] = second
    await rotation.capture_signin()
    active[0] = first
    actions = []
    app = tmp_path / "Antigravity.exe"
    agy = tmp_path / "agy.exe"

    async def close(path):
        assert path == app
        assert active[0] == first
        actions.append("close")
        return True

    async def quota(path, email, group):
        assert path == agy and group == "gemini"
        if email == first.email:
            actions.append("current quota")
            return False
        assert active[0] == second
        actions.append("destination quota")
        if not valid:
            raise rotation.RotationError("Rejected saved sign-in.")
        return not immediate

    def reopen(path):
        assert path == app
        assert active[0] == (second if valid else first)
        actions.append("reopen")
        if reopen_fails:
            raise rotation.AccountManagerError("Could not reopen the desktop.")

    monkeypatch.setattr(rotation.antigravity_app, "close_for_switch", close)
    monkeypatch.setattr(rotation.antigravity_app, "reopen", reopen)
    monkeypatch.setattr(rotation, "_quota", quota)
    call = (
        rotation.switch_saved(agy, "gemini", second.email, app)
        if immediate
        else rotation.rotate(agy, "gemini", app)
    )
    with caplog.at_level("INFO", logger=rotation.__name__):
        if valid:
            assert await call == rotation.Rotation(second.email, True, reopen_failed=reopen_fails)
            assert writes == [second.email]
        else:
            with pytest.raises(rotation.RotationError, match="saved session could not be verified"):
                await call
            assert writes == [second.email, first.email]
    expected = ["close", "destination quota", "reopen"]
    assert actions == (expected if immediate else ["current quota", *expected])
    assert all(
        f"stage={stage}" in caplog.text
        for stage in ("prepare", "close_app", "verify", "reopen_app")
    )
    assert ("stage=restore" in caplog.text) is not valid
    assert ("could not reopen the app" in caplog.text) is reopen_fails
    assert first.email not in caplog.text and second.email not in caplog.text


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Credential Manager is required")
def test_windows_credential_round_trip_uses_only_temporary_entry(monkeypatch, tmp_path):
    import win32cred

    target = f"QuotaCrew.test.Antigravity.{uuid4()}"
    first = _signin("first@example.com")
    second = _signin("second@example.com")
    monkeypatch.setattr(rotation, "_TARGET", target)
    monkeypatch.setattr(rotation, "_require_clients_closed", lambda _: None)
    rotation._write_credential(target, first.blob)
    try:
        cli = tmp_path / "agy.exe"
        rotation._activate(cli, first.email, second)
        assert rotation._current() == second
        rotation._activate(cli, second.email, first)
        assert rotation._current() == first
    finally:
        win32cred.CredDelete(target, win32cred.CRED_TYPE_GENERIC, 0)


@pytest.mark.parametrize("layout", ["antigravity", "antigravity-ide"])
@pytest.mark.parametrize(
    "scenario",
    [
        "ok",
        "dirty",
        "busy",
        "no-backup",
        "wrong-folder",
        "quota-left",
        "rollback",
        "both",
        "simultaneous",
    ],
)
async def test_ide_rotation_never_replays(
    migrated_db, tmp_path, accounts, monkeypatch, failed_desktop_turn, layout, scenario
):
    from codex_account_manager import antigravity_monitor as monitor

    ide = rotation.antigravity_ide
    first, second, active, writes = accounts
    for signin in [second, first]:
        active[0] = signin
        await rotation.capture_signin()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    desktop = tmp_path / "Antigravity.exe" if scenario == "both" else None
    app = tmp_path / "Antigravity IDE.exe"
    cli = tmp_path / "agy.exe"
    folder = tmp_path if scenario != "wrong-folder" else tmp_path / ".gemini"
    window = ide.Window(app, 7, 1, 22, folder, layout, 8)
    event = failed_desktop_turn
    if layout != "antigravity":
        root = tmp_path / ".gemini/antigravity"
        import shutil

        shutil.copytree(root, root.with_name(layout))
        event["transcriptPath"] = event["transcriptPath"].replace("antigravity", layout)
    turn = parse_stop(event, first.email, tmp_path / ".gemini")
    assert turn and turn.surface == layout
    await rotation.remember_turn(turn)
    if scenario == "simultaneous":
        from dataclasses import replace

        await rotation.remember_turn(
            replace(turn, surface="antigravity" if layout != "antigravity" else "antigravity-ide")
        )
    monkeypatch.setattr(rotation.antigravity_app, "processes", lambda path: {7: 1})
    monkeypatch.setattr(ide, "authenticated", lambda _: True)
    events = []

    async def inspect(_):
        if scenario == "dirty":
            raise rotation.AccountManagerError(ide.BUSY)
        return window

    monkeypatch.setattr(ide, "inspect_window", inspect)
    monkeypatch.setattr(ide, "close", AsyncMock(side_effect=lambda _: events.append("close")))
    monkeypatch.setattr(ide, "reopen", lambda _: events.append("open"))
    monkeypatch.setattr(ide, "verify_reopened", AsyncMock())
    monkeypatch.setattr(rotation.antigravity_app, "close_for_switch", AsyncMock(return_value=True))
    monkeypatch.setattr(rotation.antigravity_app, "reopen", lambda _: events.append("app"))
    monkeypatch.setattr(
        rotation, "connect_acp", lambda *_args, **_kw: pytest.fail("Unexpected prompt")
    )
    if scenario == "busy":
        monkeypatch.setattr(rotation, "conversations_idle", lambda _: False)

    async def quota(_path, email, group):
        assert group == "gemini"
        return scenario == "quota-left" if email == first.email else scenario != "rollback"

    monkeypatch.setattr(rotation, "_quota", quota)
    probe = rotation._usage_buckets(_report(0 if scenario == "no-backup" else 1, 1))
    monkeypatch.setattr(monitor, "_fetch_quota", AsyncMock(return_value=(probe, second)))

    async def run():
        return await rotation.continue_desktop(cli, desktop, first.email, ide=app)

    if scenario in ("ok", "both"):
        assert await run() == rotation.Rotation(second.email, True)
        assert events == (["close", "app", "open"] if desktop else ["close", "open"])
        assert not await rotation.pending_turn(layout, first.email)
        assert (await run()).switched is False
        assert writes == [second.email]
    elif scenario == "rollback":
        with pytest.raises(rotation.RotationError):
            await run()
        assert writes == [second.email, first.email]
        assert events == ["close", "open"]
    else:
        if scenario in ("quota-left", "simultaneous"):
            assert not (await run()).switched
        else:
            with pytest.raises(rotation.AccountManagerError):
                await run()
        assert not writes and not events


def test_only_allow_exact_managed_hub(monkeypatch, tmp_path):
    ide = rotation.antigravity_ide
    app = tmp_path / "Antigravity IDE.exe"
    window = ide.Window(app, 7, 1, 22, tmp_path, "antigravity", 8)
    cli = tmp_path / "agy.exe"

    def process(pid):
        return SimpleNamespace(
            pid=pid,
            info={"name": "agy.exe", "exe": str(cli), "username": None},
            cmdline=lambda: ["agy.exe", "--hub", "--app_data_dir=antigravity"],
            parents=lambda: [SimpleNamespace(exe=lambda: str(app))],
        )

    clients = [process(8)]
    monkeypatch.setattr(rotation.psutil, "process_iter", lambda _: clients)
    rotation._require_clients_closed(cli, None, window)
    with pytest.raises(rotation.RotationError, match="CLI"):
        rotation._require_clients_closed(cli)
    clients.append(process(9))
    with pytest.raises(rotation.RotationError, match="CLI"):
        rotation._require_clients_closed(cli, None, window)


def test_ide_opt_in_and_package(tmp_paths, tmp_path):
    import zipfile

    ide = rotation.antigravity_ide
    assert not ide.enabled()
    ide.set_enabled(True)
    assert ide.enabled()
    ide.set_enabled(False)
    assert not ide.enabled()
    path = tmp_path / "guard.vsix"
    ide.build_guard(path)
    with zipfile.ZipFile(path) as bundle:
        data = json.loads(bundle.read("extension/package.json"))
        assert data["publisher"] + "." + data["name"] == ide.GUARD
        assert b"isDirty" in bundle.read("extension/extension.js")


async def test_ide_shared_log_cannot_be_replayed_later_by_desktop(
    failed_desktop_turn, accounts, migrated_db, tmp_path, monkeypatch
):
    first, _, _, writes = accounts
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(rotation.antigravity_ide, "running", lambda: True)
    for _ in range(2):
        stop_hook(BytesIO(json.dumps(failed_desktop_turn).encode()), StringIO())
    assert await rotation.pending_turn("antigravity", first.email) is None
    turn = await rotation.pending_turn("antigravity", first.email, include_ide=True)
    assert turn is not None and turn.data_dir == "antigravity"
    assert rotation.desktop_is_idle(turn, tmp_path / ".gemini")
    monkeypatch.setattr(rotation.antigravity_app, "processes", lambda _: {1: 1})
    result = await rotation.continue_desktop(
        tmp_path / "agy.exe", tmp_path / "Antigravity.exe", first.email
    )
    assert not result.switched and not writes


def test_ide_requires_auth_from_matching_hub(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    ide = rotation.antigravity_ide
    window = ide.Window(tmp_path / "Antigravity IDE.exe", 9, 1, 23, tmp_path, "antigravity", 12)
    log = tmp_path / ".gemini/antigravity/cli.log"
    log.parent.mkdir(parents=True)
    assert not ide.authenticated(window)
    for hub, valid, expected in [(112, "true", False), (12, "false", False), (12, "true", True)]:
        log.write_text(
            f"Starting language server process with pid {hub}\n[auth-status] rpc=get_auth_status valid={valid}\n"
        )
        assert ide.authenticated(window) is expected
