import sqlite3

import pytest

from codex_account_manager.storage.migrations import TARGET_VERSION, migrate
from tests.fakes import account_identity


async def test_migrate_creates_all_tables(tmp_paths):
    version = await migrate()
    assert version == TARGET_VERSION
    con = sqlite3.connect(tmp_paths.db_path)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {
        "profiles",
        "profile_accounts",
        "settings",
        "threads",
        "goals",
        "handoffs",
        "events",
    } <= tables


async def test_newer_database_is_rejected_without_changing_accounts(tmp_paths):
    from codex_account_manager.core.errors import DatabaseVersionError

    await migrate()
    with sqlite3.connect(tmp_paths.db_path) as db:
        db.execute(
            "INSERT INTO profiles (id, alias, codex_home, created_at) VALUES ('saved','Saved','home','2026')"
        )
        db.execute(
            "UPDATE schema_meta SET value=? WHERE key='schema_version'", (str(TARGET_VERSION + 1),)
        )
    db.close()
    before = tmp_paths.db_path.read_bytes()
    with pytest.raises(DatabaseVersionError):
        await migrate()
    assert tmp_paths.db_path.read_bytes() == before


async def test_migrate_is_idempotent(tmp_paths):
    await migrate()
    # Second run must not error and must keep the version.
    assert await migrate() == TARGET_VERSION


async def test_antigravity_plan_detection_migration_preserves_manual_label(tmp_paths, monkeypatch):
    from contextlib import closing

    from codex_account_manager.storage import migrations

    with monkeypatch.context() as previous:
        previous.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:16])
        previous.setattr(migrations, "TARGET_VERSION", 16)
        assert await migrate() == 16
    with closing(sqlite3.connect(tmp_paths.db_path)) as db, db:
        db.execute(
            "INSERT INTO antigravity_profiles (email, alias, saved_signin, plan) VALUES (?, ?, ?, ?)",
            ("backup@example.test", "Backup", b"sign-in-fixture", "ultra_5x"),
        )
    assert await migrate() == TARGET_VERSION
    with closing(sqlite3.connect(tmp_paths.db_path)) as db:
        assert db.execute(
            "SELECT saved_signin, plan, detected_plan FROM antigravity_profiles"
        ).fetchone() == (b"sign-in-fixture", "ultra_5x", None)


async def test_observed_work_migration_accepts_earlier_local_schema(tmp_paths):
    await migrate()
    with sqlite3.connect(tmp_paths.db_path) as con:
        con.execute("DROP TABLE pending_continuations")
        con.execute("DROP TABLE observed_work")
        con.execute(
            """CREATE TABLE observed_work (
                thread_id TEXT PRIMARY KEY, turn_id TEXT NOT NULL,
                turn_status TEXT NOT NULL, goal_json TEXT NOT NULL,
                limited INTEGER NOT NULL, observed_at REAL NOT NULL
            )"""
        )
        con.execute(
            "INSERT INTO observed_work VALUES ('old', 'turn', 'inProgress', '{\"present\": false}', 0, 1)"
        )
        con.execute("UPDATE schema_meta SET value='3' WHERE key='schema_version'")
    assert await migrate() == TARGET_VERSION
    with sqlite3.connect(tmp_paths.db_path) as con:
        columns = {row[1] for row in con.execute("PRAGMA table_info(observed_work)")}
        assert {"account_hash", "goal_fingerprint", "goal_status"} <= columns
        assert "goal_json" not in columns
        assert con.execute(
            "SELECT account_hash, goal_fingerprint FROM observed_work WHERE thread_id='old'"
        ).fetchone() == ("", '{"present": false}')
    from codex_account_manager.adapters.interfaces import GoalInfo
    from codex_account_manager.continuity.tracking import WorkTracker

    tracker = WorkTracker()
    await tracker.observe(
        account_identity("account").fingerprint,
        "new",
        {"id": "turn", "status": "inProgress"},
        GoalInfo("new", None, None, False),
    )
    assert await tracker.ids(account_identity("account").fingerprint) == ["new"]


async def test_migrate_preserves_existing_data(tmp_paths):
    await migrate()
    con = sqlite3.connect(tmp_paths.db_path)
    con.execute(
        "INSERT INTO profiles (id, alias, codex_home, created_at) VALUES ('p1','ana','home','2020-01-01')"
    )
    con.commit()
    con.close()

    await migrate()  # re-run

    con = sqlite3.connect(tmp_paths.db_path)
    count = con.execute("SELECT COUNT(*) FROM profiles").fetchone()[0]
    assert count == 1


