import asyncio
import json
import os
import subprocess
import sys
import time
from contextlib import closing
from io import BytesIO, StringIO
from pathlib import Path

import pytest

from codex_account_manager.antigravity import (
    MAX_STATUS_BYTES,
    AntigravityProfiles,
    parse_buckets,
    record_statusline,
    statusline_command,
)
from codex_account_manager.storage.database import connect


def status(email, remaining=0.43):
    return {
        "product": "antigravity",
        "email": email,
        "quota": {
            "gemini-weekly": {"remaining_fraction": remaining, "reset_time": "2026-11-28T10:15:00Z"}
        },
        "conversation_title": "sensitive example",
        "access_token": "fixture-never-store-token",
    }


async def test_profiles_keep_independent_quota_and_one_preference(migrated_db):
    store = AntigravityProfiles()
    await store.save("A@example.test", "Personal", plan="ultra_5x")
    await store.save("B@example.test", "Studio")
    with pytest.raises(ValueError, match="already saved"):
        await store.save("a@EXAMPLE.test", "Duplicate")
    assert not record_statusline(status("unknown@example.test"))
    assert record_statusline(status("A@example.test", 0))
    assert record_statusline(status("B@example.test", 0.43))
    assert not record_statusline({**status("A@example.test"), "quota": {}})
    await asyncio.gather(
        store.toggle_preferred("a@example.test"), store.toggle_preferred("b@example.test")
    )
    assert sum(profile.preferred for profile in await store.list()) == 1
    await store.save("a@example.test", "Renamed", existing=True)
    profiles = {profile.email: profile for profile in await AntigravityProfiles().list()}
    assert profiles["a@example.test"].alias == "Renamed"
    assert profiles["a@example.test"].plan == "ultra_5x"
    assert profiles["b@example.test"].plan is None
    await store.save("a@example.test", "Renamed", existing=True, plan="")
    assert next(p for p in await store.list() if p.email == "a@example.test").plan is None
    assert profiles["a@example.test"].quota[0].fraction == 0
    assert profiles["b@example.test"].quota[0].fraction == 0.43
    assert profiles["b@example.test"].quota[0].reset.isoformat() == "2026-11-28T10:15:00+00:00"
    assert profiles["a@example.test"].observed_at > 0
    import sqlite3

    with closing(sqlite3.connect(migrated_db.db_path)) as db:
        stored = repr(db.execute("SELECT * FROM antigravity_profiles").fetchall())
    assert "fixture-never-store-token" not in stored
    assert "sensitive example" not in stored
    assert "unknown@example.test" not in stored
    await store.remove("b@example.test")
    assert not record_statusline(status("b@example.test"))
    assert len(await store.list()) == 1


def test_buckets_distinguish_zero_unknown_and_disabled():
    buckets = parse_buckets(
        {
            "disabled": {"disabled": True},
            "numeric": {"remaining_amount": 12},
            "zero": {"remaining_fraction": 0},
            "bad": {
                "remaining_fraction": True,
                "remaining_amount": float("nan"),
                "reset_time": "2026-10-13",
            },
            "<script>": {"remaining_fraction": 1},
        }
    )
    assert [item.name for item in buckets] == ["disabled", "numeric", "zero"]
    assert buckets[0].disabled and buckets[0].fraction is None
    assert buckets[1].amount == 12 and buckets[1].fraction is None
    assert buckets[2].fraction == 0


async def test_reported_plan_respects_account_identity_manual_plan_and_quota_timestamp(migrated_db):
    store = AntigravityProfiles()
    await store.save("a@example.test", "Personal", plan="ultra_5x")
    await store.save("b@example.test", "Other")
    payload = status("A@example.test")
    assert record_statusline(payload)
    original = next(p for p in await store.list() if p.email == "a@example.test")
    assert record_statusline({**payload, "plan_tier": "Pro"})
    output = StringIO()
    plan_only = {**payload, "quota": {}, "plan_tier": "Google AI Ultra 20×"}
    statusline_command(BytesIO(json.dumps(plan_only).encode()), output)
    assert output.getvalue() == "QuotaCrew: plan synced\n"
    assert not record_statusline({**payload, "email": "unknown@example.test", "plan_tier": "Plus"})
    assert record_statusline({**payload, "plan_tier": "unrecognized private value"})
    accounts = {p.email: p for p in await store.list()}
    profile = accounts["a@example.test"]
    assert profile.plan == profile.display_plan == "ultra_5x"
    assert profile.detected_plan == "ultra_20x"
    assert profile.observed_at == original.observed_at and profile.quota == original.quota
    assert accounts["b@example.test"].display_plan is None
    await store.save(profile.email, profile.alias, plan="", existing=True)
    profile = next(p for p in await store.list() if p.email == original.email)
    assert profile.plan is None and profile.display_plan == "ultra_20x"


