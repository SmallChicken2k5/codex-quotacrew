"""AccountService — the structured API the CLI, GUI and watcher all use.

Returns typed snapshots (``AccountSnapshot``, ``ProfileHealth``) instead of
rendered tables. The monitoring watcher uses the same snapshots as the UI.

The service is constructed with an App Server *factory* so tests can inject a
fake adapter without a real Codex install.
"""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from time import monotonic
from uuid import uuid4

from codex_account_manager.adapters.app_server import CodexAppServer
from codex_account_manager.adapters.auth_identity import MAX_AUTH_BYTES, auth_evidence
from codex_account_manager.adapters.credential_store import FileCredentialStore
from codex_account_manager.adapters.interfaces import AppServerAdapter
from codex_account_manager.codex.quota import evaluate_quota
from codex_account_manager.core.child_process import (
    ChildProcessLifetime,
    finish_cleanup,
    stop_owned_process,
)
from codex_account_manager.core.errors import (
    AccountAlreadyBoundError,
    AccountMismatchError,
    AppServerError,
    OperationBusyError,
    ProfileNotFoundError,
    SignInRequiredError,
)
from codex_account_manager.core.events import bus
from codex_account_manager.core.files import restrict_access
from codex_account_manager.core.logging import get_logger
from codex_account_manager.core.operation_lock import OperationLock
from codex_account_manager.core.paths import paths
from codex_account_manager.core.protection import CredentialProtectionError
from codex_account_manager.core.redaction import redact_text
from codex_account_manager.domain.identity import AccountIdentity, display_email
from codex_account_manager.domain.models import AccountSnapshot, Profile, ProfileHealth
from codex_account_manager.domain.states import QuotaState
from codex_account_manager.storage.repositories import ProfileRepository, SettingsRepository

log = get_logger(__name__)

AppServerFactory = Callable[[str], AppServerAdapter]

_PROFILE_CONFIG = 'cli_auth_credentials_store = "file"\n'
#: Upper bound on concurrent App Server reads to keep the machine responsive.
_MAX_CONCURRENT_READS = 2
_BACKUP_REFRESH_SECONDS = 300
ACCOUNT_READ_TIMEOUT = 45.0
_DUPLICATE_ALIAS = "A profile with this name already exists."


def account_read_lock(codex_home: str | Path) -> OperationLock:
    home_key = str(Path(codex_home).resolve()).casefold()
    digest = sha256(home_key.encode()).hexdigest()[:24]
    return OperationLock(paths.data_dir / f"account-read-{digest}.lock")


def _default_factory(codex_home: str) -> AppServerAdapter:
    return CodexAppServer(
        codex_home,
        experimental=True,
        refresh_on_unauthorized=Path(codex_home).resolve().parent == paths.profiles_dir.resolve(),
    )


async def _safe_aclose(adapter: AppServerAdapter) -> None:
    try:
        await adapter.aclose()
    except CredentialProtectionError:
        raise
    except Exception:
        pass


