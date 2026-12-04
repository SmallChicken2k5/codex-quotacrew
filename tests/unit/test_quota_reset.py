from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from codex_account_manager.accounts.service import AccountService
from codex_account_manager.adapters.app_server import CodexAppServer
from codex_account_manager.core.errors import (
    AccountMismatchError,
    AppServerError,
    ProfileNotFoundError,
)
from codex_account_manager.core.operation_lock import OperationLock
from codex_account_manager.domain.identity import AccountIdentity
from tests.fakes import FakeAppServer, account_identity


@pytest.mark.parametrize("outcome", ["reset", "alreadyRedeemed", "nothingToReset", "noCredit"])
async def test_consume_uses_official_rpc_without_automatic_retry(tmp_paths, outcome):
    server = CodexAppServer(tmp_paths.shared_codex_home)
    server._request = AsyncMock(return_value={"outcome": outcome})
    assert await server.consume_quota_reset("request-1") == outcome
    server._request.assert_awaited_once_with(
        "account/rateLimitResetCredit/consume", {"idempotencyKey": "request-1"}
    )


@pytest.mark.parametrize("result", [{}, {"outcome": "future"}, {"outcome": None}, {"outcome": []}])
async def test_consume_never_claims_unknown_outcomes_are_success(tmp_paths, result):
    server = CodexAppServer(tmp_paths.shared_codex_home)
    server._request = AsyncMock(return_value=result)
    with pytest.raises(AppServerError, match="unknown quota reset"):
        await server.consume_quota_reset("request-1")
    assert server._request.await_count == 1


async def test_consume_rejects_empty_key(tmp_paths):
    server = CodexAppServer(tmp_paths.shared_codex_home)
    server._request = AsyncMock()
    with pytest.raises(ValueError):
        await server.consume_quota_reset(" ")
    server._request.assert_not_awaited()


async def setup_reset(migrated_db):
    fake = FakeAppServer()
    fake.consume_quota_reset = AsyncMock(return_value="reset")
    service = AccountService(app_server_factory=lambda _: fake)
    profile = await service.create_profile("Example")
    await service.bind_current_account(profile.alias)
    snapshot = await fake.read_account()
    fake.read_account = AsyncMock(return_value=snapshot)
    return service, profile, fake, snapshot


@pytest.mark.parametrize("outcome", ["reset", "alreadyRedeemed", "nothingToReset", "noCredit"])
async def test_reset_verifies_then_consumes_then_refreshes(migrated_db, outcome):
    service, profile, fake, snapshot = await setup_reset(migrated_db)
    order = []

    async def read(**kwargs):
        assert kwargs == {"include_identity": True}
        order.append("read")
        return snapshot

    async def consume(key):
        assert key
        order.append("consume")
        return outcome

    fake.read_account.side_effect = read
    fake.consume_quota_reset.side_effect = consume
    assert await service.reset_quota(profile.id) == (outcome, True)
    assert order == ["read", "consume", "read"]
    assert fake.closed


@pytest.mark.parametrize(
    "identity",
    [None, AccountIdentity(), account_identity("wrong"), account_identity(user="other-user")],
)
async def test_reset_rejects_wrong_or_unknown_owner(migrated_db, identity):
    service, profile, fake, snapshot = await setup_reset(migrated_db)
    fake.read_account.return_value = replace(snapshot, identity=identity)
    with pytest.raises(AccountMismatchError):
        await service.reset_quota(profile.id)
    fake.consume_quota_reset.assert_not_awaited()
    assert fake.closed


async def test_reset_rejects_removed_profile_without_starting_server(migrated_db):
    factory = AsyncMock()
    service = AccountService(app_server_factory=factory)
    with pytest.raises(ProfileNotFoundError):
        await service.reset_quota("removed")
    factory.assert_not_called()


