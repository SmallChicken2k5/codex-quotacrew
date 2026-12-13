"""Antigravity account catalog, quota checks and Windows sign-in rotation."""

from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

import psutil
from PySide6.QtCore import QProcess, QSignalBlocker, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from codex_account_manager.antigravity import (
    ANTIGRAVITY_PLANS,
    STATUS_COMMAND,
    AntigravityProfile,
    AntigravityProfiles,
    QuotaBucket,
    normalize_email,
)
from codex_account_manager.antigravity_interruption import (
    InterruptionError,
    configure_hook,
    hook_enabled,
    pending_turn,
)
from codex_account_manager.antigravity_monitor import BACKUP_REFRESH_SECONDS, refresh_saved_quota
from codex_account_manager.antigravity_rotation import (
    QuotaRefresh,
    Rotation,
    capture_signin,
    continue_desktop,
    find_cli,
    refresh_quota,
    rotate,
    switch_saved,
)
from codex_account_manager.core.logging import get_logger
from codex_account_manager.core.paths import paths
from codex_account_manager.core.windows_shell import launch_from_explorer
from codex_account_manager.gui.async_runner import AsyncRunner
from codex_account_manager.gui.design import make_icon
from codex_account_manager.gui.i18n import format_timestamp, tr
from codex_account_manager.gui.view_base import BaseView, page_panel, table_widget, view_header
from codex_account_manager.gui.widgets import ComboBox, ToggleSwitch, label
from codex_account_manager.platform import antigravity_app, antigravity_ide

AUTH_GUIDE = "https://antigravity.google/docs/install/"
DOWNLOADS = "https://antigravity.google/download"
SETUP_GUIDE = "https://antigravity.google/docs/cli/commands/statusline/"
FRESH_SECONDS = 15 * 60
QUOTA_GROUPS = {"gemini": "Gemini", "3p": "Claude / GPT"}
QUOTA_WINDOWS = {"5h": "5 hours", "weekly": "7 days"}
QUOTA_ORDER = {name: index for index, name in enumerate(QUOTA_GROUPS)}
log = get_logger(__name__)


def antigravity_executable() -> Path | None:
    if sys.platform == "win32":
        local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
        system = Path(os.environ.get("ProgramFiles", "C:/Program Files"))
        choices = [
            local / "Programs/antigravity/Antigravity.exe",
            Path.home() / "AppData/Local/Programs/antigravity/Antigravity.exe",
            system / "Antigravity/Antigravity.exe",
        ]
    elif sys.platform == "darwin":
        choices = [Path("/Applications/Antigravity.app")]
    else:
        executable = shutil.which("antigravity")
        choices = [Path(executable)] if executable else []
    return next(
        (path for path in choices if path.is_file() or path.suffix == ".app" and path.is_dir()),
        None,
    )


def _cx_executable() -> Path | None:
    directory = Path(sys.executable).parent
    name = "cx.exe" if sys.platform == "win32" else "cx"
    located = shutil.which("cx")
    choices = [directory / "cli" / name, directory / name]
    if located:
        choices.append(Path(located))
    return next((path for path in choices if path.is_file()), None)


def statusline_setup() -> str | None:
    executable = _cx_executable()
    if executable is None:
        return None
    if sys.platform == "win32":
        # cmd.exe expands these even within double-quoted paths.
        if any(character in str(executable) for character in "%!\r\n"):
            return None
        command = f'""{executable}" {STATUS_COMMAND}"'
    else:
        command = f"{shlex.quote(str(executable))} {STATUS_COMMAND}"
    return f"/statusline {command}"


def _text(text: str, style: str = "Muted") -> QLabel:
    label = QLabel(text)
    label.setObjectName(style)
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