class AccountService:
    def __init__(
        self,
        profiles: ProfileRepository | None = None,
        *,
        app_server_factory: AppServerFactory | None = None,
        credential_store: FileCredentialStore | None = None,
    ):
        self.profiles = profiles or ProfileRepository()
        self._factory = app_server_factory or _default_factory
        self.credentials = credential_store or FileCredentialStore()
        self._last_health: dict[str, tuple[tuple[str, str, str] | None, ProfileHealth]] = {}
        self._backup_health: dict[str, tuple[str, float, ProfileHealth]] = {}
        self._health_task: asyncio.Task[list[ProfileHealth]] | None = None
        self._health_task_background = False

    async def list_profiles(self) -> list[Profile]:
        return await self.profiles.list()

    def _credential_fingerprint(self, profile: Profile) -> str:
        try:
            return sha256(self.credentials.read_profile(profile.codex_home)).hexdigest()
        except FileNotFoundError:
            return "missing"

    async def reject_profile(self, profile: Profile) -> None:
        await SettingsRepository().set(
            f"rejected_auth:{profile.id}", self._credential_fingerprint(profile)
        )

    async def create_profile(self, alias: str) -> Profile:
        profile = self._prepare_profile(alias)
        try:
            await self.profiles.create(profile)
        except sqlite3.IntegrityError as exc:
            shutil.rmtree(profile.codex_home, ignore_errors=True)
            raise ValueError(_DUPLICATE_ALIAS) from exc
        except Exception:
            shutil.rmtree(profile.codex_home, ignore_errors=True)
            raise
        return profile

    @staticmethod
    def _prepare_profile(alias: str) -> Profile:
        alias = _validate_alias(alias)
        profile_id = str(uuid4())
        codex_home = paths.profiles_dir / profile_id
        paths.profiles_dir.mkdir(parents=True, exist_ok=True)
        codex_home.mkdir(parents=True, exist_ok=False)
        try:
            restrict_access(codex_home)
            (codex_home / "config.toml").write_text(_PROFILE_CONFIG, encoding="utf-8")
            return Profile(id=profile_id, alias=alias, codex_home=str(codex_home))
        except Exception:
            shutil.rmtree(codex_home, ignore_errors=True)
            raise

    async def import_profile(self, alias: str | None, source: Path) -> Profile:
        """Verify a Codex sign-in file and save it as a new, bound profile."""
        if alias is not None:
            alias = _validate_alias(alias)
        data = await asyncio.to_thread(_read_import_auth, source)
        evidence = auth_evidence(data)
        if not evidence.identity.workspace_id:
            raise ValueError("Choose an auth.json from a ChatGPT sign-in in Codex.")

        with OperationLock(paths.data_dir / "account-operation.lock"):
            if alias is not None and await self.profiles.get_by_alias(alias):
                raise ValueError(_DUPLICATE_ALIAS)
            profile = self._prepare_profile(alias or "Codex")
            try:
                self.credentials.store_new_profile(profile.codex_home, data)
                # A refresh could rotate a token still in use by the source installation.
                account_id, identity, email = await self._verified_account(
                    profile.codex_home, allow_refresh=False
                )
                if account_id != evidence.identity.workspace_id or (
                    evidence.identity.user_id and identity.user_id != evidence.identity.user_id
                ):
                    raise AccountMismatchError(
                        "The imported sign-in does not match the account verified by Codex."
                    )
                return await self._save_new_account(profile, alias, account_id, identity, email)
            except BaseException:
                await self._discard_unsaved_profile(profile)
                raise

    async def add_profile(self) -> Profile:
        """Sign in through Codex before assigning a name and saving the profile."""
        with OperationLock(paths.data_dir / "account-operation.lock"):
            profile = self._prepare_profile("Codex")
            try:
                await self._sign_in(profile)
                account_id, identity, email = await self._verified_account(profile.codex_home)
                return await self._save_new_account(profile, None, account_id, identity, email)
            except BaseException:
                await self._discard_unsaved_profile(profile)
                raise

    async def _discard_unsaved_profile(self, profile: Profile) -> None:
        if not any(item.id == profile.id for item in await self.profiles.list()):
            shutil.rmtree(profile.codex_home)

    async def _save_new_account(
        self,
        profile: Profile,
        alias: str | None,
        account_id: str,
        identity: AccountIdentity,
        email: str | None,
    ) -> Profile:
        existing = await self.profiles.list()
        if email is None:
            email = self._profile_email_hint(profile.codex_home, identity)
        name = alias or _email_alias(email, {item.alias.casefold() for item in existing})
        bound = profile.model_copy(
            update={
                "alias": name,
                "bound_account_id": account_id,
                "bound_user_id": identity.user_id,
                "bound_email": email,
            }
        )
        try:
            await finish_cleanup(self.profiles.create(bound))
        except sqlite3.IntegrityError as exc:
            if await self.profiles.get_by_alias(name):
                raise ValueError(_DUPLICATE_ALIAS) from exc
            raise await self._account_binding_conflict(profile.id, identity) from exc
        return bound

    def _profile_email_hint(self, codex_home: str, identity: AccountIdentity) -> str | None:
        if not identity.owner_key:
            return None
        try:
            evidence = auth_evidence(self.credentials.read_profile(codex_home))
        except (OSError, OperationBusyError, CredentialProtectionError):
            return None
        return evidence.email if identity.matches(evidence.identity) else None

    async def rename_profile(self, alias: str, new_alias: str) -> None:
        profile = await self._require(alias)
        try:
            await self.profiles.rename(profile.id, _validate_alias(new_alias))
        except sqlite3.IntegrityError as exc:
            raise ValueError(_DUPLICATE_ALIAS) from exc

    async def set_auto_switch_enabled(self, profile_id: str, enabled: bool) -> None:
        with OperationLock(paths.data_dir / "account-operation.lock"):
            if not await self.profiles.set_auto_switch_enabled(profile_id, enabled):
                raise ProfileNotFoundError("This saved account no longer exists.")
        bus.publish("monitor.settings_changed")

    async def remove_profile(self, alias: str, *, delete_files: bool = True) -> None:
        profile = await self._require(alias)
        with OperationLock(paths.data_dir / "account-operation.lock"):
            home = Path(profile.codex_home)
            managed = paths.profiles_dir.resolve()
            resolved = home.resolve()
            if delete_files and (
                home.is_symlink()
                or resolved.parent != managed
                or resolved == paths.shared_codex_home.resolve()
            ):
                raise ValueError("Refusing to delete a directory outside managed profiles.")
            if delete_files and home.exists():
                shutil.rmtree(home)
            await self.profiles.delete(profile.id)

    async def login_profile(self, alias: str) -> str:
        profile = await self._require(alias)
        with OperationLock(paths.data_dir / "account-operation.lock"):
            await self._sign_in(profile)
            return await self._bind_current_account(alias)

    async def _sign_in(self, profile: Profile) -> None:
        import subprocess
        import sys

        from codex_account_manager.codex.runtime import codex_command, profile_environment

        creationflags = 0
        if sys.platform == "win32":
            creationflags = subprocess.CREATE_NEW_CONSOLE
        with self.credentials.profile_session(profile.codex_home, signing_in=True):
            process = await asyncio.create_subprocess_exec(
                *codex_command("login"),
                env=profile_environment(profile.codex_home),
                creationflags=creationflags,
            )
            lifetime = ChildProcessLifetime()
            try:
                lifetime.attach(process.pid)
                code = await asyncio.wait_for(process.wait(), timeout=600)
            except TimeoutError:
                raise ValueError(
                    "Codex sign-in timed out after 10 minutes. Try signing in again."
                ) from None
            finally:
                await finish_cleanup(stop_owned_process(process, lifetime))
            if (Path(profile.codex_home) / "auth.json").exists():
                restrict_access(Path(profile.codex_home) / "auth.json")
        if code != 0:
            log.warning("Codex sign-in exited with code %s", code)
            raise ValueError(
                "Codex sign-in failed. Check Codex in Settings > System check, then try again."
            )

    async def bind_current_account(self, alias: str) -> str:
        with OperationLock(paths.data_dir / "account-operation.lock"):
            return await self._bind_current_account(alias)

    async def _bind_current_account(self, alias: str) -> str:
        profile = await self._require(alias)
        account_id, identity, email = await self._verified_account(profile.codex_home)
        email = email or self._profile_email_hint(profile.codex_home, identity)
        try:
            await self.profiles.bind_account(
                profile.id, account_id, user_id=identity.user_id, email=email
            )
        except sqlite3.IntegrityError as exc:
            raise await self._account_binding_conflict(profile.id, identity) from exc
        return account_id

    async def _account_binding_conflict(
        self, profile_id: str, identity: AccountIdentity
    ) -> ValueError | AccountAlreadyBoundError:
        for existing in await self.profiles.list():
            if existing.id != profile_id and existing.identity.matches(identity):
                return AccountAlreadyBoundError(existing.id, existing.alias)
        return ValueError("This account is already bound to another profile.")

    async def _verified_account(
        self, codex_home: str, *, allow_refresh: bool = True
    ) -> tuple[str, AccountIdentity, str | None]:
        snapshot = await self.read_snapshot(codex_home, allow_refresh=allow_refresh)
        identity = snapshot.identity
        if (
            not snapshot.account_id
            or not identity
            or not identity.owner_key
            or identity.workspace_id != snapshot.account_id
        ):
            raise AccountMismatchError(
                "The user and workspace could not be verified. Check Codex or sign in again."
            )
        return snapshot.account_id, identity, display_email(snapshot.email)

    async def read_snapshot(
        self, codex_home: str | Path, *, allow_refresh: bool = True, force_refresh: bool = False
    ) -> AccountSnapshot:
        with account_read_lock(codex_home):
            adapter = self._factory(str(codex_home))
            if not allow_refresh and isinstance(adapter, CodexAppServer):
                adapter.refresh_on_unauthorized = False
            try:
                try:
                    async with asyncio.timeout(ACCOUNT_READ_TIMEOUT):
                        await adapter.start()
                        if force_refresh and isinstance(adapter, CodexAppServer):
                            return await adapter.read_account(
                                force_refresh=True, include_identity=True
                            )
                        return await adapter.read_account(include_identity=True)
                except TimeoutError as exc:
                    raise AppServerError("Account check timed out. Try refreshing again.") from exc
            finally:
                await finish_cleanup(_safe_aclose(adapter))

    async def reset_quota(self, profile_id: str) -> tuple[str, bool]:
        """Verify the saved owner and redeem through its isolated App Server.

        Persist the request key before sending, so even a restart after uncertain
        delivery cannot make a retry consume another credit.
        """
        with OperationLock(paths.data_dir / "account-operation.lock"):
            profile = next((p for p in await self.profiles.list() if p.id == profile_id), None)
            if profile is None:
                raise ProfileNotFoundError("The saved account no longer exists.")
            with account_read_lock(profile.codex_home):
                adapter = self._factory(profile.codex_home)
                try:
                    async with asyncio.timeout(ACCOUNT_READ_TIMEOUT):
                        await adapter.start()
                        snapshot = await adapter.read_account(include_identity=True)
                        if (
                            not profile.identity.owner_key
                            or not profile.identity.matches(snapshot.identity)
                            or snapshot.account_id != profile.bound_account_id
                            or snapshot.account_type != "chatgpt"
                        ):
                            raise AccountMismatchError(
                                "The user and workspace could not be verified. Check Codex or sign in again."
                            )
                        owner_hash = sha256(repr(profile.identity.owner_key).encode()).hexdigest()[
                            :24
                        ]
                        attempt = f"quota_reset_request:{profile.id}:{owner_hash}"
                        settings = SettingsRepository()
                        key = await settings.get(attempt) or str(uuid4())
                        await settings.set(attempt, key)
                        outcome = await adapter.consume_quota_reset(key)
                        if outcome not in {
                            "reset",
                            "alreadyRedeemed",
                            "nothingToReset",
                            "noCredit",
                        }:
                            raise AppServerError(
                                "Codex returned an unknown quota reset result. Refresh usage before retrying."
                            )
                    await settings.set(attempt, "")
                    self._last_health.pop(profile.id, None)
                    try:
                        async with asyncio.timeout(10):
                            await adapter.read_account(include_identity=True)
                    except Exception:
                        return outcome, False
                    return outcome, True
                except TimeoutError as exc:
                    raise AppServerError(
                        "Quota reset timed out. Retry to check the same request safely."
                    ) from exc
                finally:
                    await finish_cleanup(_safe_aclose(adapter))

    async def health(self, alias: str) -> ProfileHealth:
        profile = await self._require(alias)
        return (await self._health_batch([profile]))[0]

    async def all_health(self, *, background: bool = False) -> list[ProfileHealth]:
        while (
            not background
            and self._health_task_background
            and self._health_task is not None
            and not self._health_task.done()
        ):
            await asyncio.shield(self._health_task)
        if self._health_task is None or self._health_task.done():
            self._health_task_background = background
            self._health_task = asyncio.create_task(
                self._all_health(background=True) if background else self._all_health()
            )
        return list(await asyncio.shield(self._health_task))

    async def _all_health(self, *, background: bool = False) -> list[ProfileHealth]:
        profiles = await self.profiles.list()
        profile_ids = {p.id for p in profiles}
        self._last_health = {
            key: value for key, value in self._last_health.items() if key in profile_ids
        }
        self._backup_health = {
            key: value for key, value in self._backup_health.items() if key in profile_ids
        }
        health = (
            await self._health_batch(profiles, background=True)
            if background
            else await self._health_batch(profiles)
        )
        if not health:
            return health
        # Quota reads can outlast a change made in My accounts.
        pool = {profile.id: profile.auto_switch_enabled for profile in await self.profiles.list()}
        return [
            replace(item, auto_switch_enabled=pool[item.profile_id])
            for item in health
            if item.profile_id in pool
        ]

    async def _health_batch(
        self, profiles: list[Profile], *, background: bool = False
    ) -> list[ProfileHealth]:
        if not profiles:
            return []
        try:
            # Serialize only the shared active-profile read. Isolated profile
            # reads must not hold this lock: otherwise the monitor can block
            # login or an automatic handoff for every account-read timeout.
            allow_refresh = True
            rejected_active = None
            active_error = None
            try:
                with OperationLock(paths.data_dir / "account-operation.lock"):
                    active = await self.read_snapshot(paths.shared_codex_home)
                    if not active.account_id and self.credentials.active_auth_path.exists():
                        raise AppServerError("The active account identity is unavailable.")
            except OperationBusyError:
                raise
            except SignInRequiredError as exc:
                allow_refresh = not self.credentials.active_auth_path.exists()
                active = None
                rejected_active = exc
            except Exception as exc:
                allow_refresh = not self.credentials.active_auth_path.exists()
                active = None
                active_error = exc
            active_identity = active.identity if active else None
            if rejected_active is not None or active_error is not None:
                active_identity = self.credentials.active_identity_hint()
            semaphore = asyncio.Semaphore(_MAX_CONCURRENT_READS)
            rejected = await SettingsRepository().all()

            async def checked(profile: Profile) -> ProfileHealth:
                try:
                    if active_error is not None and profile.identity.matches(active_identity):
                        return self._failed_health(
                            profile,
                            active_error,
                            active_identity=active_identity,
                        )
                    if rejected_active is not None and profile.identity.matches(active_identity):
                        if (
                            self.credentials.profile_auth_path(profile.codex_home).exists()
                            and self.credentials.read_active()
                            == self.credentials.read_profile(profile.codex_home)
                        ):
                            await self.reject_profile(profile)
                        return self._failed_health(
                            profile,
                            rejected_active,
                            active_identity=active_identity,
                        )
                    fingerprint = rejected.get(f"rejected_auth:{profile.id}")
                    if fingerprint and fingerprint == self._credential_fingerprint(profile):
                        return self._failed_health(
                            profile,
                            SignInRequiredError(
                                "Codex rejected this sign-in. Sign in again in Accounts."
                            ),
                            active_identity=active_identity,
                        )
                    is_active = profile.identity.matches(active_identity)
                    credential = (
                        self._credential_fingerprint(profile)
                        if background and not is_active and profile.identity.owner_key is not None
                        else None
                    )
                    cached = self._backup_health.pop(profile.id, None)
                    if background and cached is not None:
                        saved_credential, due, previous = cached
                        if (
                            credential == saved_credential
                            and profile.identity.matches(previous.identity)
                            and monotonic() < due
                        ):
                            self._backup_health[profile.id] = cached
                            return replace(previous, alias=profile.alias)
                    result = await self._health_for(
                        profile,
                        active_identity=active_identity,
                        active_snapshot=active,
                        allow_refresh=allow_refresh,
                    )
                    if (
                        not result.is_active
                        and result.account_match is True
                        and not result.stale
                        and credential not in (None, "missing")
                        and credential == self._credential_fingerprint(profile)
                    ):
                        # Recheck a saved account at the next quota reset if it comes first.
                        now = datetime.now(UTC).timestamp()
                        delay = min(
                            (
                                reset - now
                                for reset in (result.primary_resets_at, result.secondary_resets_at)
                                if reset is not None and now < reset < now + _BACKUP_REFRESH_SECONDS
                            ),
                            default=_BACKUP_REFRESH_SECONDS,
                        )
                        self._backup_health[profile.id] = (credential, monotonic() + delay, result)
                    return result
                except Exception as exc:
                    return self._failed_health(profile, exc, active_identity=active_identity)

            async def bounded(profile: Profile) -> ProfileHealth:
                async with semaphore:
                    return await checked(profile)

            async with asyncio.TaskGroup() as group:
                tasks = [group.create_task(bounded(profile)) for profile in profiles]
            return [task.result() for task in tasks]
        except OperationBusyError:
            raise
        except Exception as exc:
            return [self._failed_health(p, exc) for p in profiles]

    async def _health_for(
        self,
        profile: Profile,
        *,
        active_identity: AccountIdentity | None = None,
        active_snapshot: AccountSnapshot | None = None,
        allow_refresh: bool = True,
    ) -> ProfileHealth:
        auth_present = self.credentials.profile_auth_path(profile.codex_home).exists()
        try:
            is_active = profile.identity.matches(active_identity)
            snapshot = (
                active_snapshot
                if is_active and active_snapshot
                else (
                    await self.read_snapshot(profile.codex_home)
                    if allow_refresh
                    else await self.read_snapshot(profile.codex_home, allow_refresh=False)
                )
            )
            if profile.bound_account_id and not snapshot.account_id:
                raise AppServerError(
                    "Codex did not return an account identity. Try checking again."
                )
            profile = await self._upgrade_legacy_profile(profile, snapshot)
            is_active = profile.identity.matches(active_identity)
            decision = evaluate_quota(snapshot)
            if profile.bound_account_id and (
                not snapshot.identity
                or not snapshot.identity.owner_key
                or snapshot.identity.workspace_id != snapshot.account_id
            ):
                raise AppServerError(
                    "The user and workspace could not be verified. Check Codex or sign in again."
                )
            match = (
                None
                if not profile.identity.owner_key
                else profile.identity.matches(snapshot.identity)
            )
            email = display_email(snapshot.email) if match is True else None
            if email and email != profile.bound_email:
                await self.profiles.remember_email(profile, email)
            health = ProfileHealth(
                alias=profile.alias,
                profile_id=profile.id,
                auto_switch_enabled=profile.auto_switch_enabled,
                plan_type=snapshot.plan_type if match is True else None,
                subscription_until=snapshot.subscription_until if match is True else None,
                subscription_checked_at=snapshot.subscription_checked_at if match is True else None,
                email=email,
                saved_email=profile.bound_email,
                reset_credits=snapshot.reset_credits if match is True else None,
                primary_used_percent=snapshot.primary_used_percent if match is True else None,
                secondary_used_percent=snapshot.secondary_used_percent if match is True else None,
                primary_window_minutes=snapshot.primary_window_minutes if match is True else None,
                secondary_window_minutes=snapshot.secondary_window_minutes
                if match is True
                else None,
                primary_resets_at=snapshot.primary_resets_at if match is True else None,
                secondary_resets_at=snapshot.secondary_resets_at if match is True else None,
                ordinary_usage_allowed=snapshot.ordinary_usage_allowed if match is True else None,
                auth_present=auth_present,
                account_match=match,
                is_active=is_active,
                quota_state=decision.state if match is True else QuotaState.UNKNOWN,
                last_checked_at=datetime.now(UTC),
                identity=snapshot.identity,
                error="This saved profile needs user verification. Sign in again to confirm its owner."
                if profile.bound_account_id and not profile.bound_user_id
                else None,
            )
            if match is True:
                self._last_health[profile.id] = (profile.identity.owner_key, health)
            else:
                self._last_health.pop(profile.id, None)
            return health
        except Exception as exc:
            return self._failed_health(profile, exc, active_identity=active_identity)

    async def _upgrade_legacy_profile(self, profile: Profile, snapshot: AccountSnapshot) -> Profile:
        identity = snapshot.identity
        if (
            profile.bound_user_id
            or not profile.bound_account_id
            or snapshot.plan_type not in {"free", "plus", "pro"}
            or not identity
            or not identity.owner_key
            or identity.workspace_id != profile.bound_account_id
            or snapshot.account_id != profile.bound_account_id
        ):
            return profile
        try:
            with OperationLock(paths.data_dir / "account-operation.lock"):
                upgraded = await self.profiles.upgrade_legacy_identity(profile, identity)
                if upgraded:
                    return profile.model_copy(update={"bound_user_id": identity.user_id})
        except OperationBusyError:
            pass
        return profile

    def _failed_health(
        self,
        profile: Profile,
        error: Exception,
        *,
        active_identity: AccountIdentity | None = None,
    ) -> ProfileHealth:
        auth_present = self.credentials.profile_auth_path(profile.codex_home).exists()
        reauth = isinstance(error, SignInRequiredError)
        cached = self._last_health.get(profile.id)
        previous = cached[1] if cached and cached[0] == profile.identity.owner_key else None
        if previous and auth_present and not reauth:
            return replace(
                previous,
                alias=profile.alias,
                auto_switch_enabled=profile.auto_switch_enabled,
                stale=True,
                is_active=profile.identity.matches(active_identity),
                quota_state=QuotaState.UNKNOWN,
                ordinary_usage_allowed=None,
                error=redact_text(str(error)),
            )
        self._last_health.pop(profile.id, None)
        saved_email = profile.bound_email
        if not saved_email and previous is not None:
            saved_email = previous.display_email
        if not saved_email and auth_present:
            saved_email = self._profile_email_hint(profile.codex_home, profile.identity)
        return ProfileHealth(
            alias=profile.alias,
            profile_id=profile.id,
            auto_switch_enabled=profile.auto_switch_enabled,
            plan_type=None,
            primary_used_percent=None,
            secondary_used_percent=None,
            primary_resets_at=None,
            secondary_resets_at=None,
            ordinary_usage_allowed=None,
            auth_present=auth_present,
            account_match=None,
            is_active=profile.identity.matches(active_identity),
            quota_state=QuotaState.UNKNOWN,
            last_checked_at=None,
            error=redact_text(str(error)),
            reauth_required=reauth,
            saved_email=saved_email,
        )

    async def active_owner_key(self) -> str | None:
        snapshot = await self.read_snapshot(paths.shared_codex_home)
        return snapshot.identity.fingerprint if snapshot.identity else None

    async def _active_owner_key_safe(self) -> str | None:
        try:
            return await self.active_owner_key()
        except Exception:
            return None

    async def resolve_active_alias(self) -> str | None:
        try:
            snapshot = await self.read_snapshot(paths.shared_codex_home)
        except Exception:
            return None
        for profile in await self.profiles.list():
            if profile.identity.matches(snapshot.identity):
                return profile.alias
        return None

    async def _require(self, alias: str) -> Profile:
        profile = await self.profiles.get_by_alias(alias)
        if not profile:
            raise ProfileNotFoundError(f"Profile not found: {alias}")
        return profile


def _read_import_auth(source: Path) -> bytes:
    try:
        if not source.is_file():
            raise OSError
        with source.open("rb") as stream:
            return stream.read(MAX_AUTH_BYTES + 1)
    except OSError:
        raise ValueError("Could not read the selected sign-in file.") from None


def _validate_alias(alias: str) -> str:
    alias = alias.strip()
    if not alias or len(alias) > 64 or any(ord(char) < 32 or ord(char) == 127 for char in alias):
        raise ValueError("Use a profile name of 1–64 characters without control characters.")
    return alias


def _email_alias(email: str | None, taken: set[str]) -> str:
    base = (email.rsplit("@", 1)[0].strip() if email else "") or "Codex"
    name = base[:64].rstrip()
    for index in range(2, len(taken) + 2):
        if name.casefold() not in taken:
            break
        suffix = f" ({index})"
        name = base[: 64 - len(suffix)].rstrip() + suffix
    return name
