"""Saved accounts and sign-in controls."""

from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QFileDialog,
    QMenu,
    QMessageBox,
    QPushButton,
    QToolButton,
)

from codex_account_manager.accounts.service import AccountService
from codex_account_manager.continuity.policy import SwitchPolicy
from codex_account_manager.core.errors import (
    AccountAlreadyBoundError,
    OperationBusyError,
    SignInRequiredError,
)
from codex_account_manager.domain.models import Profile, ProfileHealth
from codex_account_manager.gui.account_table import (
    AccountControls,
    AccountTable,
    account_sort_key,
    display_health,
)
from codex_account_manager.gui.async_runner import AsyncRunner
from codex_account_manager.gui.design import DARK, set_button_icon
from codex_account_manager.gui.dialogs import prompt_text
from codex_account_manager.gui.i18n import error_message, tr
from codex_account_manager.gui.view_base import (
    BaseView,
    EmptyState,
    page_panel,
    view_header,
)
from codex_account_manager.gui.widgets import label
from codex_account_manager.storage.repositories import PREFERRED_PROFILE_KEY, SettingsRepository


class AccountsView(BaseView):
    auto_switch_changed = Signal(str, bool)
    auto_switch_pending = Signal(str, object)
    preferred_profile_changed = Signal(object)

    def __init__(self, runner: AsyncRunner, accounts: AccountService, palette=DARK):
        super().__init__(palette)
        self.runner = runner
        self.accounts = accounts
        self._login_busy = False
        self._sign_in_email: str | None = None
        self._busy = False
        self._loaded = False
        self._menu_buttons: list[QToolButton] = []
        self._profiles: list[Profile | ProfileHealth] = []
        self._sort_mode = "name"
        self._reveal_profile_id: str | None = None
        self._preferred_profile_id: str | None = None
        self._preference_loaded = False
        self._preference_busy = False

        add = QPushButton(tr(" Add profile"))
        add.setObjectName("Primary")
        set_button_icon(add, "accounts", palette.on_primary)
        add.clicked.connect(self._choose_add_method)
        self.add_button = add
        self._root.addWidget(
            view_header(
                tr("Accounts"),
                tr("Sign in through Codex or import an existing auth.json file."),
                add,
            )
        )
        panel, panel_layout = page_panel()
        panel.setObjectName("AccountsPanel")
        self._root.addWidget(panel, 1)

        self.guide = EmptyState(
            tr("Bring your first account"),
            tr("Sign in through Codex or import an existing auth.json file."),
            tr("Add a profile"),
            self._choose_add_method,
        )
        self.guide.hide()
        panel_layout.addWidget(self.guide)
        self.controls = AccountControls(palette)
        self.filters_host = self.controls
        self.search = self.controls.search
        self.status_filter = self.controls.account_filter
        self.sort_order = self.controls.sort_order
        self.sort_order.setCurrentIndex(self.sort_order.findData(self._sort_mode))
        self.email_toggle = self.controls.email_toggle
        self.email_toggle.toggled.connect(self._refresh_sign_in_email)
        self.summary = self.controls.summary
        self.controls.changed.connect(self._sort_changed)
        panel_layout.addWidget(self.controls)
        self.controls.hide()
        self.table = AccountTable(palette, show_preference=True)
        self.table.auto_switch_requested.connect(self.set_auto_switch_enabled)
        self.table.preference_requested.connect(self._toggle_preference)
        self.table.sort_requested.connect(self._sort_column)
        self.table.set_sort(self._sort_mode)
        panel_layout.addWidget(self.table, 1)
        self.operation_status = label(tr("Loading saved accounts…"), "Accent")
        self.operation_status.setTextFormat(Qt.TextFormat.PlainText)
        self.operation_status.setWordWrap(True)
        panel_layout.addWidget(self.operation_status)

    def refresh(self) -> None:
        self.load_preferred_profile()
        if self._busy:
            return
        self._busy = True
        self.set_loading("accounts", True)
        if not self._loaded:
            self.operation_status.setText(tr("Loading saved accounts…"))
            self.operation_status.show()
        self.runner.submit(self.accounts.all_health(), self._render, self._load_failed)

    def load_preferred_profile(self) -> None:
        if self._preference_loaded or self._preference_busy:
            return
        self._preference_busy = True
        self.runner.submit(
            SettingsRepository().get(PREFERRED_PROFILE_KEY),
            self._apply_preferred_profile,
            self._preference_failed,
        )

    def _apply_preferred_profile(self, profile_id: str | None) -> None:
        self._preference_loaded = True
        self._preference_busy = False
        self._preferred_profile_id = profile_id or None
        self.table.set_preference(self._preferred_profile_id, enabled=True)
        self.preferred_profile_changed.emit(self._preferred_profile_id)

    def _preference_failed(self, error: Exception) -> None:
        self._preference_busy = False
        self.table.set_preference(self._preferred_profile_id, enabled=self._preference_loaded)
        QMessageBox.warning(self, tr("Operation failed"), error_message(str(error)))

    def _toggle_preference(self, profile_id: str) -> None:
        if not self._preference_loaded or self._preference_busy:
            return
        preferred = None if profile_id == self._preferred_profile_id else profile_id
        self._preference_busy = True
        self.table.set_preference(self._preferred_profile_id, enabled=False)
        self.runner.submit(
            SettingsRepository().set(PREFERRED_PROFILE_KEY, preferred or ""),
            lambda _: self._apply_preferred_profile(preferred),
            self._preference_failed,
        )

    def _load_failed(self, error: Exception) -> None:
        self._busy = False
        self.set_loading("accounts", False)
        if isinstance(error, OperationBusyError):
            if not self._login_busy:
                self.operation_status.setText(
                    tr("Account operation in progress. Refresh will retry automatically.")
                )
                self.operation_status.show()
            QTimer.singleShot(2000, self, self.refresh)
            return
        self.operation_status.setText(tr("Could not load accounts: {error}", error=error))
        self.operation_status.show()

    def _render(self, profiles: list[Profile | ProfileHealth]) -> None:
        self._busy = False
        self.set_loading("accounts", False)
        self._loaded = True
        self._profiles = list(profiles)
        if not self._login_busy:
            self.operation_status.clear()
        self.operation_status.setVisible(bool(self.operation_status.text()))
        self.guide.setVisible(not profiles)
        self.filters_host.setVisible(bool(profiles))
        self.table.setVisible(bool(profiles))
        self.controls.set_summary([display_health(profile) for profile in profiles])
        self._filter()
        if self._reveal_profile_id:
            for profile in profiles:
                profile_id = (
                    profile.profile_id if isinstance(profile, ProfileHealth) else profile.id
                )
                if profile_id == self._reveal_profile_id and profile.alias in self.table.rows:
                    row = self.table.rows[profile.alias]
                    self.table.scroll_area.ensureWidgetVisible(row)
                    row._switch_btn.setFocus(Qt.FocusReason.OtherFocusReason)
                    self._reveal_profile_id = None
                    break

    def _sort_column(self, modes: tuple[str, str]) -> None:
        self._sort_mode = modes[1] if self._sort_mode == modes[0] else modes[0]
        self.sort_order.setCurrentIndex(self.sort_order.findData(self._sort_mode))

    def _sort_changed(self) -> None:
        self._sort_mode = self.sort_order.currentData()
        self._filter()

    def _filter(self, *_args) -> None:
        self.table.palette_ = self.palette_
        query = self.search.text().casefold().strip()
        mode = self.status_filter.currentData()
        profiles = [
            display_health(profile)
            for profile in self._profiles
            if (
                query in profile.alias.casefold()
                or (
                    isinstance(profile, ProfileHealth)
                    and not self.email_toggle.isChecked()
                    and query in (profile.display_email or "").casefold()
                )
            )
            and (
                mode == "all"
                or (
                    mode == "ready"
                    and isinstance(profile, ProfileHealth)
                    and SwitchPolicy._is_available(profile)
                )
                or (
                    mode == "credits"
                    and isinstance(profile, ProfileHealth)
                    and profile.reset_credits is not None
                    and profile.reset_credits.available_count > 0
                )
                or (
                    mode == "attention"
                    and (
                        not isinstance(profile, ProfileHealth)
                        or not SwitchPolicy._is_available(profile)
                    )
                )
            )
        ]
        self.controls.set_filter_result(len(profiles), len(self._profiles))
        ordered = sorted(
            profiles,
            key=lambda profile: account_sort_key(profile, self._sort_mode, time.time()),
            reverse=self._sort_mode in {"name_desc", "status_desc"},
        )
        self.table.set_sort(self._sort_mode)
        if self._profiles and not ordered:
            self.table.show_state(
                EmptyState(tr("No matching profiles"), tr("Try another name or account filter."))
            )
            self._menu_buttons.clear()
            return
        self.table.set_profiles(
            ordered,
            email_visible=not self.email_toggle.isChecked(),
            menu_factory=self._profile_menu,
        )
        self._menu_buttons = [row._switch_btn for row in self.table.rows.values()]
        self._set_actions_enabled(not self._login_busy)

    def _profile_menu(self, profile: ProfileHealth, button: QToolButton) -> QMenu:
        menu = QMenu(button)
        alias = profile.alias
        for title, handler in (
            ("Sign in", self._login),
            ("Rename", self._rename),
            ("Bind account", self._bind),
            ("Remove", self._remove),
        ):
            if title == "Remove":
                menu.addSeparator()
            action = menu.addAction(tr(title))
            action.triggered.connect(
                lambda _checked=False, account=alias, command=handler: command(account)
            )
        return menu

    def set_auto_switch_enabled(self, profile_id: str, enabled: bool) -> None:
        if profile_id in self.table.pending_auto_switch:
            return
        self.table.set_auto_switch_pending(profile_id, enabled)
        self.auto_switch_pending.emit(profile_id, enabled)

        def finish() -> None:
            self.table.set_auto_switch_pending(profile_id, None)
            self.auto_switch_pending.emit(profile_id, None)

        def saved(_result: None) -> None:
            for index, profile in enumerate(self._profiles):
                saved_id = profile.profile_id if isinstance(profile, ProfileHealth) else profile.id
                if saved_id == profile_id:
                    self._profiles[index] = (
                        replace(profile, auto_switch_enabled=enabled)
                        if isinstance(profile, ProfileHealth)
                        else profile.model_copy(update={"auto_switch_enabled": enabled})
                    )
                    break
            self.controls.set_summary([display_health(profile) for profile in self._profiles])
            self._filter()
            self.auto_switch_changed.emit(profile_id, enabled)
            finish()

        def failed(error: Exception) -> None:
            finish()
            QMessageBox.warning(self, tr("Operation failed"), error_message(str(error)))

        self.runner.submit(
            self.accounts.set_auto_switch_enabled(profile_id, enabled), saved, failed
        )

    def _set_actions_enabled(self, enabled: bool) -> None:
        self.add_button.setEnabled(enabled)
        for button in self._menu_buttons:
            button.setEnabled(enabled)

    def _choose_add_method(self) -> None:
        if self._login_busy:
            return
        dialog = QMessageBox(self)
        dialog.setWindowTitle(tr("Add profile"))
        dialog.setText(tr("How would you like to add this account?"))
        browser = dialog.addButton(tr("Sign in with browser"), QMessageBox.ButtonRole.AcceptRole)
        import_file = dialog.addButton(tr("Import auth.json"), QMessageBox.ButtonRole.ActionRole)
        cancel = dialog.addButton(tr("Cancel"), QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(browser)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        if dialog.clickedButton() == browser:
            self._add()
        elif dialog.clickedButton() == import_file:
            self._import()

    def _add(self) -> None:
        if self._login_busy:
            return
        self._show_sign_in_progress()
        self.runner.submit(self.accounts.add_profile(), self._login_done, self._add_failed)

    def _import(self) -> None:
        if self._login_busy:
            return
        filename, _ = QFileDialog.getOpenFileName(
            self, tr("Import auth.json"), "", tr("JSON files (*.json)")
        )
        if not filename:
            return
        self._login_busy = True
        self._set_actions_enabled(False)
        self.operation_status.setText(tr("Verifying the imported sign-in with Codex…"))
        self.operation_status.show()
        self.runner.submit(
            self.accounts.import_profile(None, Path(filename)),
            self._login_done,
            self._import_failed,
        )

    def _import_failed(self, error: Exception) -> None:
        if isinstance(error, AccountAlreadyBoundError):
            self._already_bound(error)
            return
        self._login_busy = False
        self._set_actions_enabled(True)
        self.operation_status.clear()
        self.operation_status.hide()
        detail = (
            tr("Codex rejected this sign-in. Choose a current auth.json or sign in with a browser.")
            if isinstance(error, SignInRequiredError)
            else error_message(str(error))
        )
        QMessageBox.warning(self, tr("Could not import auth.json"), detail)

    def _login(self, alias: str) -> None:
        if not self._login_busy:
            email = next(
                (
                    display_health(profile).display_email
                    for profile in self._profiles
                    if profile.alias == alias
                ),
                None,
            )
            self._show_sign_in_progress(email)
            self.runner.submit(
                self.accounts.login_profile(alias), self._login_done, self._login_failed
            )

    def _show_sign_in_progress(self, email: str | None = None) -> None:
        self._login_busy = True
        self._sign_in_email = email
        self._set_actions_enabled(False)
        self._render_sign_in_progress()

    def _refresh_sign_in_email(self) -> None:
        if self._login_busy and self._sign_in_email:
            self._render_sign_in_progress()

    def _render_sign_in_progress(self) -> None:
        instructions = tr(
            "Complete sign-in in your browser. You can copy the sign-in link from the terminal and open it in another browser. Keep the terminal open until QuotaCrew confirms the account was added."
        )
        if self._sign_in_email and not self.email_toggle.isChecked():
            instructions = (
                tr("Sign in again with {email}.", email=self._sign_in_email) + "\n" + instructions
            )
        self.operation_status.setText(instructions)
        self.operation_status.show()

    def _add_failed(self, error: Exception) -> None:
        self._login_failed(
            error, retry="Sign-in could not be completed. Choose Add account to try again."
        )

    def _login_done(self, result: str | Profile) -> None:
        self._login_busy = False
        self._sign_in_email = None
        if isinstance(result, Profile):
            self._reveal_profile_id = result.id
            self.controls.clear_filters()
        self.operation_status.setText(
            tr("Sign-in complete. Your account is linked. Refresh usage in Overview.")
        )
        self.operation_status.show()
        self._set_actions_enabled(True)
        self.refresh()

    def _login_failed(
        self,
        error: Exception,
        *,
        retry: str = "Sign-in could not be completed. Open the account menu and try again.",
    ) -> None:
        if isinstance(error, AccountAlreadyBoundError):
            self._already_bound(error)
            return
        self._login_busy = False
        self._sign_in_email = None
        self.operation_status.setText(tr(retry))
        self.operation_status.show()
        self._set_actions_enabled(True)
        QMessageBox.warning(self, tr("Operation failed"), error_message(str(error)))
        self.refresh()

    def _bind(self, alias: str) -> None:
        if not self._login_busy:
            self.runner.submit(
                self.accounts.bind_current_account(alias),
                lambda _: self.refresh(),
                self._bind_failed,
            )

    def _bind_failed(self, error: Exception) -> None:
        if isinstance(error, AccountAlreadyBoundError):
            self._already_bound(error)
        else:
            QMessageBox.warning(self, tr("Bind failed"), str(error))

    def _already_bound(self, error: AccountAlreadyBoundError) -> None:
        self._login_busy = False
        self._sign_in_email = None
        self._set_actions_enabled(True)
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Information)
        dialog.setWindowTitle(tr("Account already added"))
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(
            tr(
                "This ChatGPT account is already linked to '{alias}'. You do not need to add it again.",
                alias=error.alias,
            )
        )
        show = dialog.addButton(tr("Show existing account"), QMessageBox.ButtonRole.AcceptRole)
        dialog.addButton(tr("Close"), QMessageBox.ButtonRole.RejectRole)
        dialog.exec()
        if dialog.clickedButton() == show:
            self._reveal_profile_id = error.profile_id
            self.controls.clear_filters()
        self.refresh()

    def _rename(self, alias: str) -> None:
        if self._login_busy:
            return
        new = prompt_text(
            self,
            tr("Rename"),
            tr("Account name"),
            tr("This changes the name shown in this application."),
            initial=alias,
            maximum=64,
            action="Save",
        )
        if new and new != alias:
            self.runner.submit(self.accounts.rename_profile(alias, new), lambda _: self.refresh())

    def _remove(self, alias: str) -> None:
        if self._login_busy:
            return
        if (
            QMessageBox.question(
                self,
                tr("Remove profile"),
                tr(
                    "Remove '{alias}'? Shared Codex conversation history will be preserved.",
                    alias=alias,
                ),
            )
            == QMessageBox.StandardButton.Yes
        ):
            self.runner.submit(self.accounts.remove_profile(alias), lambda _: self.refresh())