class ProfileDialog(QDialog):
    def __init__(self, parent, profile: AntigravityProfile | None):
        super().__init__(parent)
        self.setWindowTitle(tr("Edit account" if profile else "Add Antigravity account"))
        self.setMinimumWidth(445)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.email = QLineEdit(profile.email if profile else "")
        self.email.setReadOnly(profile is not None)
        self.email.setMaxLength(254)
        self.alias = QLineEdit(profile.alias if profile else "")
        self.alias.setMaxLength(80)
        form.addRow(tr("Google account email"), self.email)
        form.addRow(tr("Display name (optional)"), self.alias)
        self.plan = ComboBox()
        automatic = ANTIGRAVITY_PLANS.get(profile.detected_plan or "") if profile else None
        self.plan.addItem(
            tr("Automatic · {plan}", plan=automatic) if automatic else tr("Automatic"), ""
        )
        for code, title in ANTIGRAVITY_PLANS.items():
            self.plan.addItem(title, code)
        self.plan.setCurrentIndex(self.plan.findData(profile.plan or "") if profile else 0)
        form.addRow(tr("Plan"), self.plan)
        layout.addLayout(form)
        layout.addWidget(_text(tr("Choose the plan shown on your Google account.")))
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        save = buttons.button(QDialogButtonBox.StandardButton.Save)
        save.setText(tr("Save"))
        save.setEnabled(profile is not None)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(tr("Cancel"))
        self.email.textChanged.connect(
            lambda value: save.setEnabled(normalize_email(value) is not None)
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class AntigravityView(BaseView):
    _switch_progress = Signal(str)

    def __init__(self, runner: AsyncRunner):
        super().__init__()
        self.runner = runner
        self.store = AntigravityProfiles()
        self._profiles: list[AntigravityProfile] = []
        self._busy = False
        self._reload_pending = False
        self._rotation_busy = False
        self._background_quota: str | None = None
        self._confirming_switch = False
        self._manual_switch: tuple[str, str, float] | None = None
        self._switch_progress.connect(self._show_switch_progress)
        self._checking_interruption = False
        self._next_interruption = 0.0
        self._next_status = 0.0
        self._monitoring_enabled = False
        self._active_email: str | None = None
        self._backup_due: dict[str, float] = {}
        self._quota_errors: dict[str, str] = {}
        self._quota_feedback: tuple[str, str] | None = None
        self._shown_accounts: tuple[tuple, ...] | None = None
        self._hook_executable = _cx_executable() if sys.platform == "win32" else None
        self._shown_quotas: tuple[tuple[QuotaBucket, str], ...] = ()
        self._dialogs: set[QDialog] = set()

        self.add = QPushButton(tr("Add account"))
        self.add.setObjectName("Primary")
        self.add.clicked.connect(self._add_account)
        self._root.addWidget(
            view_header(
                "Antigravity",
                tr("View and refresh quota for your Antigravity accounts."),
                self.add,
            )
        )

        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        content = QWidget()
        sections = QVBoxLayout(content)
        sections.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        sections.setContentsMargins(0, 0, 0, 0)
        sections.setSpacing(12)
        scroll.setWidget(content)
        self._root.addWidget(scroll, 1)

        panel, body = page_panel()
        body.setSpacing(10)
        sections.addWidget(panel, 1)
        self.accounts = table_widget(
            [
                tr("Account"),
                tr("Google account email"),
                tr("Plan"),
                tr("Sign-in"),
                tr("Last quota update"),
            ]
        )
        self.accounts.fit_columns((90, 120, 130, 88, 113), (1, 2, 2, 1, 1))
        self.accounts.setMinimumHeight(114)
        self.accounts.verticalHeader().setDefaultSectionSize(36)
        self.accounts.empty.set_content(
            tr("No Antigravity accounts saved"), tr("Add a Google account to track its quota here.")
        )

        toolbar = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("Search by account name or email"))
        self.search.setAccessibleName(self.search.placeholderText())
        self.search.textChanged.connect(self._show_accounts)
        toolbar.addWidget(self.search, 1)
        open_app = QPushButton(tr("Open Antigravity"))
        open_app.setToolTip(tr("Open or focus the Antigravity desktop app."))
        open_app.clicked.connect(lambda: self._open_client(self))
        toolbar.addWidget(open_app)
        setup = QPushButton(tr("Connect CLI"))
        setup.clicked.connect(self.show_setup)
        toolbar.addWidget(setup)
        self.capture = QPushButton(tr("Save current sign-in"))
        self.capture.clicked.connect(self._capture_signin)
        self.capture.setVisible(sys.platform == "win32")
        toolbar.addWidget(self.capture)
        body.addLayout(toolbar)
        body.addWidget(self.accounts, 2)

        actions = QHBoxLayout()
        self.switch = QPushButton(tr("Switch manually"))
        self.switch.setObjectName("Primary")
        self.switch.clicked.connect(self._show_switch)
        actions.addWidget(self.switch)
        self.pin = QPushButton(tr("Set preferred"))
        self.pin.clicked.connect(self._toggle_preferred)
        actions.addWidget(self.pin)
        actions.addStretch()
        self.edit = QPushButton(tr("Edit account"))
        self.edit.clicked.connect(self._edit_selected)
        actions.addWidget(self.edit)
        self.remove = QPushButton(tr("Remove"))
        self.remove.clicked.connect(self._remove_selected)
        actions.addWidget(self.remove)
        body.addLayout(actions)

        self.rotation_controls = self._build_rotation_controls()
        self.rotation_controls.setVisible(sys.platform == "win32")
        body.addWidget(self.rotation_controls)

        self.feedback = _text("", "Accent")
        self.feedback.hide()
        body.addWidget(self.feedback)

        quota_panel, quota_body = page_panel()
        quota_body.setSpacing(10)
        sections.addWidget(quota_panel, 2)
        self.quota_title = _text(tr("Model quotas"), "FieldTitle")
        quota_header = QHBoxLayout()
        headings = QVBoxLayout()
        headings.setSpacing(4)
        headings.addWidget(self.quota_title)
        self.quota_status = _text("")
        self.quota_status.hide()
        headings.addWidget(self.quota_status)
        quota_header.addLayout(headings, 1)
        self.reload_quota = QPushButton(tr("Refresh quota"))
        self.reload_quota.setObjectName("Primary")
        if sys.platform == "win32":
            self.reload_quota.clicked.connect(self._refresh_selected_quota)
        else:
            self.reload_quota.setText(tr("Refresh"))
            self.reload_quota.clicked.connect(self.refresh)
        quota_header.addWidget(self.reload_quota)
        quota_body.addLayout(quota_header)
        self.quota_feedback = _text("", "Accent")
        self.quota_feedback.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.quota_feedback.hide()
        quota_body.addWidget(self.quota_feedback)
        self.quotas = table_widget(
            [tr("Model group"), tr("Window"), tr("Quota left"), tr("Next reset")]
        )
        self.quota_title.setBuddy(self.quotas)
        self.quotas.fit_columns((120, 66, 118, 125), (1, 1, 3, 2))
        self.quotas.empty.set_content(
            tr("No quota snapshot"),
            tr("Save your sign-in and select Refresh quota to read your usage limits."),
        )
        self.quotas.setMinimumHeight(182)
        self.quotas.verticalHeader().setDefaultSectionSize(32)
        quota_body.addWidget(self.quotas, 1)

        self.timer = QTimer(self)
        self.timer.setInterval(5000)
        self.timer.timeout.connect(self.refresh)
        self.accounts.itemSelectionChanged.connect(self._show_selected)
        self._show_selected()

    def _build_rotation_controls(self) -> QWidget:
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        actions = QHBoxLayout()
        self.model_group = ComboBox()
        self.model_group.setAccessibleName(tr("Quota group"))
        self.model_group.addItem(tr("Gemini"), "gemini")
        self.model_group.addItem(tr("Claude / GPT"), "3p")
        actions.addWidget(self.model_group)
        self.check_switch = QPushButton(tr("Check quota and switch"))
        self.check_switch.clicked.connect(self._check_rotation)
        actions.addWidget(self.check_switch)
        self.auto_switch = ToggleSwitch(tr("Auto-switch"))
        self.auto_switch.setEnabled(False)
        auto_label = _text(tr("Auto-switch"))
        auto_label.setBuddy(self.auto_switch)
        actions.addStretch()
        actions.addWidget(auto_label)
        actions.addWidget(self.auto_switch)
        layout.addLayout(actions)
        clients = QHBoxLayout()
        self.client_status = _text("")
        clients.addWidget(self.client_status, 1)
        self.open_ide = QPushButton(tr("Open IDE"))
        self.open_ide.clicked.connect(lambda: self._open_client(self, ide=True))
        clients.addWidget(self.open_ide)
        self.manage_ide = ToggleSwitch(tr("Manage IDE"))
        self.manage_ide.setChecked(antigravity_ide.enabled())
        self.manage_ide.toggled.connect(self._toggle_ide)
        manage_label = _text(tr("Manage IDE"))
        manage_label.setBuddy(self.manage_ide)
        clients.addWidget(manage_label)
        clients.addWidget(self.manage_ide)
        layout.addLayout(clients)
        help_row = QHBoxLayout()
        help_row.addWidget(
            _text(
                tr(
                    "Switching restarts managed apps. Save files and close terminals and separate CLI sessions first."
                )
            ),
            1,
        )
        logs = QPushButton(tr("Open logs"))
        logs.clicked.connect(self._open_logs)
        help_row.addWidget(logs)
        layout.addLayout(help_row)
        self.rotation_feedback = _text("")
        self.rotation_feedback.hide()
        layout.addWidget(self.rotation_feedback)
        self.quota_timer = QTimer(self)
        self.quota_timer.setInterval(60_000)
        self.quota_timer.timeout.connect(self._poll_quota)
        self.backup_quota_timer = QTimer(self)
        # Leave a backup slot between active polls even at the shortest interval.
        self.backup_quota_timer.setInterval(20_000)
        self.backup_quota_timer.timeout.connect(self._poll_backup_quota)
        self.interruption_timer = QTimer(self)
        self.interruption_timer.setInterval(5000)
        self.interruption_timer.timeout.connect(self._poll_interrupted_turn)
        self.auto_switch.toggled.connect(self._toggle_auto_switch)
        return panel

    def _ide_options(self) -> dict[str, Path]:
        app = antigravity_ide.executable() if self.manage_ide.isChecked() else None
        return {"ide": app} if app else {}

    def _toggle_ide(self, enabled: bool) -> None:
        def reset() -> None:
            with QSignalBlocker(self.manage_ide):
                self.manage_ide.setChecked(antigravity_ide.enabled())

        if not enabled:
            try:
                antigravity_ide.set_enabled(False)
            except OSError:
                reset()
                self._rotation_message(tr("Could not save IDE preferences."))
            return
        app = antigravity_ide.executable()
        if (
            app is None
            or self.rotation_busy
            or QMessageBox.question(
                self,
                tr("Manage IDE"),
                tr(
                    "Install QuotaCrew IDE Guard for this Windows user? Switching may restart one trusted local folder. IDE chats will not be replayed."
                ),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            reset()
            return
        reset()

        async def install():
            await asyncio.to_thread(antigravity_ide.install_guard, app)
            antigravity_ide.set_enabled(True)

        def installed(_):
            reset()
            return tr("IDE Guard installed. Reload Antigravity IDE when ready.")

        self._run_rotation_action(install(), installed)

    def _refresh_clients(self) -> None:
        if sys.platform != "win32" or monotonic() < self._next_status:
            return
        self._next_status = monotonic() + 15
        ide = antigravity_ide.executable()
        self.manage_ide.setEnabled(
            not self.rotation_busy and (ide is not None or self.manage_ide.isChecked())
        )
        names = {(proc.info["name"] or "").casefold() for proc in psutil.process_iter(["name"])}
        clients = []
        for name, file in (
            ("Desktop", "antigravity.exe"),
            ("IDE", "antigravity ide.exe"),
            ("agy", "agy.exe"),
        ):
            if file in names:
                clients.append(name)
        self.client_status.setText(tr("Running: {apps}", apps=" · ".join(clients) or "—"))

    def set_monitoring_enabled(self, enabled: bool) -> None:
        self._monitoring_enabled = enabled
        self._sync_quota_timer()

    def set_poll_interval(self, seconds: int) -> None:
        milliseconds = seconds * 1000
        if self.quota_timer.interval() != milliseconds:
            self.quota_timer.setInterval(milliseconds)
        self._sync_quota_timer()

    def _toggle_auto_switch(self, enabled: bool) -> None:
        if self._hook_executable is not None:
            try:
                configure_hook(self._hook_executable, enabled=enabled)
            except InterruptionError as exc:
                with QSignalBlocker(self.auto_switch):
                    self.auto_switch.setChecked(not enabled)
                self._rotation_message(tr(str(exc)))
                return
        if enabled and self._monitoring_enabled:
            self._rotation_message(
                tr(
                    "Auto-switch is on. Antigravity can continue an interrupted conversation after switching accounts."
                )
            )
        elif not enabled:
            self._rotation_message(
                tr("Auto-switch is off. Quota still refreshes while monitoring is active.")
            )
        self._sync_interruption_timer()

    def _sync_interruption_timer(self) -> None:
        if self._monitoring_enabled and self.auto_switch.isChecked():
            if not self.interruption_timer.isActive():
                self.interruption_timer.start()
        else:
            self.interruption_timer.stop()

    def _sync_quota_timer(self) -> None:
        if sys.platform == "win32" and self._monitoring_enabled and self._profiles:
            if not self.quota_timer.isActive():
                self.quota_timer.start()
                QTimer.singleShot(0, self, self._poll_quota)
        else:
            self.quota_timer.stop()
        if (
            sys.platform == "win32"
            and self._monitoring_enabled
            and any(profile.has_signin for profile in self._profiles)
        ):
            if not self.backup_quota_timer.isActive():
                self.backup_quota_timer.start()
        else:
            self.backup_quota_timer.stop()
        self._sync_interruption_timer()
        self._update_quota_status(self._select_profile())

    def _poll_quota(self) -> None:
        if self._monitoring_enabled and self._profiles and not self._confirming_switch:
            self._refresh_live_quota(automatic=True)

    def _poll_backup_quota(self) -> None:
        if self._rotation_busy or self._confirming_switch or not self._monitoring_enabled:
            return
        now = monotonic()
        due = min(
            (
                profile.email
                for profile in self._profiles
                if profile.has_signin and profile.email != self._active_email
            ),
            key=lambda email: self._backup_due.get(email, 0),
            default=None,
        )
        if due is not None and self._backup_due.get(due, 0) <= now:
            self._refresh_backup_quota(due, automatic=True)

    @property
    def rotation_busy(self) -> bool:
        return self._rotation_busy or self._confirming_switch

    def refresh_from_shortcut(self) -> None:
        if self.reload_quota.isEnabled():
            self.reload_quota.click()
        elif not self._rotation_busy:
            self.refresh()

    def _refresh_selected_quota(self) -> None:
        profile = self._select_profile()
        if profile is None or self._rotation_busy:
            return
        if profile.email == self._active_email:
            self._refresh_live_quota(expected_email=profile.email)
        elif profile.has_signin:
            self._refresh_backup_quota(profile.email)

    def _refresh_backup_quota(self, email: str, *, automatic: bool = False) -> None:
        self._backup_due[email] = monotonic() + BACKUP_REFRESH_SECONDS

        async def read() -> None:
            await refresh_saved_quota(find_cli(), email)

        def finished(success: bool, message: str) -> None:
            self._remember_quota_error(email, success, message)

        if not automatic:
            self._quota_message(email, tr("Refreshing Antigravity quota…"))
        self._run_rotation_action(
            read(),
            lambda _: tr("Quota refreshed for {account}.", account=email),
            finished,
            quiet=automatic,
            quota_email=email,
            background_quota="saved" if automatic else None,
        )

    def _refresh_live_quota(
        self, *, automatic: bool = False, expected_email: str | None = None
    ) -> None:
        if self._rotation_busy or sys.platform != "win32":
            return
        group = self.model_group.currentData()
        active_email = self._active_email

        async def read() -> QuotaRefresh:
            return await refresh_quota(find_cli(), group, expected_email=expected_email)

        def observed(result: QuotaRefresh) -> str:
            message = self._active_message(result.email, "Quota refreshed for {account}.")
            self._quota_errors.pop(result.email, None)
            if automatic and result.remaining is False and self.auto_switch.isChecked():
                QTimer.singleShot(0, self, lambda: self._try_auto_switch(result.email, group))
            return message

        def finished(success: bool, message: str) -> None:
            if active_email is not None:
                self._remember_quota_error(active_email, success, message)

        if expected_email is not None:
            self._quota_message(expected_email, tr("Refreshing Antigravity quota…"))
        self._run_rotation_action(
            read(),
            observed,
            finished,
            quiet=automatic,
            quota_email=expected_email,
            background_quota="active" if automatic else None,
        )

    def _remember_quota_error(self, email: str, success: bool, message: str) -> None:
        if success:
            self._quota_errors.pop(email, None)
        else:
            self._quota_errors[email] = message
            if self._quota_feedback is not None and self._quota_feedback[0] == email:
                self._quota_feedback = None
        self._update_quota_status(self._select_profile())

    def _quota_message(self, email: str, message: str) -> None:
        self._quota_feedback = (email, message)
        self._show_quota_feedback(self._select_profile(), prefer_message=True)

    def _show_quota_feedback(
        self, profile: AntigravityProfile | None, *, prefer_message: bool = False
    ) -> None:
        text = ""
        if profile is not None:
            error = self._quota_errors.get(profile.email, "")
            manual = self._quota_feedback
            message = manual[1] if manual is not None and manual[0] == profile.email else ""
            text = (message or error) if prefer_message else (error or message)
        self.quota_feedback.setText(text)
        self.quota_feedback.setVisible(bool(text))

    def _try_auto_switch(self, email: str, group: str) -> None:
        if (
            self._monitoring_enabled
            and not self.rotation_busy
            and self.auto_switch.isChecked()
            and group == self.model_group.currentData()
            and email == self._active_email
        ):
            desktop = antigravity_executable()
            ide = antigravity_ide.executable()
            if ide and antigravity_app.processes(ide):
                return  # A running editor requires an interrupted turn, not a passive quota poll.
            if desktop is None or not antigravity_app.processes(desktop):
                self._check_rotation()

    def _poll_interrupted_turn(self) -> None:
        email = self._active_email
        if (
            self._checking_interruption
            or monotonic() < self._next_interruption
            or self.rotation_busy
            or not email
            or not self._monitoring_enabled
            or not self.auto_switch.isChecked()
        ):
            return
        self._checking_interruption = True

        def observed(turn) -> None:
            self._checking_interruption = False
            if turn is not None and self._monitoring_enabled and self.auto_switch.isChecked():
                self._resume_desktop(email)

        def failed(exc: Exception) -> None:
            self._checking_interruption = False
            self._rotation_message(tr(str(exc)))

        self.runner.submit(
            pending_turn("antigravity", email, include_ide=self.manage_ide.isChecked()),
            observed,
            failed,
        )

    def _resume_desktop(self, email: str) -> None:
        desktop = antigravity_executable()
        options = self._ide_options()
        if (desktop is None and not options) or self.rotation_busy or email != self._active_email:
            return

        async def resume() -> Rotation:
            return await continue_desktop(find_cli(), desktop, email, **options)

        def observed(result: Rotation) -> str:
            if result.continued:
                message = "Continued the same Antigravity conversation with {account}."
            elif result.switched:
                message = (
                    "Switched to {account}. Check the Antigravity conversation before retrying."
                )
            else:
                message = "Quota refreshed for {account}."
            return self._active_message(result.email, message)

        self._rotation_message(tr("Checking Antigravity quota…"))

        def completed(success: bool, _message: str) -> None:
            if not success:
                self._next_interruption = monotonic() + 30

        self._run_rotation_action(resume(), observed, completed)

    def _rotation_message(self, message: str) -> None:
        self.rotation_feedback.setText(message)
        self.rotation_feedback.show()

    def _open_logs(self) -> None:
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(paths.logs_dir))):
            self._rotation_message(tr("Could not open the QuotaCrew log folder."))

    @Slot(str)
    def _show_switch_progress(self, message: str) -> None:
        if self._manual_switch is not None:
            self._rotation_message(tr(message))

    def _active_message(self, email: str, message: str) -> str:
        self._active_email = email
        return tr(message, account=email)

    def _run_rotation_action(
        self,
        coroutine,
        on_result,
        on_finished: Callable[[bool, str], None] | None = None,
        *,
        quiet: bool = False,
        quota_email: str | None = None,
        background_quota: str | None = None,
    ) -> None:
        if self._rotation_busy:
            coroutine.close()
            return
        self._rotation_busy = True
        self._background_quota = background_quota
        self.capture.setEnabled(False)
        self.manage_ide.setEnabled(False)
        self.check_switch.setEnabled(False)
        self._enable_account_actions(self._select_profile())
        self._enable_quota_refresh(self._select_profile())

        def finish(success: bool, message: str) -> None:
            self._rotation_busy = False
            self._background_quota = None
            if on_finished is not None:
                on_finished(success, message)
            self.capture.setEnabled(True)
            self.manage_ide.setEnabled(
                antigravity_ide.executable() is not None or self.manage_ide.isChecked()
            )
            self.check_switch.setEnabled(True)
            self._enable_account_actions(self._select_profile())
            self._enable_quota_refresh(self._select_profile())
            if not quiet:
                if quota_email is not None:
                    self._quota_message(quota_email, message)
                else:
                    self._rotation_message(message)
            if background_quota and self._manual_switch is not None:
                self._start_manual_switch()
            else:
                self._changed(None)

        try:
            self.runner.submit(
                coroutine,
                lambda result: finish(True, on_result(result)),
                lambda exc: finish(False, tr(str(exc))),
            )
        except RuntimeError as exc:
            finish(False, tr(str(exc)))

    def _capture_signin(self) -> None:
        self._run_rotation_action(
            capture_signin(),
            lambda email: self._active_message(email, "Sign-in saved for {account}."),
        )

    def _add_account(self) -> None:
        if sys.platform != "win32":
            self._edit()
            return
        dialog, root = self._dialog(
            tr("Add Antigravity account"),
            tr(
                "Sign in with Google in Antigravity, then return here to save the account. "
                "If Antigravity is already signed in to another account, use Settings → Account to sign out first."
            ),
        )
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        status = _text("")
        status.hide()
        root.addWidget(status)
        actions = QHBoxLayout()
        root.addLayout(actions)

        manual = QPushButton(tr("Add email only"))
        actions.addWidget(manual)
        actions.addStretch()
        reopen = QPushButton(tr("Open Antigravity"))
        reopen.clicked.connect(lambda: self._open_client(dialog))
        actions.addWidget(reopen)
        save = QPushButton(tr("Save signed-in account"))
        save.setObjectName("Primary")
        actions.addWidget(save)

        def add_email_only() -> None:
            dialog.close()
            self._edit()

        def saved(success: bool, message: str) -> None:
            if dialog not in self._dialogs:
                return
            if success:
                dialog.accept()
                return
            save.setEnabled(True)
            status.setText(message)
            status.show()

        def save_account() -> None:
            if self._rotation_busy:
                status.setText(tr("Antigravity is busy. Try again in a moment."))
                status.show()
                return
            save.setEnabled(False)
            status.setText(tr("Reading the current Antigravity sign-in…"))
            status.show()
            self._run_rotation_action(
                capture_signin(),
                lambda email: self._active_message(email, "Sign-in saved for {account}."),
                saved,
            )

        manual.clicked.connect(add_email_only)
        save.clicked.connect(save_account)
        dialog.show()

    def _check_rotation(self) -> None:
        if self._rotation_busy or sys.platform != "win32":
            return
        group = self.model_group.currentData()

        options = self._ide_options()

        async def check() -> Rotation:
            return await rotate(find_cli(), group, antigravity_executable(), **options)

        self._rotation_message(tr("Checking Antigravity quota…"))
        self._run_rotation_action(
            check(),
            lambda result: self._active_message(
                result.email,
                "Switched to {account}." if result.switched else "{account} has quota remaining.",
            ),
        )

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._next_status = 0.0
        self._refresh_clients()
        self.timer.start()

    def hideEvent(self, event) -> None:
        self.timer.stop()
        super().hideEvent(event)

    def refresh(self) -> None:
        if self.isVisible():
            self._refresh_clients()
        if not self._busy:
            self._busy = True
            self.runner.submit(self.store.list(), self._loaded, self._failed)

    def _changed(self, _result: None) -> None:
        if self._busy:
            self._reload_pending = True
        else:
            self.refresh()

    def _loaded(self, profiles: list[AntigravityProfile]) -> None:
        self._busy = False
        if self._reload_pending:
            self._reload_pending = False
            self.refresh()
            return
        self.feedback.hide()
        self._profiles = profiles
        for email in self._backup_due.keys() - {
            profile.email for profile in profiles if profile.has_signin
        }:
            self._backup_due.pop(email, None)
        for email in self._quota_errors.keys() - {profile.email for profile in profiles}:
            self._quota_errors.pop(email, None)
        self._sync_quota_timer()
        can_rotate = sys.platform == "win32" and sum(p.has_signin for p in profiles) >= 2
        self.auto_switch.setEnabled(can_rotate)
        self.auto_switch.setToolTip(
            "" if can_rotate else tr("Save at least two sign-ins to enable automatic switching.")
        )
        if not can_rotate:
            self.auto_switch.setChecked(False)
        elif self._hook_executable is not None:
            with QSignalBlocker(self.auto_switch):
                self.auto_switch.setChecked(hook_enabled(self._hook_executable))
        self._sync_interruption_timer()
        self._show_accounts()

    def _failed(self, error: Exception) -> None:
        self._busy = False
        self._display_error(error)
        if self._reload_pending:
            self._reload_pending = False
            self.refresh()

    def _display_error(self, error: Exception) -> None:
        self.feedback.setText(tr(str(error)))
        self.feedback.show()

    def _select_profile(self) -> AntigravityProfile | None:
        item = self.accounts.item(self.accounts.currentRow(), 0)
        return next(
            (
                profile
                for profile in self._profiles
                if item is not None and item.data(Qt.ItemDataRole.UserRole) == profile.email
            ),
            None,
        )

    def _show_accounts(self) -> None:
        selected = self.accounts.item(self.accounts.currentRow(), 0)
        selected_email = selected.data(Qt.ItemDataRole.UserRole) if selected is not None else None
        query = self.search.text().strip().casefold()
        accounts = [
            profile
            for profile in self._profiles
            if query in profile.email.casefold() or query in profile.alias.casefold()
        ]
        self.accounts.empty.set_content(
            tr("No matching accounts") if self._profiles else tr("No Antigravity accounts saved"),
            tr("Try a different search.")
            if self._profiles
            else tr("Add a Google account to track its quota here."),
        )
        color = self.palette().color(QPalette.ColorRole.Text).name()
        display = tuple(
            (
                profile.email,
                profile.alias,
                profile.display_plan,
                profile.plan is not None,
                color if profile.preferred else None,
                self._sign_in_status(profile),
                self._observation(profile),
            )
            for profile in accounts
        )
        if self._shown_accounts == display:
            self._show_selected()
            return
        self._shown_accounts = display
        index = 0
        with QSignalBlocker(self.accounts):
            self.accounts.setRowCount(len(accounts))
            for row, (email, alias, plan, manual_plan, star, sign_in, updated) in enumerate(
                display
            ):
                item = self._row(
                    self.accounts,
                    row,
                    (
                        alias,
                        email,
                        "" if plan else tr("Unknown plan"),
                        sign_in,
                        updated,
                    ),
                )
                item.setData(Qt.ItemDataRole.UserRole, email)
                if star is not None:
                    item.setIcon(make_icon("star-filled", star, 14))
                    item.setData(Qt.ItemDataRole.AccessibleDescriptionRole, tr("Preferred account"))
                if plan and (plan_item := self.accounts.item(row, 2)) is not None:
                    title = ANTIGRAVITY_PLANS[plan]
                    source = tr(
                        "Plan selected in QuotaCrew."
                        if manual_plan
                        else "Plan reported by Antigravity CLI."
                    )
                    plan_item.setToolTip(source)
                    plan_item.setData(Qt.ItemDataRole.AccessibleTextRole, title)
                    plan_item.setData(Qt.ItemDataRole.AccessibleDescriptionRole, source)
                    badge = label(title, "PlanBadge")
                    badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
                    badge.setToolTip(f"{title}\n{source}")
                    badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                    host = QWidget()
                    host.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                    badge_layout = QHBoxLayout(host)
                    badge_layout.setContentsMargins(8, 0, 8, 0)
                    badge.setFixedHeight(22)
                    badge_layout.addWidget(badge, alignment=Qt.AlignmentFlag.AlignVCenter)
                    badge_layout.addStretch()
                    self.accounts.setCellWidget(row, 2, host)
                else:
                    self.accounts.removeCellWidget(row, 2)
                if selected_email == email:
                    index = row
            if accounts:
                self.accounts.selectRow(index)
        self._show_selected()

    def _sign_in_status(self, profile: AntigravityProfile) -> str:
        if profile.email == self._active_email:
            return tr("Active · Saved") if profile.has_signin else tr("Active")
        return tr("Saved") if profile.has_signin else tr("Unsaved")

    @staticmethod
    def _row(table, row: int, values: tuple[str, ...]) -> QTableWidgetItem:
        items = [QTableWidgetItem(value) for value in values]
        for column, item in enumerate(items):
            item.setToolTip(item.text())
            table.setItem(row, column, item)
        return items[0]

    @staticmethod
    def _observation(profile: AntigravityProfile) -> str:
        if profile.observed_at is None:
            return tr("Never received")
        observed = datetime.fromtimestamp(profile.observed_at, UTC)
        stamp = format_timestamp(observed, year=False)
        if (datetime.now(UTC) - observed).total_seconds() >= FRESH_SECONDS:
            return tr("Stale · {time}", time=stamp)
        return stamp

    def _show_selected(self) -> None:
        profile = self._select_profile()
        self._enable_account_actions(profile)
        self.pin.setText(
            tr("Clear preferred" if profile and profile.preferred else "Set preferred")
        )
        buckets = profile.quota if profile else ()
        self.quota_title.setText(
            tr("Model quotas for {account}", account=profile.alias)
            if profile
            else tr("Model quotas")
        )
        self._update_quota_status(profile)
        self._enable_quota_refresh(profile)
        self._show_quota_rows(buckets)

    def _enable_account_actions(self, profile: AntigravityProfile | None) -> None:
        selected = profile is not None and not self._rotation_busy
        active = profile is not None and profile.email == self._active_email
        saved_switch = profile is not None and profile.has_signin and sys.platform == "win32"
        for button in (self.pin, self.edit, self.remove):
            button.setEnabled(selected)
        if self._manual_switch is not None:
            title = "Waiting for quota…" if self._background_quota else "Switching…"
        elif active:
            title = "Active"
        else:
            title = "Switch now" if saved_switch else "Switch manually"
        self.switch.setText(tr(title))
        self.switch.setEnabled(
            not active
            and not self._confirming_switch
            and self._manual_switch is None
            and (selected or (saved_switch and self._background_quota is not None))
        )
        self.switch.setToolTip(
            tr("{account} is already signed in.", account=profile.alias)
            if active and profile
            else ""
        )
        self.add.setEnabled(not self._rotation_busy)

    def _enable_quota_refresh(self, profile: AntigravityProfile | None) -> None:
        can_refresh = profile is not None and (
            profile.has_signin or profile.email == self._active_email
        )
        self.reload_quota.setEnabled(
            sys.platform != "win32" or (not self._rotation_busy and can_refresh)
        )
        if sys.platform != "win32":
            message = tr("Last recorded quota")
        elif self._rotation_busy:
            message = tr("Antigravity is busy. Try again in a moment.")
        elif profile is None:
            message = tr("Select an Antigravity account.")
        elif not can_refresh:
            message = tr("Save this account's sign-in to refresh its quota.")
        else:
            message = tr("Read fresh quota for the selected account.")
        self.reload_quota.setToolTip(message)

    def _update_quota_status(self, profile: AntigravityProfile | None) -> None:
        self._show_quota_feedback(profile)
        if profile is None:
            self.quota_status.hide()
            return
        active = profile.email == self._active_email
        backup = sys.platform == "win32" and profile.has_signin and not active
        error = self._quota_errors.get(profile.email)
        if error:
            cadence = tr("Last refresh failed")
        elif active and self._monitoring_enabled:
            cadence = tr(
                "Auto-refresh every {seconds}s", seconds=self.quota_timer.interval() // 1000
            )
        elif backup and self._monitoring_enabled:
            cadence = tr("Auto-refresh every {minutes} min", minutes=BACKUP_REFRESH_SECONDS // 60)
        elif active or backup:
            cadence = tr("Auto-refresh paused")
        else:
            cadence = tr("Last recorded quota")
        self.quota_status.setText(
            tr("{status} · Updated {time}", status=cadence, time=self._observation(profile))
            if profile.observed_at is not None
            else cadence
        )
        self.quota_status.setToolTip(error or "")
        self.quota_status.show()

    def _show_quota_rows(self, buckets: tuple[QuotaBucket, ...]) -> None:
        def order(bucket: QuotaBucket) -> tuple[int, str, int, str]:
            group, _, window = bucket.name.partition("-")
            return (
                QUOTA_ORDER.get(group, len(QUOTA_ORDER)),
                group,
                0 if window == "5h" else 1,
                window,
            )

        now = datetime.now(UTC)

        def reset_label(bucket: QuotaBucket) -> str:
            if bucket.disabled or bucket.reset is None or bucket.reset.year <= 1970:
                return "—"
            if bucket.reset <= now:
                return tr("Awaiting refresh")
            return format_timestamp(bucket.reset, year=False)

        rows = tuple((bucket, reset_label(bucket)) for bucket in sorted(buckets, key=order))
        if rows == self._shown_quotas:
            return
        self._shown_quotas = rows
        self.quotas.setRowCount(0)
        self.quotas.setRowCount(len(rows))
        for row, (bucket, reset) in enumerate(rows):
            group, _, window = bucket.name.partition("-")
            title = tr(QUOTA_GROUPS[group]) if group in QUOTA_GROUPS else bucket.name
            window_label = tr(QUOTA_WINDOWS[window]) if window in QUOTA_WINDOWS else "—"
            self._row(self.quotas, row, (title, window_label, "", reset))
            if reset == "—" and (reset_item := self.quotas.item(row, 3)) is not None:
                reset_item.setToolTip(tr("Antigravity has not reported a reset time."))
            meter = QWidget()
            layout = QHBoxLayout(meter)
            layout.setContentsMargins(8, 0, 8, 0)
            if bucket.disabled:
                remaining = tr("Unavailable")
            elif bucket.fraction is not None:
                fraction = bucket.fraction
                percent = (
                    0 if fraction == 0 else 100 if fraction == 1 else min(99, round(fraction * 100))
                )
                remaining = (
                    tr("<1%") if fraction > 0 and percent == 0 else tr("{value}%", value=percent)
                )
                bar = QProgressBar()
                bar.setObjectName("AntigravityQuotaMeter")
                bar.setProperty("low", fraction <= 0.1)
                bar.setRange(0, 1000)
                bar.setValue(round(fraction * 1000))
                bar.setTextVisible(False)
                bar.setFixedHeight(10)
                bar.setAccessibleName(
                    tr("{model} {window} quota left", model=title, window=window_label)
                )
                layout.addWidget(bar, 1)
            else:
                remaining = f"{bucket.amount:,}" if bucket.amount is not None else "—"
            value = _text(remaining, "FieldTitle")
            if bucket.fraction is not None and not bucket.disabled:
                value.setMinimumWidth(value.fontMetrics().horizontalAdvance("100%"))
                value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            layout.addWidget(value)
            meter.setToolTip(remaining)
            self.quotas.setCellWidget(row, 2, meter)

    def _edit(self, profile: AntigravityProfile | None = None) -> None:
        dialog = ProfileDialog(self, profile)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.runner.submit(
                self.store.save(
                    dialog.email.text(),
                    dialog.alias.text(),
                    existing=profile is not None,
                    plan=dialog.plan.currentData(),
                ),
                self._changed,
                self._display_error,
            )
        dialog.deleteLater()

    def _edit_selected(self) -> None:
        if profile := self._select_profile():
            self._edit(profile)

    def _toggle_preferred(self) -> None:
        if profile := self._select_profile():
            self.runner.submit(
                self.store.toggle_preferred(profile.email), self._changed, self._display_error
            )

    def _remove_selected(self) -> None:
        if (profile := self._select_profile()) and QMessageBox.question(
            self,
            tr("Remove account"),
            tr("Remove this saved account and its quota snapshot from QuotaCrew?"),
        ) == QMessageBox.StandardButton.Yes:
            self.runner.submit(self.store.remove(profile.email), self._changed, self._display_error)

    def _dialog(self, title: str, description: str) -> tuple[QDialog, QVBoxLayout]:
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        dialog.setMinimumWidth(460)
        root = QVBoxLayout(dialog)
        root.setContentsMargins(24, 24, 24, 24)
        root.setSpacing(16)
        root.addWidget(_text(title, "H2"))
        root.addWidget(_text(description))
        self._dialogs.add(dialog)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.finished.connect(lambda _: self._dialogs.discard(dialog))
        return dialog, root

    def _show_switch(self) -> None:
        if not (profile := self._select_profile()):
            return
        if profile.has_signin and sys.platform == "win32":
            self._switch_selected_signin(profile)
            return
        dialog, root = self._dialog(
            tr("Switch Antigravity account"),
            tr(
                "In Antigravity, open Settings → Account, sign out if needed, then sign in with Google and choose the address below. For the CLI, type /logout and reopen agy to sign in."
            ),
        )
        target = QLineEdit(profile.email)
        target.setReadOnly(True)
        target.setAccessibleName(tr("Google account email"))
        root.addWidget(target)
        actions = QHBoxLayout()
        copy = QPushButton(tr("Copy email"))
        copy.clicked.connect(lambda: QApplication.clipboard().setText(profile.email))
        actions.addWidget(copy)
        help_button = QPushButton(tr("Sign-in help"))
        help_button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(AUTH_GUIDE)))
        actions.addWidget(help_button)
        actions.addStretch()
        open_app = QPushButton(tr("Open Antigravity"))
        open_app.setObjectName("Primary")
        open_app.clicked.connect(lambda: self._open_client(dialog))
        actions.addWidget(open_app)
        root.addLayout(actions)
        dialog.show()

    def _switch_selected_signin(self, profile: AntigravityProfile) -> None:
        if (
            self._confirming_switch
            or self._manual_switch is not None
            or (self._rotation_busy and not self._background_quota)
        ):
            return
        self._confirming_switch = True
        try:
            answer = QMessageBox.question(
                self,
                tr("Switch Antigravity account"),
                tr(
                    "Switch to {account}? Managed apps may restart. Finish running work first.",
                    account=profile.email,
                ),
            )
        finally:
            self._confirming_switch = False
        if answer != QMessageBox.StandardButton.Yes:
            self._enable_account_actions(self._select_profile())
            return
        self._manual_switch = (profile.email, self.model_group.currentData(), monotonic())
        if self._background_quota:
            log.info(
                "Antigravity manual switch queued behind %s quota refresh", self._background_quota
            )
            self._enable_account_actions(self._select_profile())
            self._rotation_message(tr("Switch requested. Waiting for the current quota check…"))
        else:
            self._start_manual_switch()

    def _start_manual_switch(self) -> None:
        if self._manual_switch is None:
            return
        email, group, requested = self._manual_switch
        log.info(
            "Antigravity manual switch dispatched wait_ms=%.0f", (monotonic() - requested) * 1000
        )

        options = self._ide_options()

        async def activate() -> Rotation:
            return await switch_saved(
                find_cli(),
                group,
                email,
                antigravity_executable(),
                progress=self._switch_progress.emit,
                **options,
            )

        def observed(result: Rotation) -> str:
            if result.reopen_failed:
                message = "Switched to {account}. Open Antigravity App from the Start menu."
            elif result.switched:
                message = "Switched to {account}."
            else:
                message = "{account} is already signed in."
            return self._active_message(result.email, message)

        def finished(success: bool, _message: str) -> None:
            self._manual_switch = None
            log.info("Antigravity manual switch finished success=%s", success)

        self._rotation_message(tr("Switching Antigravity sign-in…"))
        self._run_rotation_action(activate(), observed, finished)

    def _open_client(self, dialog: QWidget, *, ide: bool = False) -> None:
        path = antigravity_ide.executable() if ide else antigravity_executable()
        if path is None and not ide:
            path = antigravity_ide.executable()
        try:
            if path is not None:
                if sys.platform == "win32":
                    launch_from_explorer(path, [])
                else:
                    executable, args = (
                        ("open", [str(path)]) if path.suffix == ".app" else (str(path), [])
                    )
                    if not QProcess.startDetached(executable, args)[0]:
                        raise OSError("Antigravity did not open.")
                return
        except Exception:
            QMessageBox.warning(
                dialog,
                "Antigravity",
                tr("Could not open Antigravity. Open it from your application menu."),
            )
            return
        QDesktopServices.openUrl(QUrl(DOWNLOADS))

    def show_setup(self) -> None:
        command = statusline_setup()
        dialog, root = self._dialog(
            tr("Connect Antigravity CLI"),
            tr(
                "Paste this command at the agy prompt, then run /usage. Save any existing custom status line before replacing it. To restore the default, run /statusline reset."
            ),
        )
        if command:
            field = QLineEdit(command)
            field.setReadOnly(True)
            field.setAccessibleName(tr("CLI setup command"))
            root.addWidget(field)
            copy = QPushButton(tr("Copy command"))
            copy.clicked.connect(lambda: QApplication.clipboard().setText(command))
            root.addWidget(copy)
            root.addWidget(
                _text(tr("The plan appears for the signed-in account when the CLI reports it."))
            )
        else:
            root.addWidget(
                _text(
                    tr(
                        "The QuotaCrew CLI was not found at a usable path. Install the Windows Setup package or put cx on PATH."
                    )
                )
            )
        help_button = QPushButton(tr("Status line help"))
        help_button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(SETUP_GUIDE)))
        root.addWidget(help_button)
        dialog.show()