async def test_migrate_repairs_missing_settings_table(tmp_paths):
    """A recorded schema version must not hide a missing settings table."""
    con = sqlite3.connect(tmp_paths.db_path)
    con.execute("CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    con.execute("INSERT INTO schema_meta VALUES ('schema_version','1')")
    con.execute(
        "CREATE TABLE profiles (id TEXT PRIMARY KEY, alias TEXT UNIQUE, codex_home TEXT UNIQUE, created_at TEXT)"
    )
    con.execute("INSERT INTO profiles VALUES ('p1','ana','home','2020')")
    con.commit()
    con.close()

    assert await migrate() == TARGET_VERSION
    con = sqlite3.connect(tmp_paths.db_path)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "settings" in tables
    assert con.execute("SELECT COUNT(*) FROM profiles").fetchone()[0] == 1


async def test_auto_switch_migration_defaults_to_enabled_and_persists_by_profile_id(
    tmp_paths, monkeypatch
):
    from codex_account_manager.accounts.service import AccountService
    from codex_account_manager.core.errors import ProfileNotFoundError
    from codex_account_manager.storage import migrations
    from codex_account_manager.storage.repositories import ProfileRepository

    with monkeypatch.context() as old_schema:
        old_schema.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:10])
        old_schema.setattr(migrations, "TARGET_VERSION", 10)
        assert await migrate() == 10
    with sqlite3.connect(tmp_paths.db_path) as db:
        db.execute("INSERT INTO profiles VALUES ('p1','work','home','2026-01-01')")
    db.close()

    assert await migrate() == TARGET_VERSION
    accounts = AccountService()
    profile = await accounts.profiles.get_by_alias("work")
    assert profile.auto_switch_enabled
    await accounts.set_auto_switch_enabled(profile.id, False)

    assert await migrate() == TARGET_VERSION
    await accounts.rename_profile("work", "Renamed")
    reopened = ProfileRepository()
    assert not (await reopened.get_by_alias("Renamed")).auto_switch_enabled
    assert not (await reopened.list())[0].auto_switch_enabled

    await accounts.remove_profile("Renamed", delete_files=False)
    replacement = await accounts.create_profile("Renamed")
    assert replacement.id != profile.id and replacement.auto_switch_enabled
    with pytest.raises(ProfileNotFoundError):
        await accounts.set_auto_switch_enabled(profile.id, False)
    assert (await reopened.get_by_alias("Renamed")).auto_switch_enabled


async def test_forward_migration_preserves_data_and_releases_backup(tmp_paths, monkeypatch):
    import codex_account_manager.storage.migrations as module

    await migrate()
    with sqlite3.connect(tmp_paths.db_path) as con:
        con.execute(
            "INSERT INTO profiles (id, alias, codex_home, created_at) "
            "VALUES ('p1','work','home','2026-01-01')"
        )
    con.close()

    async def next_schema(db):
        await db.execute("ALTER TABLE profiles ADD COLUMN test_metadata TEXT")

    monkeypatch.setattr(
        module,
        "MIGRATIONS",
        [*module.MIGRATIONS, module.Migration(TARGET_VERSION + 1, "test schema", next_schema)],
    )
    monkeypatch.setattr(module, "TARGET_VERSION", TARGET_VERSION + 1)
    assert await module.migrate() == TARGET_VERSION + 1
    assert await module.migrate() == TARGET_VERSION + 1
    with sqlite3.connect(tmp_paths.db_path) as con:
        assert con.execute("SELECT alias, test_metadata FROM profiles").fetchone() == ("work", None)
    con.close()
    backups = list(tmp_paths.backups_dir.glob("*.db.bak"))
    assert backups
    for backup in backups:
        backup.unlink()


