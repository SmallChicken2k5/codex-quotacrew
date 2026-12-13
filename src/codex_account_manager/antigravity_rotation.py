"""Experimental saved account switching for Antigravity on Windows."""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Awaitable, Callable
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import psutil

from codex_account_manager.antigravity import normalize_email, parse_buckets, record_statusline
from codex_account_manager.antigravity_acp import AntigravityACPError, connect_acp, valid_session_id
from codex_account_manager.antigravity_interruption import (
    InterruptedTurn,
    conversations_idle,
    desktop_is_idle,
    latest_turn_input,
    model_group,
    pending_turn,
    quota_failure,
    remember_turn,
    set_state,
)
from codex_account_manager.core import protection
from codex_account_manager.core.errors import AccountManagerError
from codex_account_manager.core.logging import get_logger
from codex_account_manager.core.operation_lock import ANTIGRAVITY_ROTATION_LOCK, OperationLock
from codex_account_manager.core.paths import paths
from codex_account_manager.platform import antigravity_app, antigravity_ide
from codex_account_manager.storage.database import connect

log = get_logger(__name__)
_TARGET = "gemini:antigravity"
_PURPOSE = b"QuotaCrew Antigravity Windows sign-in v1"
_SETTINGS = '{"modelProvider":"","useG1Credits":false}'
_PRINT_USAGE_ARGS = (
    "--settings",
    _SETTINGS,
    "--print",
    "/usage",
    "--output-format",
    "json",
    "--print-timeout",
    "20s",
)


