"""Exact-session access through the Antigravity CLI's Agent Client Protocol."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from codex_account_manager.core.errors import AccountManagerError

_SESSION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_MAX_FRAME = 1024 * 1024
_CONTINUATION_IDLE_SECONDS = 600
CONTINUE_PROMPT = (
    "Continue the unfinished work from the interrupted turn in this conversation. "
    "Check existing results before repeating any action. Use the previous request and constraints."
)


class AntigravityACPError(AccountManagerError):
    """ACP could not establish or complete the requested operation."""


def valid_session_id(value: object) -> bool:
    return isinstance(value, str) and _SESSION_ID.fullmatch(value) is not None


class AntigravityACP:
    def __init__(self, process: asyncio.subprocess.Process):
        self._process = process
        self._request_id = 0

    async def request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float = 25,
        idle_timeout: bool = False,
        on_update: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        writer, reader = self._process.stdin, self._process.stdout
        if writer is None or reader is None:
            raise AntigravityACPError("Antigravity ACP could not open its input and output.")
        self._request_id += 1
        request_id = self._request_id
        try:
            async with asyncio.timeout(timeout) as deadline:
                writer.write(
                    json.dumps(
                        {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
                    ).encode()
                    + b"\n"
                )
                await writer.drain()
                while raw := await reader.readline():
                    if idle_timeout:
                        deadline.reschedule(asyncio.get_running_loop().time() + timeout)
                    frame = json.loads(raw)
                    if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
                        raise ValueError("Invalid ACP frame")
                    if "method" in frame:
                        if "id" in frame:
                            # This client has no user present to authorize an ACP request.
                            response: dict[str, Any]
                            if frame["method"] == "session/request_permission":
                                response = {"result": {"outcome": {"outcome": "cancelled"}}}
                            else:
                                response = {
                                    "error": {"code": -32601, "message": "Method unavailable"}
                                }
                            writer.write(
                                json.dumps(
                                    {"jsonrpc": "2.0", "id": frame["id"], **response}
                                ).encode()
                                + b"\n"
                            )
                            await writer.drain()
                        elif frame["method"] == "session/update" and on_update is not None:
                            update = frame.get("params")
                            if isinstance(update, dict):
                                on_update(update)
                        continue
                    if frame.get("id") == request_id:
                        return frame
        except (OSError, ValueError, RecursionError, TimeoutError):
            raise AntigravityACPError(
                "Antigravity ACP did not confirm the operation. Check the conversation before retrying."
            ) from None
        raise AntigravityACPError(
            "Antigravity ACP closed before confirming the operation. Check the conversation before retrying."
        )

    async def resume(self, session_id: str, workspace: Path) -> dict[str, Any]:
        if not valid_session_id(session_id):
            raise AntigravityACPError("Antigravity requires a full conversation ID to continue.")
        reply = await self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "quotacrew", "version": "1"},
            },
        )
        result = reply.get("result")
        agent = result.get("agentCapabilities") if isinstance(result, dict) else None
        capabilities = agent.get("sessionCapabilities") if isinstance(agent, dict) else None
        if (
            not isinstance(result, dict)
            or result.get("protocolVersion") != 1
            or not isinstance(capabilities, dict)
            or "resume" not in capabilities
        ):
            raise AntigravityACPError("This Antigravity CLI does not support exact-session resume.")
        reply = await self.request(
            "session/resume", {"sessionId": session_id, "cwd": str(workspace), "mcpServers": []}
        )
        resumed = reply.get("result")
        if (
            "error" in reply
            or not isinstance(resumed, dict)
            or resumed.get("sessionId") != session_id
        ):
            raise AntigravityACPError(
                "The active Antigravity account could not reopen the original conversation."
            )
        return resumed

    async def select_model(self, session_id: str, session: dict[str, Any], model_id: str) -> None:
        models = session.get("models")
        if isinstance(models, dict) and models.get("currentModelId") == model_id:
            return
        for config_id, value in _model_options(session, model_id).items():
            reply = await self.request(
                "session/set_config_option",
                {"sessionId": session_id, "configId": config_id, "value": value},
            )
            result = reply.get("result")
            if "error" in reply or not isinstance(result, dict):
                raise AntigravityACPError(
                    "Antigravity could not keep the original model for continuation."
                )
            options = result.get("configOptions")
            if not isinstance(options, list) or not any(
                isinstance(option, dict)
                and option.get("id") == config_id
                and option.get("currentValue") == value
                for option in options
            ):
                raise AntigravityACPError("Antigravity did not confirm the continuation model.")

    async def continue_turn(self, session_id: str, *, show_output: bool = False) -> bool:
        def show_text(frame: dict[str, Any]) -> None:
            if frame.get("sessionId") != session_id:
                return
            update = frame.get("update")
            if isinstance(update, dict) and update.get("sessionUpdate") == "agent_message_chunk":
                content = update.get("content")
                if isinstance(content, dict) and content.get("type") == "text":
                    value = content.get("text")
                    if isinstance(value, str):
                        print(value, end="", flush=True)

        result = await self.request(
            "session/prompt",
            {"sessionId": session_id, "prompt": [{"type": "text", "text": CONTINUE_PROMPT}]},
            timeout=_CONTINUATION_IDLE_SECONDS,
            idle_timeout=True,
            on_update=show_text if show_output else None,
        )
        value = result.get("result")
        return (
            "error" not in result
            and isinstance(value, dict)
            and value.get("stopReason") == "end_turn"
        )


def _model_options(session: dict[str, Any], model_id: str) -> dict[str, str]:
    models = session.get("models")
    choices = models.get("availableModels") if isinstance(models, dict) else None
    if not isinstance(choices, list) or not any(
        isinstance(choice, dict) and choice.get("modelId") == model_id for choice in choices
    ):
        raise AntigravityACPError(
            "The active Antigravity account does not offer the original model."
        )
    configs = session.get("configOptions")
    model_values: set[str] = set()
    if isinstance(configs, list):
        for config in configs:
            if not isinstance(config, dict) or config.get("id") != "model":
                continue
            options = config.get("options")
            if isinstance(options, list):
                model_values = {
                    option["value"]
                    for option in options
                    if isinstance(option, dict) and isinstance(option.get("value"), str)
                }
            break
    if model_id in model_values:
        return {"model": model_id}
    family, _, effort = model_id.rpartition("-")
    if family in model_values and effort in {"low", "medium", "high", "xhigh", "max"}:
        return {"model": family, "thought_level": effort}
    raise AntigravityACPError(
        "Antigravity could not map the original model to its session settings."
    )


@asynccontextmanager
async def connect_acp(
    executable: Path, workspace: Path, env: dict[str, str], *, app_data_dir: str | None = None
) -> AsyncIterator[AntigravityACP]:
    args = [str(executable), "acp", "--stdio"]
    if app_data_dir is not None:
        args.extend(["--app-data-dir", app_data_dir])
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            cwd=workspace,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=_MAX_FRAME,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        raise AntigravityACPError("Antigravity ACP could not be started.") from None
    try:
        yield AntigravityACP(process)
    finally:
        if process.stdin is not None:
            process.stdin.close()
        try:
            await asyncio.wait_for(process.communicate(), timeout=5)
        except TimeoutError:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.communicate()
