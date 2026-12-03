"""Graceful Windows Antigravity App restart around a sign-in change."""

from __future__ import annotations

import asyncio
from pathlib import Path

import psutil

from codex_account_manager.core.errors import AccountManagerError
from codex_account_manager.core.logging import get_logger
from codex_account_manager.core.windows_shell import launch_from_explorer

log = get_logger(__name__)


def processes(executable: Path) -> dict[int, float]:
    owner = psutil.Process().username().casefold()
    client_paths = {executable, executable.parent / "resources/bin/language_server.exe"}
    return {
        process.pid: process.info["create_time"]
        for process in psutil.process_iter(["exe", "username", "create_time"])
        if process.info["exe"]
        and Path(process.info["exe"]) in client_paths
        and (process.info["username"] or "").casefold() == owner
        and process.info["create_time"] is not None
    }


def request_close(executable: Path, running: dict[int, float]) -> None:
    import win32con
    import win32gui
    import win32process

    handles: list[tuple[int, int]] = []

    def collect(hwnd, _):
        if win32gui.IsWindowVisible(hwnd) and win32gui.GetClassName(hwnd) == "Chrome_WidgetWin_1":
            pid = win32process.GetWindowThreadProcessId(hwnd)[1]
            if pid in running:
                handles.append((hwnd, pid))

    win32gui.EnumWindows(collect, None)
    current = processes(executable)
    if not handles or any(
        current.get(pid) != running[pid]
        or not win32gui.IsWindow(hwnd)
        or win32process.GetWindowThreadProcessId(hwnd)[1] != pid
        for hwnd, pid in handles
    ):
        log.info("Antigravity app shutdown blocked: no usable window")
        raise AccountManagerError("Open the Antigravity App window before trying to switch.")
    for hwnd, _ in handles:
        win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)


async def close_for_switch(executable: Path) -> bool:
    running = processes(executable)
    if not running:
        return False
    request_close(executable, running)
    try:
        async with asyncio.timeout(15):
            while processes(executable):
                await asyncio.sleep(0.25)
    except TimeoutError:
        log.warning("Antigravity app shutdown timed out")
        raise AccountManagerError(
            "Antigravity stayed open. Finish or close its open work and try the switch again."
        ) from None
    return True


def reopen(executable: Path) -> None:
    try:
        launch_from_explorer(executable, [])
    except Exception:
        raise AccountManagerError(
            "Antigravity could not reopen. Open it from Windows to load the current sign-in."
        ) from None
