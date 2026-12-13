"""Windows standalone Antigravity IDE. A local extension checks editor state on demand."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import psutil

from codex_account_manager.core.errors import AccountManagerError
from codex_account_manager.core.files import atomic_write
from codex_account_manager.core.paths import paths
from codex_account_manager.core.windows_shell import launch_from_explorer
from codex_account_manager.platform import antigravity_app

NAME = "Antigravity IDE.exe"
GUARD = "quotacrew.ide-guard"
NOT_READY = "Open one trusted local folder and reload the IDE with QuotaCrew IDE Guard enabled."
BUSY = "Save changes and close terminals, tasks and debug sessions before switching."
UNSAFE = "Waiting for Antigravity to finish its work. No account was changed."


def executable() -> Path | None:
    if sys.platform != "win32":
        return None
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    for base in (
        local / "Programs",
        Path.home() / "AppData/Local/Programs",
        Path(os.environ.get("ProgramFiles", "C:/Program Files")),
    ):
        app = base / "Antigravity IDE" / NAME
        if app.is_file():
            return app.resolve()
    return None


def running() -> bool:
    return any(
        (proc.info["name"] or "").casefold() == NAME.casefold()
        for proc in psutil.process_iter(["name"])
    )


def enabled() -> bool:
    return (paths.data_dir / "manage-antigravity-ide").is_file()


def set_enabled(value: bool) -> None:
    file = paths.data_dir / "manage-antigravity-ide"
    if value:
        atomic_write(file, b"1")
    else:
        file.unlink(missing_ok=True)


def build_guard(target: Path) -> None:
    src = Path(__file__).with_name("ide_guard")
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="json" ContentType="application/json"/>'
            '<Default Extension="js" ContentType="application/javascript"/>'
            '<Default Extension="vsixmanifest" ContentType="text/xml"/></Types>',
        )
        bundle.write(src / "extension.vsixmanifest", "extension.vsixmanifest")
        for name in ("extension.js", "package.json"):
            bundle.write(src / name, "extension/" + name)


def install_guard(app: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        vsix = Path(tmp) / "quotacrew.ide-guard.vsix"
        build_guard(vsix)
        try:
            subprocess.run(
                [
                    str(app),
                    str(app.parent / "resources/app/out/cli.js"),
                    "--install-extension",
                    str(vsix),
                ],
                env={**os.environ, "VSCODE_DEV": "", "ELECTRON_RUN_AS_NODE": "1"},
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=60,
                check=True,
            )
        except (OSError, subprocess.SubprocessError):
            raise AccountManagerError("Could not install QuotaCrew IDE Guard.") from None


def guard_dir() -> Path:
    return Path.home() / "AppData/Roaming/Antigravity IDE/User/globalStorage" / GUARD


def hub_surface(process: psutil.Process, app: Path) -> str | None:
    try:
        args = process.cmdline()
        if "--hub" in args and any(Path(p.exe()) == app for p in process.parents()):
            for surface in ("antigravity", "antigravity-ide"):
                if f"--app_data_dir={surface}" in args:
                    return surface
    except (psutil.Error, OSError):
        pass
    return None


@dataclass(frozen=True)
class Window:
    app: Path
    pid: int
    created: float
    handle: int
    folder: Path
    surface: str
    hub: int


def _window(app: Path) -> tuple[int, float, int]:
    import pywintypes
    import win32gui
    import win32process

    running = antigravity_app.processes(app)
    windows = []

    def collect(handle, _):
        if (
            win32gui.IsWindowVisible(handle)
            and win32gui.GetClassName(handle) == "Chrome_WidgetWin_1"
        ):
            pid = win32process.GetWindowThreadProcessId(handle)[1]
            if pid in running:
                windows.append((pid, running[pid], handle))

    try:
        win32gui.EnumWindows(collect, None)
    except pywintypes.error:
        raise AccountManagerError(NOT_READY) from None
    if len(windows) != 1 or not win32gui.IsWindowEnabled(windows[0][2]):
        raise AccountManagerError(NOT_READY)
    return windows[0]


async def inspect_window(app: Path) -> Window:
    pid, created, handle = _window(app)
    request = guard_dir() / ("check-" + uuid4().hex)
    response = request.with_suffix(".json")
    try:
        request.touch(exist_ok=False)
        for _ in range(30):
            await asyncio.sleep(0.05)
            if response.is_file():
                break
        if response.stat().st_size > 65536:
            raise AccountManagerError(NOT_READY)
        data = json.loads(response.read_bytes())
        host = psutil.Process(data["pid"])
        if Path(host.exe()) != app or not any(
            p.pid == pid and p.create_time() == created for p in host.parents()
        ):
            raise AccountManagerError(NOT_READY)
        if data.get("blocked") in ("dirty", "tasks"):
            raise AccountManagerError(BUSY)
        folder = Path(data["folder"])
        if not folder.is_absolute() or folder.drive.startswith("\\") or not folder.is_dir():
            raise AccountManagerError(NOT_READY)
        hubs = [
            (child.pid, surface)
            for child in psutil.Process(pid).children(recursive=True)
            if child.name().lower() == "agy.exe" and (surface := hub_surface(child, app))
        ]
        if len(hubs) != 1:
            raise AccountManagerError(NOT_READY)
        hub, surface = hubs[0]
        return Window(app, pid, created, handle, folder, surface, hub)
    except (ValueError, OSError, KeyError, TypeError, psutil.Error):
        raise AccountManagerError(NOT_READY) from None
    finally:
        request.unlink(missing_ok=True)
        response.unlink(missing_ok=True)


async def close(window: Window) -> None:
    import win32con
    import win32gui

    if await inspect_window(window.app) != window:
        raise AccountManagerError(UNSAFE)
    if _window(window.app) != (window.pid, window.created, window.handle):
        raise AccountManagerError(UNSAFE)
    win32gui.PostMessage(window.handle, win32con.WM_CLOSE, 0, 0)
    for _ in range(60):
        await asyncio.sleep(0.25)
        if not antigravity_app.processes(window.app) and not psutil.pid_exists(window.hub):
            return
    raise AccountManagerError("The IDE stayed open. Resolve any open dialogs and retry.")


def reopen(window: Window) -> None:
    try:
        launch_from_explorer(window.app, ["--new-window", str(window.folder)])
    except Exception:
        raise AccountManagerError(
            "Could not reopen Antigravity IDE. Open the project manually."
        ) from None


def authenticated(window: Window) -> bool:
    """Only use a positive auth report from the current IDE hub, never an older run."""
    try:
        with (Path.home() / ".gemini" / window.surface / "cli.log").open("rb") as stream:
            lines = stream.read(512 * 1024).splitlines()
        started = f"Starting language server process with pid {window.hub}".encode()
        return bool(
            lines
            and lines[0].endswith(started)
            and any(b"[auth-status] rpc=get_auth_status valid=true" in line for line in lines)
        )
    except OSError:
        return False


async def verify_reopened(previous: Window) -> None:
    deadline = asyncio.get_running_loop().time() + 35
    while asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.5)
        try:
            active = await inspect_window(previous.app)
        except AccountManagerError:
            continue
        if (
            active.folder == previous.folder
            and active.created != previous.created
            and authenticated(active)
        ):
            return
    raise AccountManagerError(
        "Check the account and workspace in the reopened IDE before continuing."
    )
