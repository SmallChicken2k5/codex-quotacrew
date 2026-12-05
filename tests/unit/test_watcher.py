"""Watcher failover behaviour under each switch policy."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from codex_account_manager.continuity.policy import resolve_policy
from codex_account_manager.core.events import bus
from codex_account_manager.domain.models import ProfileHealth
from codex_account_manager.domain.states import HandoffReason, QuotaState, SwitchPolicyKind
from codex_account_manager.monitoring.watcher import Watcher
from tests.fakes import account_identity


def _health(alias, *, active=False, allowed=True, quota=QuotaState.AVAILABLE, secondary=0.0):
    return ProfileHealth(
        alias=alias,
        profile_id=alias,
        identity=account_identity(alias),
        plan_type="plus",
        primary_used_percent=0.0,
        secondary_used_percent=secondary,
        primary_resets_at=None,
        secondary_resets_at=None,
        ordinary_usage_allowed=allowed,
        auth_present=True,
        account_match=True,
        is_active=active,
        quota_state=quota,
        last_checked_at=datetime.now(UTC),
    )


class _FakeContinuity:
    def __init__(self):
        from unittest.mock import AsyncMock

        from codex_account_manager.continuity.automation import ContinuationSupervisor

        self.automation = ContinuationSupervisor()
        self.automation.recover_pending = AsyncMock()
        self._turn_baselines = {}
        self.continued: list[str] = []

    async def observe_work(self):
        return {}

    async def continue_on_limit(self, alias: str):
        self.continued.append(alias)


class _StubAccounts:
    def __init__(self, health):
        self._health = health

    async def all_health(self, *, background=False):
        return self._health


async def test_saved_preferred_account_resumes_priority_at_the_next_limit(migrated_db):
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from codex_account_manager.storage.repositories import PREFERRED_PROFILE_KEY, SettingsRepository

    settings = SettingsRepository()
    await settings.set_many({"switch_policy": "smart_quota", PREFERRED_PROFILE_KEY: "preferred"})
    source = _health("source", active=True, allowed=False, quota=QuotaState.LIMITED_NO_RESET)
    fallback = _health("fallback")
    preferred = _health("preferred", secondary=98)
    health = [source, fallback, preferred]
    fresh_preferred = replace(preferred, quota_state=QuotaState.LIMITED_NO_RESET)

    class Accounts(_StubAccounts):
        async def health(self, alias):
            if alias == "preferred":
                return fresh_preferred
            return next(profile for profile in health if profile.alias == alias)

    continuity = _FakeContinuity()
    continuity.continue_on_limit = AsyncMock()
    watcher = Watcher(accounts=Accounts(health), continuity=continuity)

    await watcher.poll_once()
    assert [call.args for call in continuity.continue_on_limit.await_args_list] == [("fallback",)]

    fresh_preferred = preferred
    health[:] = [replace(source, is_active=False), replace(fallback, is_active=True), preferred]
    await watcher.poll_once()
    assert continuity.continue_on_limit.await_count == 1

    health[1] = replace(health[1], quota_state=QuotaState.LIMITED_NO_RESET)
    await watcher.poll_once()
    assert [call.args for call in continuity.continue_on_limit.await_args_list] == [
        ("fallback",),
        ("preferred",),
    ]
    assert await settings.get(PREFERRED_PROFILE_KEY) == "preferred"


async def test_failed_candidate_recheck_does_not_block_another_available_account():
    from dataclasses import replace

    health = [
        _health("source", active=True, allowed=False, quota=QuotaState.LIMITED_NO_RESET),
        _health("first"),
        _health("second"),
    ]

    class Accounts(_StubAccounts):
        async def health(self, alias):
            candidate = next(item for item in health if item.alias == alias)
            return (
                replace(candidate, stale=True, error="routing unavailable")
                if alias == "first"
                else candidate
            )

    continuity = _FakeContinuity()
    watcher = Watcher(
        accounts=Accounts(health),
        continuity=continuity,
        policy=resolve_policy(SwitchPolicyKind.AVAILABILITY_FAILOVER),
    )
    await watcher.poll_once()
    assert continuity.continued == ["second"]


@pytest.mark.parametrize(
    "kind", [SwitchPolicyKind.AVAILABILITY_FAILOVER, SwitchPolicyKind.SMART_QUOTA]
)
async def test_failover_drops_account_disabled_during_fresh_check(kind):
    from dataclasses import replace
    from unittest.mock import AsyncMock

    initial = [
        _health("source", active=True, allowed=False, quota=QuotaState.LIMITED_NO_RESET),
        _health("first"),
        _health("second", secondary=10),
    ]

    class Accounts(_StubAccounts):
        async def health(self, alias):
            item = next(profile for profile in initial if profile.alias == alias)
            return replace(item, auto_switch_enabled=False) if alias == "first" else item

    continuity = _FakeContinuity()
    continuity.continue_on_limit = AsyncMock()
    watcher = Watcher(
        accounts=Accounts(initial), continuity=continuity, policy=resolve_policy(kind)
    )
    health = await watcher.poll_once()

    assert len(health) == 3
    assert continuity.continue_on_limit.await_args.args == ("second",)


async def test_slow_quota_batch_uses_latest_saved_pool_membership(migrated_db, monkeypatch):
    import asyncio
    from dataclasses import replace

    from codex_account_manager.accounts.service import AccountService

    accounts = AccountService()
    profile = await accounts.create_profile("target")
    reading = asyncio.Event()
    finish = asyncio.Event()

    async def quota_batch(profiles):
        reading.set()
        await finish.wait()
        return [
            replace(
                _health(entry.alias),
                profile_id=entry.id,
                auto_switch_enabled=entry.auto_switch_enabled,
            )
            for entry in profiles
        ]

    monkeypatch.setattr(accounts, "_health_batch", quota_batch)
    refresh = asyncio.create_task(accounts.all_health())
    await reading.wait()
    try:
        await accounts.set_auto_switch_enabled(profile.id, False)
    finally:
        finish.set()
        result = await refresh
    assert len(result) == 1
    assert not result[0].auto_switch_enabled


async def test_health_finishes_before_pending_worker_launches(migrated_db):
    from unittest.mock import AsyncMock

    order = []
    continuity = _FakeContinuity()

    async def recover(_account):
        order.append("recovery")

    class Accounts:
        async def all_health(self):
            order.append("health")
            return [_health("ready", active=True)]

    continuity.automation.recover_pending = AsyncMock(side_effect=recover)
    watcher = Watcher(accounts=Accounts(), continuity=continuity)
    await watcher.poll_once()
    assert order == ["health", "recovery"]


async def test_failover_continues_limited_conversation():
    health = [
        _health("ana", active=True, allowed=False, quota=QuotaState.LIMITED_WITH_RESET),
        _health("hesap2", secondary=5.0),
    ]
    continuity = _FakeContinuity()
    watcher = Watcher(
        accounts=_StubAccounts(health),
        continuity=continuity,
        policy=resolve_policy(SwitchPolicyKind.AVAILABILITY_FAILOVER),
    )
    await watcher.poll_once()
    assert continuity.continued == ["hesap2"]


async def test_failover_rechecks_target_before_switching():
    initial = [
        _health("ana", active=True, allowed=False, quota=QuotaState.LIMITED_WITH_RESET),
        _health("hesap2", secondary=5.0),
    ]

    class Accounts(_StubAccounts):
        async def health(self, alias):
            assert alias == "hesap2"
            return _health("hesap2", allowed=False, quota=QuotaState.LIMITED_WITH_RESET)

    continuity = _FakeContinuity()
    watcher = Watcher(
        accounts=Accounts(initial),
        continuity=continuity,
        policy=resolve_policy(SwitchPolicyKind.AVAILABILITY_FAILOVER),
    )

    await watcher.poll_once()

    assert continuity.continued == []


async def test_account_change_skips_failover_for_that_poll():
    health = [
        _health("ana", active=True, allowed=False, quota=QuotaState.LIMITED_WITH_RESET),
        _health("hesap2", secondary=5.0),
    ]

    class Continuity(_FakeContinuity):
        def __init__(self):
            super().__init__()
            self._account_ids = iter(
                (account_identity("ana").fingerprint, account_identity("other").fingerprint)
            )

        async def observe_work(self):
            return next(self._account_ids)

    continuity = Continuity()
    watcher = Watcher(
        accounts=_StubAccounts(health),
        continuity=continuity,
        policy=resolve_policy(SwitchPolicyKind.AVAILABILITY_FAILOVER),
    )

    await watcher.poll_once()
    await watcher.poll_once()

    assert continuity.continued == ["hesap2"]


async def test_failover_records_authentication_recovery():
    from dataclasses import replace

    from codex_account_manager.domain.states import HandoffReason

    health = [
        replace(_health("ana", active=True), reauth_required=True),
        _health("hesap2", secondary=5.0),
    ]

    class Continuity(_FakeContinuity):
        async def observe_work(self):
            return account_identity("ana").fingerprint

        async def continue_on_limit(self, alias: str, **kwargs):
            self.continued.append((alias, kwargs["reason"]))

    continuity = Continuity()
    watcher = Watcher(
        accounts=_StubAccounts(health),
        continuity=continuity,
        policy=resolve_policy(SwitchPolicyKind.AVAILABILITY_FAILOVER),
    )

    await watcher.poll_once()

    assert continuity.continued == [("hesap2", HandoffReason.AUTH_EXPIRED)]


async def test_free_zero_usage_never_triggers_a_failover_or_fallback():
    from dataclasses import replace

    health = [
        _health("limited", active=True, allowed=False, quota=QuotaState.LIMITED_WITH_RESET),
        replace(_health("free-zero"), plan_type="free"),
        _health("paid", secondary=65),
    ]
    continuity = _FakeContinuity()
    watcher = Watcher(
        accounts=_StubAccounts(health),
        continuity=continuity,
        policy=resolve_policy(SwitchPolicyKind.AVAILABILITY_FAILOVER),
    )
    await watcher.poll_once()
    assert continuity.continued == ["paid"]
    health.pop()
    continuity.continued.clear()
    await watcher.poll_once()
    assert not continuity.continued


async def test_recovery_error_does_not_suppress_independent_failover():
    from unittest.mock import AsyncMock

    continuity = _FakeContinuity()
    continuity.automation.recover_pending = AsyncMock(side_effect=OSError("unreadable record"))
    watcher = Watcher(
        accounts=_StubAccounts(
            [
                _health("ana", active=True, allowed=False, quota=QuotaState.LIMITED_WITH_RESET),
                _health("hesap2"),
            ]
        ),
        continuity=continuity,
        policy=resolve_policy(SwitchPolicyKind.AVAILABILITY_FAILOVER),
    )
    await watcher.poll_once()
    assert continuity.continued == ["hesap2"]


async def test_confirm_policy_only_suggests():
    health = [
        _health("ana", active=True, allowed=False, quota=QuotaState.LIMITED_WITH_RESET),
        _health("hesap2", secondary=5.0),
    ]
    continuity = _FakeContinuity()
    suggestions: list[str] = []
    unsubscribe = bus.subscribe(
        "switch.suggested", lambda e: suggestions.append(e.payload["target"])
    )
    try:
        watcher = Watcher(
            accounts=_StubAccounts(health),
            continuity=continuity,
            policy=resolve_policy(SwitchPolicyKind.CONFIRM),
        )
        await watcher.poll_once()
    finally:
        unsubscribe()
    assert continuity.continued == []  # never switches automatically
    assert suggestions == ["hesap2"]


async def test_manual_policy_does_nothing():
    health = [
        _health("ana", active=True, allowed=False, quota=QuotaState.LIMITED_WITH_RESET),
        _health("hesap2", secondary=5.0),
    ]
    continuity = _FakeContinuity()
    watcher = Watcher(
        accounts=_StubAccounts(health),
        continuity=continuity,
        policy=resolve_policy(SwitchPolicyKind.MANUAL),
    )
    await watcher.poll_once()
    assert continuity.continued == []


async def test_automatic_failure_is_visible_and_redacted():
    class FailingContinuity(_FakeContinuity):
        async def continue_on_limit(self, _alias):
            raise RuntimeError("password=private-value failed")

    health = [
        _health("limited", active=True, allowed=False, quota=QuotaState.LIMITED_WITH_RESET),
        _health("ready"),
    ]
    events = []
    unsubscribe = bus.subscribe("switch.failed", lambda event: events.append(event))
    try:
        watcher = Watcher(
            accounts=_StubAccounts(health),
            continuity=FailingContinuity(),
            policy=resolve_policy(SwitchPolicyKind.AVAILABILITY_FAILOVER),
        )
        await watcher.poll_once()
    finally:
        unsubscribe()
    assert len(events) == 1
    assert "private-value" not in events[0].payload["detail"]
    assert "failed" in events[0].payload["detail"]


async def test_deferred_switch_rechecks_on_next_poll_without_failure_backoff():
    from codex_account_manager.core.errors import HandoffDeferredError

    class WaitingContinuity(_FakeContinuity):
        async def continue_on_limit(self, alias):
            self.continued.append(alias)
            if len(self.continued) == 1:
                raise HandoffDeferredError("Work is still running.")

    continuity = WaitingContinuity()
    health = [
        _health("limited", active=True, allowed=False, quota=QuotaState.LIMITED_WITH_RESET),
        _health("ready"),
    ]
    watcher = Watcher(
        accounts=_StubAccounts(health),
        continuity=continuity,
        policy=resolve_policy(SwitchPolicyKind.AVAILABILITY_FAILOVER),
    )
    events = []
    unsubscribe = bus.subscribe("switch.deferred", events.append)
    try:
        await watcher.poll_once()
        await watcher.poll_once()
    finally:
        unsubscribe()
    assert len(events) == 1
    assert continuity.continued == ["ready", "ready"]
    assert not watcher._failed_switches


async def test_temporary_account_lock_does_not_cause_five_minute_backoff():
    from codex_account_manager.core.errors import OperationBusyError

    class BusyContinuity(_FakeContinuity):
        async def continue_on_limit(self, alias):
            self.continued.append(alias)
            if len(self.continued) == 1:
                raise OperationBusyError("Another operation is in progress.", stage="prepare")

    continuity = BusyContinuity()
    watcher = Watcher(
        accounts=_StubAccounts(
            [
                _health("limited", active=True, allowed=False, quota=QuotaState.LIMITED_WITH_RESET),
                _health("ready"),
            ]
        ),
        continuity=continuity,
        policy=resolve_policy(SwitchPolicyKind.AVAILABILITY_FAILOVER),
    )
    await watcher.poll_once()
    assert not watcher._failed_switches
    await watcher.poll_once()
    assert continuity.continued == ["ready", "ready"]


async def test_new_install_defaults_to_automatic_and_sixty_seconds(migrated_db):
    continuity = _FakeContinuity()
    watcher = Watcher(
        accounts=_StubAccounts(
            [
                _health("limited", active=True, allowed=False, quota=QuotaState.LIMITED_WITH_RESET),
                _health("ready"),
            ]
        ),
        continuity=continuity,
    )
    await watcher.poll_once()
    assert continuity.continued == ["ready"]
    assert watcher.poll_seconds == 60


async def test_saved_manual_mode_and_custom_interval_are_respected(migrated_db):
    from codex_account_manager.storage.repositories import SettingsRepository

    settings = SettingsRepository()
    await settings.set("switch_policy", "manual")
    await settings.set("poll_seconds", "120")
    continuity = _FakeContinuity()
    watcher = Watcher(
        accounts=_StubAccounts(
            [
                _health("limited", active=True, allowed=False, quota=QuotaState.LIMITED_WITH_RESET),
                _health("ready"),
            ]
        ),
        continuity=continuity,
    )
    await watcher.poll_once()
    assert continuity.continued == []
    assert watcher.poll_seconds == 120


async def test_settings_event_wakes_monitor_without_waiting_old_interval(migrated_db):
    import asyncio

    from codex_account_manager.storage.repositories import SettingsRepository

    await SettingsRepository().set("monitor_enabled", "true")
    seen = asyncio.Queue()

    class Accounts:
        async def all_health(self, *, background=False):
            seen.put_nowait(True)
            return []

    watcher = Watcher(accounts=Accounts(), continuity=_FakeContinuity())
    task = asyncio.create_task(watcher.run())
    try:
        await asyncio.wait_for(seen.get(), 2)
        await SettingsRepository().set("poll_seconds", "90")
        bus.publish("monitor.settings_changed")
        await asyncio.wait_for(seen.get(), 2)
        assert watcher.poll_seconds == 90
    finally:
        watcher.stop()
        await asyncio.wait_for(task, 2)


async def test_warmup_waits_for_queued_continuation(migrated_db):
    import asyncio
    from unittest.mock import AsyncMock

    from codex_account_manager.continuity.automation import ContinuationTicket
    from codex_account_manager.storage.repositories import SettingsRepository

    await SettingsRepository().set("warmup_mode", "reset")
    continuity = _FakeContinuity()
    automation = continuity.automation
    started = asyncio.Event()
    finish = asyncio.Event()

    async def continue_work(_ticket):
        started.set()
        await finish.wait()

    automation.run = AsyncMock(side_effect=continue_work)
    automation.recover_pending.side_effect = lambda _owner: automation.launch_batch(
        [ContinuationTicket("thread", "turn", desktop=True)]
    )
    watcher = Watcher(
        accounts=_StubAccounts([_health("ready", active=True)]), continuity=continuity
    )
    warmed = asyncio.Event()
    watcher.warmup.run = AsyncMock(side_effect=lambda *_args: warmed.set())
    task = asyncio.create_task(watcher.run())
    try:
        await asyncio.wait_for(started.wait(), 2)
        watcher.warmup.run.assert_not_awaited()
        automation.recover_pending.side_effect = None
        finish.set()
        await asyncio.wait_for(asyncio.gather(*tuple(automation.tasks)), 2)
        bus.publish("monitor.refresh_requested")
        await asyncio.wait_for(warmed.wait(), 2)
        watcher.warmup.run.assert_awaited_once()
    finally:
        finish.set()
        watcher.stop()
        await asyncio.wait_for(task, 2)
        await automation.stop()


async def test_busy_health_automatically_recovers_before_normal_poll(migrated_db):
    import asyncio

    from codex_account_manager.accounts.service import AccountService
    from codex_account_manager.core.operation_lock import OperationLock
    from tests.fakes import FakeAppServer, account_auth

    service = AccountService(
        app_server_factory=lambda _: FakeAppServer(
            account_id="active", identity=account_identity("active")
        )
    )
    profile = await service.create_profile("active")
    await service.profiles.bind_account(profile.id, "active", user_id="test-user")
    service.credentials.profile_auth_path(profile.codex_home).write_bytes(account_auth("active"))
    service.credentials.write_active_atomic(account_auth("active"))
    continuity = _FakeContinuity()
    watcher = Watcher(accounts=service, continuity=continuity, poll_seconds=60)
    checked = asyncio.Event()
    received = asyncio.Queue()
    unsubscribe = bus.subscribe("monitor.status", lambda event: checked.set())
    unsubscribe_health = bus.subscribe(
        "health.updated", lambda event: received.put_nowait(event.payload["health"])
    )
    task = None
    try:
        with OperationLock(migrated_db.data_dir / "account-operation.lock"):
            task = asyncio.create_task(watcher.run())
            await asyncio.wait_for(checked.wait(), 2)
            await asyncio.sleep(0.1)
            assert received.empty(), "A busy read must not publish an account failure"
        health = await asyncio.wait_for(received.get(), 4)
        assert len(health) == 1 and health[0].is_active
        assert health[0].error is None and not health[0].stale
        assert continuity.continued == []
    finally:
        watcher.stop()
        if task:
            await asyncio.wait_for(task, 2)
        unsubscribe()
        unsubscribe_health()


def test_invalid_intervals_have_safe_default():
    from codex_account_manager.monitoring.settings import poll_interval

    for value in (None, "invalid", "", -1, 0, 29, 3601, True):
        assert poll_interval(value) == 60
    for value in (30, "120", 3600):
        assert poll_interval(value) == int(value)


async def test_failed_automatic_switch_uses_backoff_until_another_target(monkeypatch):
    from codex_account_manager.monitoring import watcher as module

    now = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])

    class FailingContinuity(_FakeContinuity):
        def __init__(self):
            super().__init__()
            self.calls = []

        async def continue_on_limit(self, alias):
            self.calls.append(alias)
            raise RuntimeError("Desktop did not start")

    health = [
        _health("limited", active=True, allowed=False, quota=QuotaState.LIMITED_WITH_RESET),
        _health("first"),
    ]
    continuity = FailingContinuity()
    watcher = Watcher(
        accounts=_StubAccounts(health),
        continuity=continuity,
        policy=resolve_policy(SwitchPolicyKind.AVAILABILITY_FAILOVER),
    )
    await watcher.poll_once()
    assert continuity.calls == ["first"]
    now[0] += 60
    await watcher.poll_once()
    assert continuity.calls == ["first"]
    now[0] += 240
    await watcher.poll_once()
    assert continuity.calls == ["first", "first"]
    now[0] += 60
    await watcher.poll_once()
    assert continuity.calls == ["first", "first"]
    health[1] = _health("second")
    await watcher.poll_once()
    assert continuity.calls == ["first", "first", "second"]


async def test_failed_target_does_not_block_other_ready_accounts(monkeypatch):
    from codex_account_manager.monitoring import watcher as module

    monkeypatch.setattr(module.time, "monotonic", lambda: 100.0)

    class Continuity(_FakeContinuity):
        async def continue_on_limit(self, alias):
            self.continued.append(alias)
            raise RuntimeError("Target verification failed")

    health = [
        _health("limited", active=True, allowed=False, quota=QuotaState.LIMITED_WITH_RESET),
        _health("first", secondary=0.0),
        _health("second", secondary=10.0),
    ]
    continuity = Continuity()
    watcher = Watcher(
        accounts=_StubAccounts(health),
        continuity=continuity,
        policy=resolve_policy(SwitchPolicyKind.AVAILABILITY_FAILOVER),
    )
    await watcher.poll_once()
    await watcher.poll_once()
    await watcher.poll_once()
    assert continuity.continued == ["first", "second"]


async def test_paused_monitor_refreshes_health_without_switching_or_tracking(migrated_db):
    import asyncio
    from unittest.mock import AsyncMock

    from codex_account_manager.storage.repositories import SettingsRepository

    await SettingsRepository().set("monitor_enabled", "false")
    watcher = Watcher(continuity=_FakeContinuity())
    watcher.poll_once = AsyncMock(return_value=[])
    task = asyncio.create_task(watcher.run())
    try:
        async with asyncio.timeout(2):
            while not watcher.poll_once.called:
                await asyncio.sleep(0.01)
        watcher.poll_once.assert_awaited_once_with(
            allow_switch=False, track_work=False, background=True
        )
        watcher.poll_once.reset_mock()
        bus.publish("monitor.settings_changed")
        await asyncio.sleep(0.05)
        watcher.poll_once.assert_not_awaited()
        bus.publish("monitor.refresh_requested")
        async with asyncio.timeout(2):
            while not watcher.poll_once.called:
                await asyncio.sleep(0.01)
        watcher.poll_once.assert_awaited_once_with(
            allow_switch=False, track_work=True, background=False
        )
        watcher.poll_once.reset_mock()
        await SettingsRepository().set("monitor_enabled", "true")
        bus.publish("monitor.settings_changed")
        async with asyncio.timeout(2):
            while not watcher.poll_once.called:
                await asyncio.sleep(0.01)
        watcher.poll_once.assert_awaited_once_with(
            allow_switch=True, track_work=True, background=True
        )
    finally:
        watcher.stop()
        await task


async def test_same_workspace_user_change_during_first_poll_discards_stale_health():
    from dataclasses import replace
    from unittest.mock import AsyncMock

    health = [
        replace(
            _health("source", active=True, allowed=False, quota=QuotaState.LIMITED_WITH_RESET),
            identity=account_identity("W1", "U1"),
        ),
        replace(_health("target"), identity=account_identity("W1", "U3")),
    ]
    continuity = _FakeContinuity()
    continuity.observe_work = AsyncMock(return_value=account_identity("W1", "U2").fingerprint)
    watcher = Watcher(
        accounts=_StubAccounts(health),
        continuity=continuity,
        policy=resolve_policy(SwitchPolicyKind.AVAILABILITY_FAILOVER),
    )
    await watcher.poll_once()
    assert not continuity.continued
    continuity.automation.recover_pending.assert_not_awaited()


async def test_smart_switch_rechecks_target_and_passes_explanation():
    from dataclasses import replace
    from datetime import timedelta
    from unittest.mock import AsyncMock

    now = datetime.now(UTC)

    def candidate(alias, weekly_used, hours):
        return replace(
            _health(alias, secondary=weekly_used),
            primary_used_percent=25,
            primary_resets_at=int((now + timedelta(hours=3)).timestamp()),
            secondary_resets_at=int((now + timedelta(hours=hours)).timestamp()),
        )

    source = _health("source", active=True, allowed=False, quota=QuotaState.LIMITED_NO_RESET)
    first = candidate("first", 80, 2)
    second = candidate("second", 40, 72)

    class Accounts(_StubAccounts):
        async def health(self, alias):
            return replace(first, stale=True) if alias == "first" else second

    continuity = _FakeContinuity()
    continuity.continue_on_limit = AsyncMock()
    watcher = Watcher(
        accounts=Accounts([source, first, second]),
        continuity=continuity,
        policy=resolve_policy(SwitchPolicyKind.SMART_QUOTA),
    )
    await watcher.poll_once()
    continuity.continue_on_limit.assert_awaited_once_with(
        "second",
        reason=HandoffReason.USAGE_LIMITED,
        selection_reason="Smart switching balanced available quota with upcoming resets.",
    )


async def test_smart_reranks_when_fresh_target_loses_reserve():
    from dataclasses import replace
    from datetime import timedelta
    from unittest.mock import AsyncMock

    now = datetime.now(UTC)

    def candidate(alias, used, hours):
        return replace(
            _health(alias, secondary=used),
            primary_used_percent=25,
            primary_resets_at=int((now + timedelta(hours=3)).timestamp()),
            secondary_resets_at=int((now + timedelta(hours=hours)).timestamp()),
        )

    source = _health("source", active=True, allowed=False, quota=QuotaState.LIMITED_NO_RESET)
    first = candidate("first", 80, 2)
    second = candidate("second", 40, 72)

    class Accounts(_StubAccounts):
        async def health(self, alias):
            return replace(first, secondary_used_percent=99) if alias == "first" else second

    continuity = _FakeContinuity()
    continuity.continue_on_limit = AsyncMock()
    watcher = Watcher(
        accounts=Accounts([source, first, second]),
        continuity=continuity,
        policy=resolve_policy(SwitchPolicyKind.SMART_QUOTA),
    )
    await watcher.poll_once()
    assert continuity.continue_on_limit.await_args.args == ("second",)


async def test_smart_selection_reason_is_saved_in_handoff_history(migrated_db):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from codex_account_manager.accounts.service import AccountService
    from codex_account_manager.continuity.service import ContinuityService
    from codex_account_manager.domain.states import TransactionStage

    accounts = AccountService()
    await accounts.create_profile("target")
    service = ContinuityService(accounts=accounts)
    transaction = SimpleNamespace(
        switch=AsyncMock(return_value=SimpleNamespace(final_stage=TransactionStage.COMMIT))
    )
    explanation = "Smart switching balanced available quota with upcoming resets."
    await service.handoff(
        "target",
        reason=HandoffReason.USAGE_LIMITED,
        transaction=transaction,
        selection_reason=explanation,
    )
    records = await service.recent_handoffs()
    assert records[0].success is True
    assert records[0].detail == explanation