async def test_uncertain_reset_reuses_persisted_key_after_restart(migrated_db):
    service, profile, fake, _ = await setup_reset(migrated_db)
    fake.consume_quota_reset.side_effect = [
        AppServerError("connection lost"),
        "alreadyRedeemed",
        "reset",
    ]
    with pytest.raises(AppServerError, match="connection lost"):
        await service.reset_quota(profile.id)
    restarted = AccountService(app_server_factory=lambda _: fake)
    assert await restarted.reset_quota(profile.id) == ("alreadyRedeemed", True)
    assert await restarted.reset_quota(profile.id) == ("reset", True)
    keys = [call.args[0] for call in fake.consume_quota_reset.await_args_list]
    assert keys[0] == keys[1]
    assert keys[2] != keys[0]


async def test_refresh_error_does_not_report_reset_failure(migrated_db):
    service, profile, fake, snapshot = await setup_reset(migrated_db)
    fake.read_account.side_effect = [snapshot, AppServerError("offline")]
    assert await service.reset_quota(profile.id) == ("reset", False)
    fake.consume_quota_reset.assert_awaited_once()


async def test_reset_serializes_with_switches(migrated_db):
    from codex_account_manager.core.errors import OperationBusyError

    service, profile, fake, _ = await setup_reset(migrated_db)
    with OperationLock(migrated_db.data_dir / "account-operation.lock"):
        with pytest.raises(OperationBusyError):
            await service.reset_quota(profile.id)
    fake.consume_quota_reset.assert_not_awaited()


def test_dialog_requires_click_blocks_duplicates_and_retries_same_account(qt_app):
    from PySide6.QtWidgets import QWidget
    from scripts.render_preview import sample_profiles

    from codex_account_manager.gui.quota_reset import QuotaResetDialog

    class Runner:
        calls = []

        def submit(self, coro, on_result, on_error):
            coro.close()
            self.calls.append((on_result, on_error))

    parent = QWidget()
    runner = Runner()
    accounts = type("Accounts", (), {"reset_quota": AsyncMock()})()
    health = sample_profiles()[0]
    dialog = QuotaResetDialog(parent, health, runner, accounts)
    assert not runner.calls
    dialog.reset_button.click()
    dialog._reset()
    dialog.reject()
    assert dialog._busy and not dialog.close_button.isEnabled()
    assert len(runner.calls) == 1
    runner.calls[0][1](AppServerError("offline"))
    assert dialog.reset_button.isEnabled()
    dialog.reset_button.click()
    accounts.reset_quota.assert_called_with(health.profile_id)
    runner.calls[1][0](("reset", True))
    assert not dialog.reset_button.isEnabled()
    assert dialog.close_button.isEnabled()
    assert "completed" in dialog.status.text()
    dialog.close()
    parent.close()


@pytest.mark.parametrize(
    "field,value",
    [("stale", True), ("account_match", False), ("auth_present", False), ("reauth_required", True)],
)
def test_dialog_disables_unverified_or_stale_account(qt_app, field, value):
    from PySide6.QtWidgets import QWidget
    from scripts.render_preview import PreviewRunner, sample_profiles

    from codex_account_manager.gui.quota_reset import QuotaResetDialog

    parent = QWidget()
    dialog = QuotaResetDialog(
        parent, replace(sample_profiles()[0], **{field: value}), PreviewRunner(), AccountService()
    )
    assert not dialog.reset_button.isEnabled()
    dialog.close()
    parent.close()


def test_credit_dialog_survives_monitor_replacing_its_account_row(qt_app):
    from PySide6.QtCore import QCoreApplication, QEvent, QTimer
    from PySide6.QtWidgets import QPushButton, QVBoxLayout, QWidget
    from scripts.render_preview import sample_profiles

    from codex_account_manager.gui.account_table import AccountTable

    host = QWidget()
    table = AccountTable()
    QVBoxLayout(host).addWidget(table)
    health = sample_profiles()[0]
    table.set_profiles([health], email_visible=False)
    row = table.rows[health.alias]
    requests = []
    table.reset_quota_requested.connect(requests.append)

    def replace_row():
        table.set_profiles([health], email_visible=False)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        dialog = qt_app.activeModalWidget()
        reset = next(
            b for b in dialog.findChildren(QPushButton) if b.text().startswith("Reset quota")
        )
        reset.click()

    QTimer.singleShot(0, replace_row)
    row._show_reset_credits(health)
    assert requests == [health]
    host.close()