@pytest.mark.parametrize("raw", [b"broken json", b"[1, 2]", b" " * (MAX_STATUS_BYTES + 1)])
def test_bad_callback_payload_is_ignored(raw):
    output = StringIO()
    statusline_command(BytesIO(raw), output)
    assert output.getvalue() == "QuotaCrew: waiting for a saved account and quota\n"


async def test_cli_process_saves_snapshot_through_stdin(migrated_db):
    home = migrated_db.data_dir.parent
    env = os.environ.copy()
    env.update(
        {
            "WIN_PD_OVERRIDE_LOCAL_APPDATA": str(home),
            "XDG_DATA_HOME": str(home),
            "HOME": str(home),
            "USERPROFILE": str(home),
        }
    )
    from codex_account_manager.core.paths import APP_NAME

    # The application fixture uses its own custom directory name.
    data = home / APP_NAME
    if sys.platform == "darwin":
        data = home / "Library/Application Support" / APP_NAME
    data.mkdir(parents=True)
    import sqlite3

    with (
        closing(sqlite3.connect(migrated_db.db_path)) as original,
        closing(sqlite3.connect(data / "accounts.db")) as isolated,
    ):
        original.backup(isolated)
        isolated.execute(
            "INSERT INTO antigravity_profiles (email, alias) VALUES (?, ?)",
            ("a@example.test", "Personal"),
        )
        isolated.commit()
    result = subprocess.run(
        [sys.executable, "-m", "codex_account_manager.cli.entrypoint", "antigravity-status"],
        input=json.dumps({**status("a@example.test"), "plan_tier": "Pro"}),
        env=env,
        capture_output=True,
        text=True,
        timeout=8,
        check=True,
    )
    assert result.stdout.strip() == "QuotaCrew: quota synced"
    with closing(sqlite3.connect(data / "accounts.db")) as db:
        assert db.execute("SELECT detected_plan FROM antigravity_profiles").fetchone() == ("pro",)
        assert (
            json.loads(db.execute("SELECT quota FROM antigravity_profiles").fetchone()[0])[
                "gemini-weekly"
            ]["remaining_fraction"]
            == 0.43
        )


async def test_manual_switch_and_quota_view(qt_app, migrated_db, monkeypatch):
    from PySide6.QtWidgets import QLabel, QLineEdit, QProgressBar, QPushButton, QScrollArea
    from scripts.render_preview import PreviewRunner

    from codex_account_manager.gui import antigravity as ui
    from codex_account_manager.gui.main_window import MainWindow

    store = AntigravityProfiles()
    await store.save("a@example.test", "Personal")
    await store.save("b@example.test", "Studio", plan="ultra_20x")
    await store.toggle_preferred("b@example.test")
    time_before = time.time() - 3600
    with monkeypatch.context() as clock:
        clock.setattr("codex_account_manager.antigravity.time.time", lambda: time_before)
        record_statusline(status("b@example.test", 0.49))
    record_statusline({**status("a@example.test", 0), "plan_tier": "Pro"})
    calls = []
    monkeypatch.setattr(
        ui, "antigravity_executable", lambda: Path("C:/Antigravity/Antigravity.exe")
    )
    monkeypatch.setattr(ui, "launch_from_explorer", lambda path, args: calls.append((path, args)))
    if sys.platform != "win32":
        monkeypatch.setattr(ui.QProcess, "startDetached", lambda *args: (not calls.append(args), 1))
    window = MainWindow(PreviewRunner())
    try:
        index = next(
            i for i in range(window.nav.count()) if window.nav.item(i).text() == "Antigravity"
        )
        window.nav.setCurrentRow(index)
        view = window.antigravity
        assert window.stack.currentWidget() is view and window.topbar.isHidden()
        view._loaded(await store.list())
        window.resize(1040, 700)
        window.show()
        qt_app.processEvents()
        scroll = view.findChild(QScrollArea)
        assert scroll.horizontalScrollBar().maximum() == 0
        assert view.accounts.geometry().bottom() < view.switch.geometry().top()
        scroll.ensureWidgetVisible(view.reload_quota)
        assert (
            scroll.viewport()
            .rect()
            .contains(view.reload_quota.mapTo(scroll.viewport(), view.reload_quota.rect().center()))
        )
        assert view.accounts.rowCount() == 2
        original = view.accounts.item(0, 0)
        view._loaded(await store.list())
        assert view.accounts.item(0, 0) is original
        assert view.accounts.item(0, 0).text() == "Studio"
        assert not view.accounts.item(0, 0).icon().isNull()
        assert view.accounts.cellWidget(0, 2).findChild(QLabel).text() == "Google AI Ultra 20×"
        assert view.accounts.item(0, 4).text().startswith("Stale")
        meter = view.quotas.cellWidget(0, 2)
        assert meter.findChild(QLabel).text() == "49%"
        assert meter.findChild(QProgressBar).value() == 490
        view.switch.click()
        switch = next(iter(view._dialogs))
        assert switch.findChild(QLineEdit).text() == "b@example.test"
        assert not calls
        button = next(
            button
            for button in switch.findChildren(QPushButton)
            if button.text() == "Open Antigravity"
        )
        button.click()
        assert len(calls) == 1
        switch.close()
        view.search.setText("personal")
        assert view.accounts.rowCount() == 1
        assert view.accounts.cellWidget(0, 2).findChild(QLabel).text() == "Google AI Pro"
        assert "reported by Antigravity CLI" in view.accounts.item(0, 2).toolTip()
        assert view.quotas.cellWidget(0, 2).findChild(QLabel).text() == "0%"
        view.search.setText("missing")
        assert not view.switch.isEnabled()
        window.nav.setCurrentRow(0)
        assert window.stack.currentWidget() is window.dashboard and not window.topbar.isHidden()
    finally:
        window.dispose()
        window.deleteLater()
        qt_app.processEvents()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Antigravity controls")