async def test_failed_migration_rolls_back_schema_and_version(tmp_paths, monkeypatch):
    import codex_account_manager.storage.migrations as module

    await migrate()

    async def broken_schema(db):
        await db.execute("CREATE TABLE temporary_change (value TEXT)")
        raise RuntimeError("Simulated migration failure")

    monkeypatch.setattr(
        module,
        "MIGRATIONS",
        [*module.MIGRATIONS, module.Migration(TARGET_VERSION + 1, "failing schema", broken_schema)],
    )
    monkeypatch.setattr(module, "TARGET_VERSION", TARGET_VERSION + 1)
    with pytest.raises(RuntimeError, match="Simulated"):
        await module.migrate()
    with sqlite3.connect(tmp_paths.db_path) as con:
        assert con.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[
            0
        ] == str(TARGET_VERSION)
        assert (
            con.execute("SELECT name FROM sqlite_master WHERE name='temporary_change'").fetchone()
            is None
        )
    con.close()


async def test_repair_missing_goals_uses_current_columns(tmp_paths):
    await migrate()
    with sqlite3.connect(tmp_paths.db_path) as con:
        con.execute("DROP TABLE goals")
    con.close()
    assert await migrate() == TARGET_VERSION
    with sqlite3.connect(tmp_paths.db_path) as con:
        columns = {row[1] for row in con.execute("PRAGMA table_info(goals)")}
        assert "local_status" in columns
    con.close()


async def test_invalid_and_future_versions_are_not_overwritten(tmp_paths):
    from codex_account_manager.core.errors import DatabaseVersionError

    await migrate()
    for value, error in (("invalid", RuntimeError), ("999", DatabaseVersionError)):
        with sqlite3.connect(tmp_paths.db_path) as con:
            con.execute("UPDATE schema_meta SET value=? WHERE key='schema_version'", (value,))
        con.close()
        with pytest.raises(error):
            await migrate()
        with sqlite3.connect(tmp_paths.db_path) as con:
            assert (
                con.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()[
                    0
                ]
                == value
            )
        con.close()


async def test_missing_database_with_signins_is_not_recreated(tmp_paths):
    from codex_account_manager.core.errors import AccountRecoveryRequired

    auth = tmp_paths.profiles_dir / "saved" / "auth.json"
    auth.parent.mkdir()
    auth.write_bytes(b"synthetic-login")
    with pytest.raises(AccountRecoveryRequired):
        await migrate()
    assert not tmp_paths.db_path.exists()
    assert auth.read_bytes() == b"synthetic-login"


async def test_empty_catalogue_with_signins_is_not_migrated(tmp_paths):
    from codex_account_manager.core.errors import AccountRecoveryRequired

    await migrate()
    auth = tmp_paths.profiles_dir / "saved" / "auth.json"
    auth.parent.mkdir()
    auth.write_bytes(b"synthetic-login")
    with sqlite3.connect(tmp_paths.db_path) as db:
        db.execute("UPDATE schema_meta SET value='1'")
    db.close()
    before = tmp_paths.db_path.read_bytes()
    with pytest.raises(AccountRecoveryRequired):
        await migrate()
    assert tmp_paths.db_path.read_bytes() == before
    assert not list(tmp_paths.backups_dir.glob("*.db.bak"))


async def test_existing_accounts_and_signins_survive_startup(tmp_paths):
    await migrate()
    with sqlite3.connect(tmp_paths.db_path) as db:
        db.execute(
            "INSERT INTO profiles (id, alias, codex_home, created_at) "
            "VALUES ('saved','work','home','2026-01-01')"
        )
    db.close()
    auth = tmp_paths.profiles_dir / "saved" / "auth.json"
    auth.parent.mkdir()
    auth.write_bytes(b"synthetic-login")
    assert await migrate() == TARGET_VERSION
    assert auth.read_bytes() == b"synthetic-login"


async def test_pending_quota_intent_survives_manual_goal_migration(tmp_paths):
    await migrate()
    with sqlite3.connect(tmp_paths.db_path) as db:
        db.execute("ALTER TABLE pending_continuations DROP COLUMN resume_active_goal")
        db.execute("ALTER TABLE pending_continuations DROP COLUMN owner_key")
        db.execute("UPDATE schema_meta SET value='8'")
        db.execute(
            "INSERT INTO pending_continuations VALUES ('thread','turn','account','goal',1,NULL,100)"
        )
    assert await migrate() == TARGET_VERSION
    with sqlite3.connect(tmp_paths.db_path) as db:
        assert db.execute("SELECT * FROM pending_continuations").fetchall() == [
            ("thread", "turn", "account", "goal", 1, None, 100.0, 0, None)
        ]
