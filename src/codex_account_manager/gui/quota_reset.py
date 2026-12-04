"""Explicit, asynchronous quota reset with safe retries after uncertain delivery."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QVBoxLayout, QWidget

from codex_account_manager.accounts.service import AccountService
from codex_account_manager.domain.models import ProfileHealth
from codex_account_manager.gui.async_runner import AsyncRunner
from codex_account_manager.gui.i18n import error_message, tr


class QuotaResetDialog(QDialog):
    def __init__(
        self, parent: QWidget, health: ProfileHealth, runner: AsyncRunner, accounts: AccountService
    ):
        super().__init__(parent)
        self.setWindowTitle(tr("Reset quota"))
        self.setMinimumWidth(400)
        self.resize(480, 260)
        self._health = health
        self._runner = runner
        self._accounts = accounts
        self._busy = False
        self._completed = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 28, 28, 24)
        layout.setSpacing(16)
        title = QLabel(health.alias)
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setObjectName("H2")
        layout.addWidget(title)
        description = QLabel(
            tr(
                "Use one reset credit for {alias}? This cannot be undone. Codex selects the next available credit.",
                alias=health.alias,
            )
        )
        description.setTextFormat(Qt.TextFormat.PlainText)
        description.setWordWrap(True)
        layout.addWidget(description)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        self.status.setAccessibleName(tr("Quota reset status"))
        layout.addWidget(self.status, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.reset_button = buttons.addButton(
            tr("Reset quota"), QDialogButtonBox.ButtonRole.ActionRole
        )
        self.reset_button.setObjectName("Primary")
        self.reset_button.setAutoDefault(False)
        self.reset_button.setEnabled(
            bool(
                health.reset_credits
                and health.reset_credits.available_count > 0
                and health.account_match is True
                and health.auth_present
                and not health.stale
                and not health.reauth_required
            )
        )
        self.reset_button.clicked.connect(self._reset)
        self.close_button = buttons.button(QDialogButtonBox.StandardButton.Close)
        self.close_button.setText(tr("Close"))
        self.close_button.setDefault(True)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def reject(self) -> None:
        if not self._busy:
            super().reject()

    def _reset(self) -> None:
        if self._busy or self._completed or not self.reset_button.isEnabled():
            return
        self._busy = True
        self.reset_button.setEnabled(False)
        self.close_button.setEnabled(False)
        self.status.setText(tr("Resetting quota…"))
        self._runner.submit(
            self._accounts.reset_quota(self._health.profile_id), self._done, self._failed
        )

    def _done(self, result: tuple[str, bool]) -> None:
        self._busy = False
        self._completed = True
        outcome, refreshed = result
        messages = {
            "reset": tr("Quota reset completed."),
            "alreadyRedeemed": tr("This reset request already completed."),
            "nothingToReset": tr("No usage limits are eligible for reset. No credit was used."),
            "noCredit": tr("This account has no reset credits available."),
        }
        text = messages[outcome]
        if not refreshed:
            text += " " + tr(
                "Could not refresh usage. Refresh the account to see its latest quota."
            )
        self.status.setText(text)
        self.close_button.setEnabled(True)
        self.close_button.setFocus()

    def _failed(self, error: Exception) -> None:
        self._busy = False
        self.status.setText(error_message(str(error)))
        self.reset_button.setText(tr("Retry same request"))
        self.reset_button.setEnabled(True)
        self.close_button.setEnabled(True)