@pytest.mark.parametrize("source", ["active", "saved"])
@pytest.mark.parametrize("quota_fails", [False, True])
async def test_switch_now_queues_during_background_quota(qt_app, monkeypatch, source, quota_fails):
    from PySide6.QtWidgets import QMessageBox

    from codex_account_manager.antigravity import AntigravityProfile
    from codex_account_manager.antigravity_rotation import QuotaRefresh, Rotation, RotationError
    from codex_account_manager.gui import antigravity as ui

    class Runner:
        pending = None

        def submit(self, coro, on_result, on_error):
            assert self.pending is None
            self.pending = (coro, on_result, on_error)

        async def finish(self):
            coro, result, error = self.pending
            self.pending = None
            try:
                value = await coro
            except Exception as exc:
                error(exc)
            else:
                result(value)

    active, target, other = (
        AntigravityProfile(
            email=f"{name}@example.test",
            alias=name,
            has_signin=True,
            preferred=False,
            observed_at=None,
            quota=(),
        )
        for name in ("Active", "Target", "Other")
    )
    runner = Runner()
    view = ui.AntigravityView(runner)
    switched = []

    async def refresh(*args, **kwargs):
        if quota_fails:
            raise RotationError("Quota check failed.")
        return QuotaRefresh(active.email, False)

    async def switch(_path, group, email, _desktop, *, progress):
        switched.append((email, group))
        progress("Reopening Antigravity App…")
        assert view.rotation_feedback.text() == "Reopening Antigravity App…"
        return Rotation(email, True)

    answers = iter((QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes))
    monkeypatch.setattr(ui.QMessageBox, "question", lambda *args: next(answers))
    monkeypatch.setattr(ui, "find_cli", lambda: Path("agy.exe"))
    monkeypatch.setattr(ui, "antigravity_executable", lambda: None)
    monkeypatch.setattr(ui, "refresh_quota", refresh)
    monkeypatch.setattr(ui, "refresh_saved_quota", refresh)
    monkeypatch.setattr(ui, "switch_saved", switch)
    monkeypatch.setattr(view, "_changed", lambda _: None)
    try:
        view._active_email = active.email
        view._loaded([active, target, other])
        view.accounts.selectRow(1)
        view.model_group.setCurrentIndex(1)
        if source == "saved":
            view._refresh_backup_quota(other.email, automatic=True)
        else:
            view._refresh_live_quota(automatic=True)
        assert view.switch.isEnabled()
        view.switch.click()
        assert view.switch.isEnabled() and view._manual_switch is None
        view.switch.click()
        assert not view.switch.isEnabled()
        assert view.switch.text() == "Waiting for quota…"
        view.accounts.selectRow(2)
        view.model_group.setCurrentIndex(0)
        assert not switched and view.rotation_busy
        await runner.finish()
        assert view.switch.text() == "Switching…" and not view.switch.isEnabled()
        await runner.finish()
        assert switched == [(target.email, "3p")] and not view.rotation_busy
        assert view.rotation_feedback.text() == f"Switched to {target.email}."
        assert view.switch.isEnabled()
    finally:
        view.deleteLater()
        qt_app.processEvents()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Antigravity controls")