class _Credential(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


class RotationError(AccountManagerError):
    pass


@dataclass(frozen=True)
class SignIn:
    email: str
    blob: bytes = field(repr=False)

    @classmethod
    def from_blob(cls, blob: bytes) -> SignIn:
        try:
            data = json.loads(blob)
            email = normalize_email(data.get("id_token_email")) if isinstance(data, dict) else None
            if email and isinstance(data.get("token"), dict) and data["token"]:
                return cls(email, blob)
        except (ValueError, RecursionError):
            pass
        raise RotationError("Antigravity's saved sign-in has no verifiable account email.")


@dataclass(frozen=True)
class Rotation:
    email: str
    switched: bool
    continued: bool | None = None
    reopen_failed: bool = False


@dataclass(frozen=True)
class QuotaRefresh:
    email: str
    remaining: bool | None


def find_cli(executable: Path | None = None) -> Path:
    if sys.platform != "win32":
        raise RotationError("Experimental Antigravity rotation requires Windows.")
    if executable is not None:
        if executable.is_file() and executable.suffix.lower() == ".exe":
            return executable.resolve()
        raise RotationError("The supplied Antigravity CLI executable could not be found.")
    located = shutil.which("agy.exe")
    if located:
        return Path(located).resolve()
    home = Path.home()
    local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData/Local")
    for path in (
        local / "agy/bin/agy.exe",
        home / "AppData/Local/agy/bin/agy.exe",
        Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Google/antigravity-cli/agy.exe",
        home / ".gemini/bin/agy.exe",
        paths.shared_codex_home / "tools/antigravity-cli/agy.exe",
    ):
        if path.is_file():
            return path.resolve()
    raise RotationError("Antigravity CLI (agy.exe) was not found. Supply its path with --agy.")


def _current() -> SignIn:
    if sys.platform != "win32":
        raise RotationError("Experimental Antigravity rotation requires Windows.")
    import pywintypes
    import win32cred

    try:
        record = win32cred.CredRead(_TARGET, win32cred.CRED_TYPE_GENERIC, 0)
    except pywintypes.error:
        raise RotationError("Sign in to Antigravity with Google before using rotation.") from None
    return SignIn.from_blob(record["CredentialBlob"])


def _require_clients_closed(
    executable: Path, desktop: Path | None = None, window: antigravity_ide.Window | None = None
) -> None:
    user = psutil.Process().username().casefold()
    cli_names = {"agy.exe", executable.name.casefold()}
    for process in psutil.process_iter(["name", "exe", "username"]):
        name = (process.info["name"] or "").casefold()
        owner = process.info["username"]
        path = process.info["exe"] or ""
        if owner is not None and owner.casefold() != user:
            continue
        if (
            desktop is not None
            and path
            and Path(path) in (desktop, desktop.parent / "resources/bin/language_server.exe")
        ):
            continue
        if window is not None and (
            (path and Path(path) == window.app)
            or (
                process.pid == window.hub
                and antigravity_ide.hub_surface(process, window.app) == window.surface
            )
        ):
            continue
        if name in cli_names | {"antigravity.exe", "antigravity ide.exe"} or (
            name == "language_server.exe" and (not path or "antigravity" in path.casefold())
        ):
            if name in cli_names:
                log.info("Antigravity switch blocked: separate CLI session is open")
                raise RotationError(
                    "Close the separate Antigravity CLI (agy) session and try again."
                )
            log.info("Antigravity switch blocked: another Antigravity client is open")
            raise RotationError(
                "Close the Antigravity IDE or other Antigravity windows and try again."
            )


def _write_credential(target: str, blob: bytes) -> None:
    if sys.platform != "win32":
        raise RotationError("Experimental Antigravity rotation requires Windows.")
    import win32cred

    # pywin32's writer converts its input to UTF-16. Antigravity uses UTF-8 bytes.
    payload = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    credential = _Credential(
        Type=win32cred.CRED_TYPE_GENERIC,
        TargetName=target,
        UserName="antigravity",
        CredentialBlobSize=len(blob),
        CredentialBlob=payload,
        Persist=win32cred.CRED_PERSIST_LOCAL_MACHINE,
    )
    write = ctypes.WinDLL("advapi32", use_last_error=True).CredWriteW
    write.argtypes = [ctypes.POINTER(_Credential), wintypes.DWORD]
    write.restype = wintypes.BOOL
    try:
        if not write(ctypes.byref(credential), 0):
            raise RotationError("Windows could not activate the saved Antigravity sign-in.")
    finally:
        ctypes.memset(payload, 0, len(blob))


def _activate(executable: Path, expected: str, signin: SignIn) -> None:
    _require_clients_closed(executable)
    if _current().email != expected:
        raise RotationError(
            "The Antigravity account changed outside QuotaCrew. Recheck the sign-in."
        )
    _write_credential(_TARGET, signin.blob)


def _locked() -> OperationLock:
    return OperationLock(paths.data_dir / ANTIGRAVITY_ROTATION_LOCK)


async def capture_signin() -> str:
    with _locked():
        signin = _current()
        encrypted = protection.protect(signin.blob, _PURPOSE)
        async with connect() as db:
            await db.execute(
                "INSERT INTO antigravity_profiles (email, alias, saved_signin) VALUES (?, ?, ?) "
                "ON CONFLICT (email) DO UPDATE SET saved_signin = excluded.saved_signin",
                (signin.email, signin.email, encrypted),
            )
            await db.commit()
    return signin.email


async def _saved_signins() -> dict[str, bytes]:
    async with connect() as db:
        records = await (
            await db.execute(
                "SELECT email, saved_signin FROM antigravity_profiles WHERE saved_signin IS NOT NULL "
                "ORDER BY preferred DESC, alias COLLATE NOCASE, email"
            )
        ).fetchall()
    return {row[0]: row[1] for row in records}


async def _refresh_saved(signin: SignIn) -> None:
    encrypted = protection.protect(signin.blob, _PURPOSE)
    async with connect() as db:
        await db.execute(
            "UPDATE antigravity_profiles SET saved_signin = ? WHERE email = ? AND saved_signin IS NOT NULL",
            (encrypted, signin.email),
        )
        await db.commit()


def _cli_env() -> dict[str, str]:
    if os.environ.get("SSH_CONNECTION") or os.environ.get("AGY_ADC_AUTH", "").lower() == "true":
        raise RotationError("Quota rotation requires a local Windows Google sign-in in agy.")
    return {**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}


def _usage_buckets(report: object) -> dict:
    if not isinstance(report, dict) or report.get("status") != "SUCCESS":
        raise RotationError("agy did not return a successful quota report.")
    command = report.get("command")
    data = (
        command.get("data")
        if isinstance(command, dict) and command.get("name") == "usage"
        else None
    )
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list) or not groups:
        raise RotationError("This agy version did not return structured quota groups.")
    buckets: dict[str, dict] = {}
    for group in groups:
        items = group.get("buckets") if isinstance(group, dict) else None
        if not isinstance(items, list):
            raise RotationError("agy returned an unreadable quota group.")
        for bucket in items:
            key = bucket.get("id") if isinstance(bucket, dict) else None
            if not isinstance(key, str) or key in buckets:
                raise RotationError("agy returned an unreadable quota bucket.")
            buckets[key] = bucket
    return buckets


