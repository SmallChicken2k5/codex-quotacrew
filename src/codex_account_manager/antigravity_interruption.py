"""Capture the official Antigravity Stop event and identify an interrupted turn."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from time import time
from typing import BinaryIO, TextIO

from codex_account_manager.antigravity_acp import CONTINUE_PROMPT, valid_session_id
from codex_account_manager.core.errors import AccountManagerError
from codex_account_manager.core.files import atomic_write
from codex_account_manager.core.paths import paths
from codex_account_manager.storage.database import connect

SHARED_IDE = "antigravity-shared-ide"
HOOK_NAME = "quotacrew-quota-continuation"
HOOK_COMMAND = "antigravity-stop"
EVENT_MAX_AGE = 180
_MAX_EVENT_SIZE = 1024 * 1024
_MODEL = re.compile(r"(?:gemini|claude|gpt)-[a-z0-9][a-z0-9.-]{0,79}")
_QUOTA = re.compile(
    r"\b(?:model quota (?:exceeded|exhausted)|(?:out of|exhausted your) quota|"
    r"quota (?:has been )?(?:exceeded|exhausted)|quota (?:will reset|resets)|reached (?:your|the) quota limit|"
    r"quota_(?:exhausted|exceeded)|exhausted your capacity on this model)\b",
    re.IGNORECASE,
)
_OTHER_LIMIT = re.compile(
    r"\b(?:image generation|tool quota|context window|context length)\b", re.I
)


class InterruptionError(AccountManagerError):
    pass


@dataclass(frozen=True)
class InterruptedTurn:
    surface: str
    session_id: str
    step_index: int
    email: str
    model: str
    workspace: Path

    @property
    def data_dir(self) -> str:
        return "antigravity" if self.surface == SHARED_IDE else self.surface

    @property
    def group(self) -> str:
        return "gemini" if self.model.startswith("gemini-") else "3p"

    @property
    def key(self) -> tuple[str, str, int]:
        return self.surface, self.session_id, self.step_index


def quota_failure(error: object) -> bool:
    return (
        isinstance(error, str)
        and _QUOTA.search(error) is not None
        and _OTHER_LIMIT.search(error) is None
    )


def model_group(model: str) -> str | None:
    if _MODEL.fullmatch(model) is None:
        return None
    return "gemini" if model.startswith("gemini-") else "3p"


def transcript(root: Path, session_id: str) -> Path:
    return root / "brain" / session_id / ".system_generated/logs/transcript.jsonl"


def _user_request(content: str) -> str:
    opening = "<USER_REQUEST>\n"
    if content.startswith(opening):
        value, closing_tag, _ = content.removeprefix(opening).rpartition("\n</USER_REQUEST>")
        if closing_tag:
            return value
    return content


def latest_input(path: Path) -> tuple[int, str] | None:
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, 2)
            stream.seek(max(0, size - _MAX_EVENT_SIZE))
            if size > _MAX_EVENT_SIZE:
                stream.readline()
            lines = stream.read(_MAX_EVENT_SIZE).splitlines()
        for raw in reversed(lines):
            step = json.loads(raw)
            if isinstance(step, dict) and step.get("type") == "USER_INPUT":
                index, content = step.get("step_index"), step.get("content")
                if type(index) is int and 0 <= index < 2**31 and isinstance(content, str):
                    return index, _user_request(content)
                break
    except (OSError, ValueError, RecursionError):
        pass
    return None


def latest_turn_input(root: Path, session_id: str) -> tuple[int, str] | None:
    compact = transcript(root, session_id)
    full = compact.with_name("transcript_full.jsonl")
    if full.exists():
        # The full log is supplied by the current Stop hook. A newer compact log
        # can still establish that another input arrived after the interruption.
        newest = latest_input(full)
        if newest is None:
            return None
        observed = latest_input(compact)
        if observed is not None and observed[0] > newest[0]:
            return observed
        return newest
    return latest_input(compact)


def parse_stop(data: object, email: str, gemini: Path) -> InterruptedTurn | None:
    if (
        not isinstance(data, dict)
        or data.get("hookEventName") != "Stop"
        or data.get("terminationReason") != "ERROR"
        or data.get("fullyIdle") is not True
        or data.get("continuationActive") is not False
        or not quota_failure(data.get("error"))
    ):
        return None
    session_id, model = data.get("conversationId"), data.get("modelName")
    if not isinstance(session_id, str) or not valid_session_id(session_id):
        return None
    if not isinstance(model, str) or model_group(model) is None:
        return None
    path = data.get("transcriptPath")
    last_input = data.get("lastUserInput")
    if (
        not isinstance(path, str)
        or not isinstance(last_input, str)
        or last_input == CONTINUE_PROMPT
    ):
        return None
    for surface in ("antigravity", "antigravity-ide", "antigravity-cli"):
        expected = transcript(gemini / surface, session_id)
        full = expected.with_name("transcript_full.jsonl")
        actual = Path(path).expanduser().resolve()
        if actual not in (expected.resolve(), full.resolve()):
            continue
        latest = latest_input(actual)
        if latest is None or latest[1].strip() != last_input.strip():
            return None
        cwd = data.get("cwd")
        workspace = Path(cwd) if isinstance(cwd, str) and cwd else gemini.parent
        if not workspace.is_absolute() or not workspace.is_dir():
            return None
        return InterruptedTurn(surface, session_id, latest[0], email, model, workspace)
    return None


def stop_hook(stdin: BinaryIO, stdout: TextIO) -> None:
    """The hook only stores metadata. QuotaCrew handles the switch after Antigravity stops."""
    from codex_account_manager.antigravity_rotation import _current

    try:
        raw = stdin.read(_MAX_EVENT_SIZE + 1)
        if len(raw) > _MAX_EVENT_SIZE or not paths.db_path.is_file():
            return
        data = json.loads(raw)
        if not isinstance(data, dict) or not quota_failure(data.get("error")):
            return
        turn = parse_stop(data, _current().email, Path.home() / ".gemini")
        if turn is None:
            return
        # Some IDE versions share the App log. Remember that ambiguity even
        # when the editor exits between the hook and the next GUI poll.
        if turn.surface == "antigravity":
            from codex_account_manager.platform import antigravity_ide

            if antigravity_ide.running():
                turn = replace(turn, surface=SHARED_IDE)
        with closing(sqlite3.connect(paths.db_path, timeout=2)) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO antigravity_continuations VALUES (?, ?, ?, 'pending', ?, ?, ?, ?)",
                (*turn.key, int(time()), turn.email, turn.model, str(turn.workspace)),
            )
    except (OSError, ValueError, RecursionError, sqlite3.Error, AccountManagerError):
        # A hook must never prevent Antigravity from stopping its own turn.
        pass
    finally:
        stdout.write('{"decision":"stop"}\n')


async def pending_turn(
    surface: str, email: str, *, session_id: str | None = None, include_ide: bool = False
) -> InterruptedTurn | None:
    async with connect() as db:
        rows = list(
            await (
                await db.execute(
                    "SELECT surface, session_id, step_index, model, workspace FROM antigravity_continuations "
                    "WHERE surface IN (?, ?, ?) AND email = ? AND state = 'pending' AND updated_at >= ? "
                    "AND (? IS NULL OR session_id = ?) ORDER BY updated_at DESC LIMIT 2",
                    (
                        surface,
                        "antigravity-ide" if include_ide else surface,
                        SHARED_IDE if include_ide else surface,
                        email,
                        int(time()) - EVENT_MAX_AGE,
                        session_id,
                        session_id,
                    ),
                )
            ).fetchall()
        )
    if len(rows) != 1:
        return None
    surface, ident, index, model, workspace = rows[0]
    return InterruptedTurn(surface, ident, index, email, model, Path(workspace))


async def set_state(turn: InterruptedTurn, expected: str, state: str) -> bool:
    async with connect() as db:
        cursor = await db.execute(
            "UPDATE antigravity_continuations SET state = ?, updated_at = ? "
            "WHERE surface = ? AND session_id = ? AND step_index = ? AND state = ?",
            (state, int(time()), *turn.key, expected),
        )
        await db.commit()
        return cursor.rowcount == 1


async def remember_turn(turn: InterruptedTurn) -> None:
    async with connect() as db:
        await db.execute(
            "INSERT OR IGNORE INTO antigravity_continuations VALUES (?, ?, ?, 'pending', ?, ?, ?, ?)",
            (*turn.key, int(time()), turn.email, turn.model, str(turn.workspace)),
        )
        await db.commit()


def desktop_is_idle(turn: InterruptedTurn, gemini: Path) -> bool:
    return conversations_idle(gemini / turn.data_dir, turn)


def conversations_idle(root: Path, turn: InterruptedTurn | None = None) -> bool:
    """Refuse to close Desktop while any conversation or a newer user turn is active."""
    path = root / "conversation_summaries.db"
    try:
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        ) as db:
            busy = db.execute(
                "SELECT 1 FROM conversation_summaries WHERE status IS NULL "
                "OR status != 'CASCADE_RUN_STATUS_IDLE' OR not_fully_idle = 1 LIMIT 1"
            ).fetchone()
            if turn is None:
                return busy is None
            own = db.execute(
                "SELECT last_user_input_step_index FROM conversation_summaries WHERE conversation_id = ?",
                (turn.session_id,),
            ).fetchone()
        if busy is not None or own is None or own[0] not in (None, turn.step_index):
            return False
        current = latest_turn_input(root, turn.session_id)
        return current is not None and current[0] == turn.step_index
    except (OSError, sqlite3.Error, ValueError):
        return False


def _hook_definition(executable: Path) -> dict:
    if any(char in str(executable) for char in '"%&|<>^!\r\n'):
        raise InterruptionError("QuotaCrew could not configure the Antigravity Stop hook.")
    return {
        "Stop": [{"type": "command", "command": f'"{executable}" {HOOK_COMMAND}', "timeout": 10}]
    }


def hook_enabled(executable: Path) -> bool:
    path = Path.home() / ".gemini/config/hooks.json"
    try:
        config = json.loads(path.read_text(encoding="utf-8-sig"))
        return isinstance(config, dict) and config.get(HOOK_NAME) == _hook_definition(executable)
    except (OSError, ValueError, RecursionError, InterruptionError):
        return False


def configure_hook(executable: Path, *, enabled: bool, gemini: Path | None = None) -> None:
    path = (gemini or Path.home() / ".gemini") / "config/hooks.json"
    definition = _hook_definition(executable)
    try:
        try:
            config = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            config = {}
        if not isinstance(config, dict) or path.is_symlink():
            raise ValueError("Unsupported hooks file")
        previous = config.get(HOOK_NAME)
        if enabled:
            if previous == definition:
                return
            if previous is not None:
                raise ValueError("Hook name is already in use")
            config[HOOK_NAME] = definition
        elif previous == definition:
            config.pop(HOOK_NAME)
        else:
            return
        atomic_write(path, (json.dumps(config, indent=2, ensure_ascii=False) + "\n").encode())
    except (OSError, ValueError, RecursionError):
        raise InterruptionError(
            "QuotaCrew could not configure the Antigravity Stop hook."
        ) from None