async def test_window_saves_sign_in_checks_quota_and_pauses_auto_switch(
    qt_app, migrated_db, monkeypatch
):
    from dataclasses import replace

    from PySide6.QtWidgets import QLineEdit, QMessageBox, QPushButton
    from scripts.render_preview import PreviewRunner

    from codex_account_manager.antigravity_rotation import QuotaRefresh, Rotation, RotationError
    from codex_account_manager.gui import antigravity as ui

    class CapturingRunner(PreviewRunner):
        pending = None

        def submit(self, coro, on_result=None, on_error=None):
            assert self.pending is None
            self.pending = (coro, on_result, on_error)

        async def finish(self):
            coro, callback, on_error = self.pending
            self.pending = None
            try:
                result = await coro
            except Exception as error:
                if on_error is None:
                    raise
                on_error(error)
            else:
                callback(result)

    runner = CapturingRunner()
    view = ui.AntigravityView(runner)
    captured = []
    checked = []
    opened = []
    switched = []
    refreshed = []
    refreshed_backups = []
    backup_error = ""
    executable = Path("agy.exe")

    async def capture():
        captured.append(True)
        await view.store.save("a@example.test", "Personal")
        return "a@example.test"

    async def rotate(path, group, desktop):
        checked.append((path, group))
        return Rotation("b@example.test", True)

    async def switch_saved(path, group, email, desktop, *, progress):
        switched.append((path, group, email))
        progress("Verifying the selected Antigravity sign-in…")
        assert view.rotation_feedback.text() == "Verifying the selected Antigravity sign-in…"
        return Rotation(email, True)

    async def refresh_quota(path, group, *, expected_email=None):
        refreshed.append((path, group, expected_email))
        return QuotaRefresh("a@example.test", False)

    async def refresh_saved_quota(path, email):
        refreshed_backups.append((path, email))
        if backup_error:
            raise RotationError(backup_error)
        assert record_statusline(status(email, 0.37))

    monkeypatch.setattr(ui, "capture_signin", capture)
    monkeypatch.setattr(ui, "find_cli", lambda: executable)
    monkeypatch.setattr(ui, "rotate", rotate)
    monkeypatch.setattr(ui, "switch_saved", switch_saved)
    monkeypatch.setattr(ui, "refresh_quota", refresh_quota)
    monkeypatch.setattr(ui, "refresh_saved_quota", refresh_saved_quota)
    monkeypatch.setattr(
        ui, "antigravity_executable", lambda: Path("C:/Antigravity/Antigravity.exe")
    )
    monkeypatch.setattr(ui, "launch_from_explorer", lambda path, _: opened.append(path))
    monkeypatch.setattr(ui.QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    try:
        view.add.click()
        dialog = next(iter(view._dialogs))
        assert not opened
        assert not dialog.findChildren(QLineEdit)
        assert not captured
        buttons = {button.text(): button for button in dialog.findChildren(QPushButton)}
        buttons["Open Antigravity"].click()
        assert opened == [Path("C:/Antigravity/Antigravity.exe")]
        buttons["Save signed-in account"].click()
        await runner.finish()
        await runner.finish()
        assert captured == [True]
        assert not view._dialogs
        assert view.rotation_feedback.text() == "Sign-in saved for a@example.test."
        assert not view.auto_switch.isEnabled()

        await view.store.save("b@example.test", "Backup")
        async with connect() as db:
            await db.execute("UPDATE antigravity_profiles SET saved_signin = ?", (b"fixture",))
            await db.commit()
        view._loaded([replace(profile, has_signin=True) for profile in await view.store.list()])
        assert view.accounts.item(0, 3).text() == "Saved"
        assert view.auto_switch.isEnabled()
        view.set_monitoring_enabled(True)
        view.set_poll_interval(45)
        assert view.quota_timer.isActive() and view.quota_timer.interval() == 45000
        timer_id = view.quota_timer.id()
        view.set_poll_interval(45)
        view.set_monitoring_enabled(True)
        assert view.quota_timer.id() == timer_id
        assert not view.auto_switch.isChecked()
        record_statusline(
            {
                **status("a@example.test", 0.48),
                "quota": {
                    "3p-weekly": {
                        "remaining_fraction": 1,
                        "reset_time": "1970-01-01T00:00:00Z",
                    }
                },
            }
        )
        view.quota_timer.timeout.emit()
        await runner.finish()
        await runner.finish()
        assert refreshed == [(executable, "gemini", None)] and not checked and not switched
        assert view.rotation_feedback.text() == "Sign-in saved for a@example.test."
        view.accounts.selectRow(1)
        assert view.quotas.item(0, 0).text() == "Claude / GPT"
        assert view.quotas.item(0, 1).text() == "7 days"
        assert view.quotas.item(0, 3).text() == "—"
        assert not view.switch.isEnabled()
        view.refresh_from_shortcut()
        await runner.finish()
        await runner.finish()
        assert refreshed[-1] == (executable, "gemini", "a@example.test")
        assert view.quota_feedback.text() == "Quota refreshed for a@example.test."
        view._loaded([replace(profile, has_signin=True) for profile in await view.store.list()])
        backup_row = next(
            row
            for row in range(view.accounts.rowCount())
            if view.accounts.item(row, 1).text() == "b@example.test"
        )
        view.accounts.selectRow(backup_row)
        assert view.quota_feedback.isHidden()
        assert view.quota_status.text() == "Auto-refresh every 5 min"
        view.reload_quota.click()
        assert not any(
            button.isEnabled() for button in (view.switch, view.pin, view.edit, view.remove)
        )
        await runner.finish()
        await runner.finish()
        assert view.edit.isEnabled() and view.switch.isEnabled()
        assert refreshed_backups == [(executable, "b@example.test")]
        assert view.quota_feedback.text() == "Quota refreshed for b@example.test."
        assert view._active_email == "a@example.test"
        view._loaded([replace(profile, has_signin=True) for profile in await view.store.list()])
        assert view.backup_quota_timer.isActive()
        view.backup_quota_timer.timeout.emit()
        assert runner.pending is None  # The manual check reset the per-account cadence.
        view._backup_due.clear()
        view.backup_quota_timer.timeout.emit()
        await runner.finish()
        await runner.finish()
        assert refreshed_backups == [(executable, "b@example.test")] * 2

        backup_error = "Sign in again to refresh quota for this saved Antigravity account."
        view._backup_due.clear()
        view.backup_quota_timer.timeout.emit()
        await runner.finish()
        await runner.finish()
        assert view.quota_status.text().startswith("Last refresh failed")
        assert view.quota_feedback.text() == backup_error and not view.quota_feedback.isHidden()
        view.accounts.selectRow(1 - backup_row)
        assert view.quota_feedback.isHidden()
        view.accounts.selectRow(backup_row)
        assert view.quota_feedback.text() == backup_error and not view.quota_feedback.isHidden()
        backup_error = ""
        view._backup_due.clear()
        view.backup_quota_timer.timeout.emit()
        await runner.finish()
        await runner.finish()
        assert view.quota_feedback.isHidden()
        assert "Auto-refresh every 5 min" in view.quota_status.text()

        view._loaded([replace(profile, has_signin=True) for profile in await view.store.list()])
        view.auto_switch.click()
        assert view.quota_timer.isActive()
        view.set_monitoring_enabled(False)
        assert not view.quota_timer.isActive()
        assert not view.backup_quota_timer.isActive()
        view.auto_switch.setChecked(False)

        view.model_group.setCurrentIndex(1)
        view.check_switch.click()
        await runner.finish()
        await runner.finish()
        assert checked == [(executable, "3p")]
        assert view.rotation_feedback.text() == "Switched to b@example.test."

        view._loaded([replace(profile, has_signin=True) for profile in await view.store.list()])
        assert view.switch.text() == "Active" and not view.switch.isEnabled()
        view.accounts.selectRow(1)
        assert view.switch.text() == "Switch now"
        selected = view.accounts.item(view.accounts.currentRow(), 1).text()
        view.switch.click()
        await runner.finish()
        await runner.finish()
        assert switched == [(executable, "3p", selected)]
        assert view.rotation_feedback.text() == f"Switched to {selected}."
    finally:
        view.quota_timer.stop()
        view.deleteLater()
        qt_app.processEvents()
