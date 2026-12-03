"""Local Antigravity profiles and the official CLI status-line input."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import BinaryIO, TextIO

from codex_account_manager.core.paths import paths

STATUS_COMMAND = "antigravity-status"
MAX_STATUS_BYTES = 256 * 1024
_EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
_BUCKET = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,95}")


def normalize_email(value: object) -> str | None:
    if isinstance(value, str):
        email = value.strip().lower()
        if len(email) <= 254 and email.isprintable() and _EMAIL.fullmatch(email):
            return email
    return None


@dataclass(frozen=True)
class QuotaBucket:
    name: str
    fraction: float | None
    amount: int | float | None
    reset: datetime | None
    disabled: bool


def parse_buckets(value: object) -> tuple[QuotaBucket, ...]:
    if not isinstance(value, dict):
        return ()
    buckets = []
    for name, item in list(value.items())[:100]:
        if not isinstance(name, str) or not _BUCKET.fullmatch(name) or not isinstance(item, dict):
            continue
        fraction = item.get("remaining_fraction")
        amount = item.get("remaining_amount")
        if (
            not isinstance(fraction, (int, float))
            or isinstance(fraction, bool)
            or not 0 <= fraction <= 1
        ):
            fraction = None
        if (
            not isinstance(amount, (int, float))
            or isinstance(amount, bool)
            or not 0 <= amount <= 1e15
        ):
            amount = None
        reset = None
        stamp = item.get("reset_time")
        if isinstance(stamp, str) and len(stamp) <= 48:
            try:
                parsed = datetime.fromisoformat(stamp)
                if parsed.tzinfo is not None:
                    reset = parsed.astimezone(UTC)
            except (ValueError, OverflowError):
                pass
        disabled = item.get("disabled") is True
        if fraction is not None or amount is not None or reset is not None or disabled:
            buckets.append(QuotaBucket(name, fraction, amount, reset, disabled))
    return tuple(sorted(buckets, key=lambda bucket: bucket.name))


ANTIGRAVITY_PLANS = {
    "free": "Free",
    "plus": "Google AI Plus",
    "pro_trial": "Google AI Pro (trial)",
    "pro": "Google AI Pro",
    "ultra": "Google AI Ultra",
    "ultra_5x": "Google AI Ultra 5×",
    "ultra_20x": "Google AI Ultra 20×",
    "enterprise": "Gemini Enterprise",
}

_REPORTED_PLANS = {
    "free": "free",
    "plus": "plus",
    "pro": "pro",
    "pro (paid)": "pro",
    "pro trial": "pro_trial",
    "pro (trial)": "pro_trial",
    "ultra": "ultra",
    "ultra 5x": "ultra_5x",
    "ultra 20x": "ultra_20x",
    "enterprise": "enterprise",
    "gemini enterprise": "enterprise",
}


def _reported_plan(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 80:
        return None
    name = value.strip().casefold().replace("×", "x").replace("_", " ").replace("-", " ")
    return _REPORTED_PLANS.get(" ".join(name.split()).removeprefix("google ai "))


@dataclass(frozen=True)
class AntigravityProfile:
    email: str
    alias: str
    preferred: bool
    observed_at: int | None
    quota: tuple[QuotaBucket, ...]
    has_signin: bool = False
    plan: str | None = None
    detected_plan: str | None = None

    @property
    def display_plan(self) -> str | None:
        return self.plan or self.detected_plan


class AntigravityProfiles:
    async def list(self) -> list[AntigravityProfile]:
        from codex_account_manager.storage.database import connect

        async with connect() as db:
            rows = await (
                await db.execute(
                    "SELECT email, alias, preferred, observed_at, quota, "
                    "saved_signin IS NOT NULL, plan, detected_plan "
                    "FROM antigravity_profiles ORDER BY preferred DESC, alias COLLATE NOCASE, email"
                )
            ).fetchall()
        return [
            AntigravityProfile(
                email,
                alias,
                bool(preferred),
                observed,
                parse_buckets(json.loads(quota or "{}")),
                bool(has_signin),
                plan if plan in ANTIGRAVITY_PLANS else None,
                detected if detected in ANTIGRAVITY_PLANS else None,
            )
            for email, alias, preferred, observed, quota, has_signin, plan, detected in rows
        ]

    async def save(
        self, email: str, alias: str, *, existing: bool = False, plan: str | None = None
    ) -> None:
        from codex_account_manager.storage.database import connect

        identity = normalize_email(email)
        if identity is None:
            raise ValueError("Enter the email used to sign in to Antigravity.")
        alias = alias.strip() or identity
        if len(alias) > 254 or not alias.isprintable():
            raise ValueError("Enter a valid account label.")
        if plan and plan not in ANTIGRAVITY_PLANS:
            raise ValueError("Unknown plan")
        async with connect() as db:
            if existing:
                await db.execute(
                    "UPDATE antigravity_profiles "
                    "SET alias = ?, plan = NULLIF(COALESCE(?, plan), '') WHERE email = ?",
                    (alias, plan, identity),
                )
            else:
                try:
                    await db.execute(
                        "INSERT INTO antigravity_profiles (email, alias, plan) VALUES (?, ?, ?)",
                        (identity, alias, plan or None),
                    )
                except sqlite3.IntegrityError:
                    raise ValueError("This Antigravity account is already saved.") from None
            await db.commit()

    async def remove(self, email: str) -> None:
        from codex_account_manager.storage.database import connect

        async with connect() as db:
            await db.execute("DELETE FROM antigravity_profiles WHERE email = ?", (email,))
            await db.commit()

    async def toggle_preferred(self, email: str) -> None:
        from codex_account_manager.storage.database import connect

        async with connect() as db:
            await db.execute("BEGIN IMMEDIATE")
            row = await (
                await db.execute(
                    "SELECT preferred FROM antigravity_profiles WHERE email = ?", (email,)
                )
            ).fetchone()
            if row is None:
                return
            await db.execute("UPDATE antigravity_profiles SET preferred = 0 WHERE preferred = 1")
            if not row[0]:
                await db.execute(
                    "UPDATE antigravity_profiles SET preferred = 1 WHERE email = ?", (email,)
                )
            await db.commit()


def record_statusline(
    payload: object, *, expected_signin: bytes | None = None, refreshed_signin: bytes | None = None
) -> bool:
    """Accept quota and a known plan label from a saved email."""
    if not isinstance(payload, dict) or payload.get("product") != "antigravity":
        return False
    email = normalize_email(payload.get("email"))
    quota = parse_buckets(payload.get("quota"))
    plan = _reported_plan(payload.get("plan_tier"))
    if email is None or (not quota and not plan) or not paths.db_path.is_file():
        return False
    observed = int(time.time())
    data = json.dumps(
        {
            bucket.name: {
                "remaining_fraction": bucket.fraction,
                "remaining_amount": bucket.amount,
                "reset_time": bucket.reset.isoformat() if bucket.reset else None,
                "disabled": bucket.disabled,
            }
            for bucket in quota
        },
        separators=(",", ":"),
    )
    with closing(sqlite3.connect(paths.db_path.as_uri() + "?mode=rw", uri=True, timeout=0.5)) as db:
        row = db.execute(
            "SELECT observed_at, quota, saved_signin, detected_plan "
            "FROM antigravity_profiles WHERE email = ?",
            (email,),
        ).fetchone()
        if row is None or (expected_signin is not None and row[2] != expected_signin):
            return False
        # Status-line events can arrive many times per second. Keep a short heartbeat.
        recent_duplicate = (
            expected_signin is None
            and row[1] == data
            and row[0] is not None
            and row[0] > observed - 15
        )
        if quota and not recent_duplicate:
            updated = db.execute(
                "UPDATE antigravity_profiles SET observed_at = ?, quota = ?, "
                "saved_signin = COALESCE(?, saved_signin), "
                "detected_plan = COALESCE(?, detected_plan) WHERE email = ? "
                "AND (observed_at IS NULL OR observed_at <= ?) AND (? IS NULL OR saved_signin = ?)",
                (
                    observed,
                    data,
                    refreshed_signin,
                    plan,
                    email,
                    observed,
                    expected_signin,
                    expected_signin,
                ),
            )
        elif plan is not None and plan != row[3]:
            updated = db.execute(
                "UPDATE antigravity_profiles SET detected_plan = ? WHERE email = ?",
                (plan, email),
            )
        else:
            return True
        db.commit()
    return updated.rowcount == 1


def statusline_command(stdin: BinaryIO, stdout: TextIO) -> None:
    message = "QuotaCrew: waiting for a saved account and quota"
    try:
        raw = stdin.read(MAX_STATUS_BYTES + 1)
        if len(raw) <= MAX_STATUS_BYTES:
            payload = json.loads(raw)
            if isinstance(payload, dict) and record_statusline(payload):
                message = (
                    "QuotaCrew: quota synced"
                    if parse_buckets(payload.get("quota"))
                    else "QuotaCrew: plan synced"
                )
    except (ValueError, RecursionError, OSError, sqlite3.Error):
        pass
    stdout.write(message + "\n")