async def _quota(executable: Path, email: str, group: str) -> bool | None:
    if _current().email != email:
        raise RotationError("The Antigravity account changed before the quota check.")
    try:
        # Windows Credential Manager is per user. Isolating the CLI home and
        # working directory keeps quota reads from loading interactive MCP and plugins.
        with TemporaryDirectory(prefix="quotacrew-agy-usage-") as directory:
            process = await asyncio.create_subprocess_exec(
                str(executable),
                *_PRINT_USAGE_ARGS,
                cwd=directory,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env={**_cli_env(), "USERPROFILE": directory, "HOME": directory},
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                async with asyncio.timeout(35):
                    stdout, _ = await process.communicate()
            finally:
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    await process.communicate()
    except TimeoutError:
        log.info("Antigravity quota verification timed out")
        raise RotationError("Antigravity quota check could not complete.") from None
    except OSError:
        raise RotationError("Antigravity quota check could not complete.") from None
    if _current().email != email:
        raise RotationError("The Antigravity account changed during the quota check.")
    if process.returncode:
        raise RotationError("agy could not read quota for the signed-in account.")
    try:
        report = json.loads(stdout)
        raw = _usage_buckets(report)
    except (ValueError, RecursionError):
        raise RotationError("agy returned an unreadable quota report.") from None
    if report.get("num_turns") != 0 or not parse_buckets(raw):
        raise RotationError("agy did not return any usable Antigravity quota windows.")
    await asyncio.to_thread(
        record_statusline, {"product": "antigravity", "email": email, "quota": raw}
    )
    return _remaining(raw, group, datetime.now(UTC))


def _remaining(raw: dict, group: str, now: datetime) -> bool | None:
    # A missing or elapsed window cannot establish that the account is usable.
    names = {name for name in raw if name.startswith(f"{group}-")}
    readings = {
        item.name: item
        for item in parse_buckets(raw)
        if item.name in names and not item.disabled and (item.reset is None or item.reset > now)
    }
    if any(item.fraction == 0 or item.amount == 0 for item in readings.values()):
        return False
    if f"{group}-weekly" not in readings or names != readings.keys():
        return None
    if any(item.fraction is None and item.amount is None for item in readings.values()):
        return None
    return True


async def _rotate(
    executable: Path, group: str, desktop: Path | None = None, *, ide: Path | None = None
) -> Rotation:
    if group not in {"gemini", "3p"}:
        raise RotationError("Choose the gemini or 3p quota group.")
    current = _current()
    remaining = await _quota(executable, current.email, group)
    if remaining is True:
        return Rotation(current.email, False)
    if remaining is None:
        raise RotationError("agy could not establish the remaining quota for the selected group.")

    return await _switch(executable, current, group, desktop, ide=ide)


async def _switch(
    executable: Path,
    current: SignIn,
    group: str,
    desktop: Path | None,
    target: str | None = None,
    *,
    ide: Path | None = None,
    before_close: Callable[[], Awaitable[bool]] | None = None,
    continuation: Callable[[str], Awaitable[bool]] | None = None,
    progress: Callable[[str], None] | None = None,
) -> Rotation:
    started = monotonic()
    manual = target is not None

    def report(stage: str, message: str) -> None:
        log.info(
            "Antigravity switch stage=%s manual=%s elapsed_ms=%.0f",
            stage,
            manual,
            (monotonic() - started) * 1000,
        )
        if progress is not None:
            progress(message)

    report("prepare", "Checking saved Antigravity sign-ins…")
    saved = await _saved_signins()
    if current.email not in saved:
        raise RotationError("Capture the current sign-in before enabling quota-based rotation.")
    candidates = []
    for email, encrypted in saved.items():
        if email == current.email or (target is not None and email != target):
            continue
        try:
            candidate = SignIn.from_blob(protection.unprotect(encrypted, _PURPOSE))
        except (RotationError, protection.CredentialProtectionError):
            continue
        if candidate.email == email:
            candidates.append(candidate)
    if not candidates:
        raise RotationError("Save an Antigravity sign-in for a destination account first.")

    if desktop is not None:
        desktop = desktop.resolve()
    window = None
    if ide is not None and antigravity_app.processes(ide):
        window = await antigravity_ide.inspect_window(ide)
        if not antigravity_ide.authenticated(window):
            raise AccountManagerError(antigravity_ide.NOT_READY)
        _require_clients_closed(executable, desktop, window)
        # Check saved accounts before disturbing any open window.
        from codex_account_manager.antigravity_monitor import _fetch_quota

        for destination in candidates:
            try:
                buckets, updated = await _fetch_quota(executable, destination)
            except RotationError:
                continue
            await _refresh_saved(updated)
            if manual or _remaining(buckets, group, datetime.now(UTC)) is True:
                candidates = [updated]
                break
        else:
            raise RotationError("No saved account could be verified before restarting the IDE.")
        roots = {window.surface}
        if desktop is not None and antigravity_app.processes(desktop):
            roots.add("antigravity")
        for surface in roots:
            if not await asyncio.to_thread(conversations_idle, Path.home() / ".gemini" / surface):
                raise AccountManagerError(antigravity_ide.UNSAFE)
        _require_clients_closed(executable, desktop, window)
    else:
        _require_clients_closed(executable, desktop)
    if before_close is not None and not await before_close():
        return Rotation(current.email, False)
    if _current().email != current.email:
        raise RotationError("The Antigravity account changed before rotation.")
    reopen = False
    restore_ide = False
    result: Rotation | None = None
    session_unavailable = False
    try:
        if window is not None:
            report("close_ide", "Closing Antigravity IDE…")
            await antigravity_ide.close(window)
            restore_ide = True
            _require_clients_closed(executable, desktop)
            if desktop is not None and antigravity_app.processes(desktop):
                if not await asyncio.to_thread(
                    conversations_idle, Path.home() / ".gemini/antigravity"
                ):
                    raise AccountManagerError(antigravity_ide.UNSAFE)
        if desktop is not None:
            report("close_app", "Closing Antigravity App…")
            reopen = await antigravity_app.close_for_switch(desktop)
        original = _current()
        if original.email != current.email:
            raise RotationError("The Antigravity account changed before rotation.")
        await _refresh_saved(original)
        for candidate in candidates:
            report("activate", "Activating the saved Antigravity sign-in…")
            _activate(executable, original.email, candidate)
            try:
                report("verify", "Verifying the selected Antigravity sign-in…")
                available = await _quota(executable, candidate.email, group)
                if available is True or manual:
                    refreshed = _current()
                    if refreshed.email != candidate.email:
                        raise RotationError("The selected sign-in changed during rotation.")
                    await _refresh_saved(refreshed)
                    continued = await continuation(candidate.email) if continuation else None
                    result = Rotation(candidate.email, True, continued)
                    break
            except AntigravityACPError:
                log.info("Antigravity switch could not resume the conversation")
                session_unavailable = True
            except RotationError:
                log.warning("Antigravity switch destination verification failed")
                if manual:
                    raise RotationError(
                        "The saved session could not be verified. Sign in again and save the updated session."
                    ) from None
            finally:
                if result is None:
                    report("restore", "Restoring the previous Antigravity sign-in…")
                    _activate(executable, candidate.email, original)
        else:
            if session_unavailable:
                raise RotationError(
                    "The backup sign-ins could not reopen the original Antigravity conversation."
                )
            raise RotationError(
                "Quota is exhausted and no captured account has verified quota for this group."
            )
    finally:
        try:
            if desktop is not None and (reopen or (ide is None and manual and result is not None)):
                report("reopen_app", "Reopening Antigravity App…")
                try:
                    antigravity_app.reopen(desktop)
                except AccountManagerError:
                    log.warning("Antigravity switch could not reopen the app")
                    if not manual or result is None:
                        raise
                    result = Rotation(result.email, True, result.continued, reopen_failed=True)
        finally:
            if window is not None and restore_ide:
                report("reopen_ide", "Reopening Antigravity IDE…")
                antigravity_ide.reopen(window)
                if result is not None:
                    await antigravity_ide.verify_reopened(window)
                    if _current().email != result.email:
                        raise RotationError(
                            "The Antigravity account changed during the IDE restart."
                        )
    assert result is not None
    log.info(
        "Antigravity switch completed manual=%s elapsed_ms=%.0f",
        manual,
        (monotonic() - started) * 1000,
    )
    return result


async def rotate(
    executable: Path, group: str, desktop: Path | None = None, *, ide: Path | None = None
) -> Rotation:
    with _locked():
        return await _rotate(executable, group, desktop, ide=ide)


async def refresh_quota(
    executable: Path, group: str, *, expected_email: str | None = None
) -> QuotaRefresh:
    """Read the shared active sign-in without moving it or reopening Antigravity."""
    with _locked():
        email = _current().email
        if expected_email is not None and email != expected_email:
            raise RotationError("The Antigravity account changed before the quota check.")
        return QuotaRefresh(email, await _quota(executable, email, group))


async def switch_saved(
    executable: Path,
    group: str,
    target: str,
    desktop: Path | None,
    *,
    ide: Path | None = None,
    progress: Callable[[str], None] | None = None,
) -> Rotation:
    try:
        async with _locked().wait(timeout=10):
            current = _current()
            if current.email == target:
                log.info("Antigravity manual switch: destination already active")
                return Rotation(current.email, False)
            return await _switch(
                executable, current, group, desktop, target, ide=ide, progress=progress
            )
    except Exception as error:
        log.warning("Antigravity manual switch failed error=%s", type(error).__name__)
        raise


async def _continue_interrupted(
    executable: Path, current: SignIn, turn: InterruptedTurn, *, desktop: Path | None = None
) -> Rotation:
    gemini = Path.home() / ".gemini"

    async def can_close() -> bool:
        return await asyncio.to_thread(desktop_is_idle, turn, gemini)

    if current.email != turn.email or (desktop is not None and not await can_close()):
        return Rotation(current.email, False)
    remaining = await _quota(executable, current.email, turn.group)
    if remaining is not False:
        if remaining is True:
            await set_state(turn, "pending", "needs_review")
        return Rotation(current.email, False)

    async def resume(email: str) -> bool:
        original = await asyncio.to_thread(
            latest_turn_input, gemini / turn.surface, turn.session_id
        )
        if original is None or original[0] != turn.step_index or not turn.workspace.is_dir():
            raise AntigravityACPError(
                "The original Antigravity turn changed before it could continue."
            )
        async with connect_acp(
            executable, turn.workspace, _cli_env(), app_data_dir=turn.surface
        ) as client:
            session = await client.resume(turn.session_id, turn.workspace)
            await client.select_model(turn.session_id, session, turn.model)
            if _current().email != email:
                raise RotationError("The Antigravity account changed before the prompt was sent.")
            if not await set_state(turn, "pending", "sending"):
                raise RotationError("QuotaCrew has already handled this Antigravity turn.")
            finished = False
            try:
                finished = await client.continue_turn(turn.session_id, show_output=desktop is None)
            except AntigravityACPError:
                pass
            finally:
                await set_state(turn, "sending", "finished" if finished else "needs_review")
            return finished

    try:
        return await _switch(
            executable,
            current,
            turn.group,
            desktop,
            before_close=can_close,
            continuation=resume,
        )
    except RotationError:
        await set_state(turn, "pending", "needs_review")
        raise


async def continue_desktop(
    executable: Path, desktop: Path | None, expected_email: str, *, ide: Path | None = None
) -> Rotation:
    with _locked():
        current = _current()
        unchanged = Rotation(current.email, False)
        if current.email != expected_email:
            return unchanged
        turn = await pending_turn("antigravity", current.email, include_ide=ide is not None)
        if turn is None:
            return unchanged
        if ide is not None and antigravity_app.processes(ide):
            # 2.10 may store both App and IDE conversations under "antigravity".
            # Never replay a turn into an ambiguous client.
            window = await antigravity_ide.inspect_window(ide)
            if (
                turn.data_dir != window.surface
                or turn.workspace.resolve() != window.folder.resolve()
            ):
                raise AccountManagerError(antigravity_ide.UNSAFE)

            async def still_idle() -> bool:
                return (
                    await pending_turn("antigravity", current.email, include_ide=True) == turn
                    and await asyncio.to_thread(desktop_is_idle, turn, Path.home() / ".gemini")
                    and await antigravity_ide.inspect_window(ide) == window
                )

            if not await still_idle():
                return unchanged
            remaining = await _quota(executable, current.email, turn.group)
            if remaining is not False:
                if remaining is True:
                    await set_state(turn, "pending", "needs_review")
                return unchanged

            async def claim() -> bool:
                # Persist before shutdown so a crash cannot trigger a second restart.
                return await still_idle() and await set_state(turn, "pending", "needs_review")

            return await _switch(
                executable, current, turn.group, desktop, ide=ide, before_close=claim
            )
        if (
            turn.surface != "antigravity"
            or desktop is None
            or not antigravity_app.processes(desktop)
        ):
            return unchanged
        return await _continue_interrupted(executable, current, turn, desktop=desktop)


async def _managed_turn(
    executable: Path, selection: Rotation, group: str, model: str, prompt: str
) -> int:
    process = await asyncio.create_subprocess_exec(
        str(executable),
        "--settings",
        _SETTINGS,
        "--model",
        model,
        "--disable-slash-commands",
        "--print",
        prompt,
        "--output-format",
        "json",
        stdout=asyncio.subprocess.PIPE,
        stdin=asyncio.subprocess.DEVNULL,
        env=_cli_env(),
    )
    try:
        stdout, _ = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()
    try:
        data = json.loads(stdout)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        if stdout:
            print(stdout.decode(errors="replace"), end="", flush=True)
        return process.returncode or 1
    response = data.get("response")
    if isinstance(response, str) and response:
        print(response, end="" if response.endswith("\n") else "\n", flush=True)
    session_id = data.get("conversation_id")
    error = data.get("error")
    if data.get("status") == "SUCCESS":
        return process.returncode or 0
    if isinstance(error, str) and error:
        print(error, file=sys.stderr, flush=True)
    if (
        data.get("status") != "ERROR"
        or not isinstance(session_id, str)
        or not valid_session_id(session_id)
        or not quota_failure(error)
        or model_group(model) != group
    ):
        return process.returncode or 1
    current = _current()
    if current.email != selection.email:
        raise RotationError("The Antigravity account changed while the turn ran.")
    surface = "antigravity-cli"
    original = await asyncio.to_thread(
        latest_turn_input, Path.home() / ".gemini" / surface, session_id
    )
    if original is None or original[1].strip() != prompt.strip():
        return process.returncode or 1
    turn = InterruptedTurn(surface, session_id, original[0], current.email, model, Path.cwd())
    await remember_turn(turn)
    if await pending_turn(surface, current.email, session_id=session_id) != turn:
        return process.returncode or 1
    result = await _continue_interrupted(executable, current, turn)
    if result.continued:
        print(
            f"\nContinued the same Antigravity conversation with {result.email}.", file=sys.stderr
        )
        return 0
    if result.switched:
        print(
            "Check the Antigravity conversation before retrying the continuation.", file=sys.stderr
        )
    return process.returncode or 1


async def run_turn(
    executable: Path, group: str, model: str, prompt: str, *, continue_on_quota: bool = False
) -> int:
    with _locked():
        selection = await _rotate(executable, group)
        if selection.switched:
            print(f"Antigravity switched to {selection.email}.", file=sys.stderr, flush=True)
        if _current().email != selection.email:
            raise RotationError("The Antigravity account changed before the prompt was sent.")
        if continue_on_quota:
            return await _managed_turn(executable, selection, group, model, prompt)
        result = subprocess.run(
            [
                str(executable),
                "--settings",
                _SETTINGS,
                "--model",
                model,
                "--disable-slash-commands",
                "--print",
                prompt,
            ],
            env=_cli_env(),
            check=False,
        )
        if result.returncode > 0:
            # A failed turn may have already run tools. Only prepare the next turn.
            try:
                if _current().email != selection.email:
                    raise RotationError("The Antigravity account changed while the turn ran.")
                next_selection = await _rotate(executable, group)
                if next_selection.switched:
                    print(
                        f"Next Antigravity turn will use {next_selection.email}.", file=sys.stderr
                    )
            except RotationError as exc:
                print(f"Antigravity quota recheck: {exc}", file=sys.stderr)
        return result.returncode
