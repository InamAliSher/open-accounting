from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.base import MasterBase
from app.db import master as master_db
from app.db import master_migrations
from app.models.master import (
    AuthenticatedSubject,
    Company,
    CompanyCapabilityGrant,
    CompanyIncarnation,
    CompanyMembership,
    TrustedReauthorizationAuditEvent,
)
from app.services.authorization import (
    AuthenticatedPrincipal,
    CompanyContext,
    LegacyMembershipBindingError,
    resolve_company_principal,
)
from app.services.trusted_reauthorization import (
    MissingTrustedReauthorizationActorError,
    TrustedReauthorizationError,
    TrustedReauthorizationUnavailableError,
    TrustedReauthorizationContext,
    UntrustedReauthorizationActorError,
    reauthorize_company_membership,
    validate_reauthorization_reason_code,
)


REGISTRY_UUID = "11111111-1111-4111-8111-111111111111"
OTHER_REGISTRY_UUID = "22222222-2222-4222-8222-222222222222"
BASE_TIME = datetime(2026, 1, 1, tzinfo=UTC)
REAUTH_TIME = datetime(2026, 1, 2, tzinfo=UTC)


@pytest.fixture
def authority(tmp_path, monkeypatch):
    data_dir = tmp_path / "isolated-master"
    data_dir.mkdir()
    database_path = data_dir / "master.db"
    engine = create_engine(
        f"sqlite:///{database_path}",
        future=True,
        connect_args={"check_same_thread": False, "timeout": 5},
    )

    @event.listens_for(engine, "connect")
    def _enable_sqlite_safety(connection, _):
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA busy_timeout = 5000")

    MasterBase.metadata.create_all(engine)
    monkeypatch.setattr(
        master_db,
        "settings",
        SimpleNamespace(data_dir=data_dir, master_db_path=database_path),
    )
    monkeypatch.setattr(master_db, "master_engine", engine)
    monkeypatch.setattr(master_db, "_master_initialised", False)
    with Session(engine) as session:
        session.add(
            Company(
                id="c1",
                generation_id=REGISTRY_UUID,
                company_generation=1,
                name="Synthetic Books",
            )
        )
        session.add_all(
            [
                AuthenticatedSubject(
                    subject_id=subject_id,
                    authentication_method="internal_adapter",
                    provider_subject=subject_id,
                    active=True,
                    credential_version=0,
                    created_at=BASE_TIME,
                    deactivated_at=None,
                )
                for subject_id in ("operator-1", "member-1")
            ]
        )
        session.commit()
    master_db.init_master_db()
    yield engine, database_path, data_dir
    engine.dispose()


def _reauthorize(session, **overrides):
    arguments = {
        "authorization_context": None,
        "subject_id": "member-1",
        "company_id": "c1",
        "company_generation": 1,
        "registry_uuid": REGISTRY_UUID,
        "capabilities": ("allocation_review_propose", "allocation_review_decide"),
        "reason_code": "trusted_reauthorization",
        "authorized_at": REAUTH_TIME,
    }
    arguments.update(overrides)
    return reauthorize_company_membership(session, **arguments)


def test_reauthorization_fails_closed_without_a2_2_actor_and_mutates_nothing(authority):
    engine, _, _ = authority
    with Session(engine, autoflush=False) as session:
        with pytest.raises(MissingTrustedReauthorizationActorError):
            _reauthorize(session)
        assert session.execute(select(CompanyMembership)).scalars().all() == []
        assert session.execute(select(CompanyCapabilityGrant)).scalars().all() == []
        assert session.execute(select(TrustedReauthorizationAuditEvent)).scalars().all() == []


def test_legacy_membership_remains_non_authoritative_when_reauthorization_is_disabled(authority):
    engine, _, _ = authority
    with Session(engine, autoflush=False) as session:
        legacy = CompanyMembership(
            subject_id="member-1",
            company_id="c1",
            company_generation=1,
            company_generation_id=None,
            active=True,
            valid_from=BASE_TIME,
            valid_until=None,
            created_at=BASE_TIME,
            deactivated_at=None,
        )
        session.add(legacy)
        session.flush()
        old_grant = CompanyCapabilityGrant(
            membership_id=legacy.id,
            capability="allocation_review_propose",
            active=True,
            valid_from=BASE_TIME,
            valid_until=None,
            created_at=BASE_TIME,
            revoked_at=None,
        )
        session.add(old_grant)
        session.commit()

        principal = AuthenticatedPrincipal("member-1", "internal_adapter", REAUTH_TIME)
        with pytest.raises(LegacyMembershipBindingError):
            resolve_company_principal(
                session,
                principal,
                CompanyContext("c1", 1, REGISTRY_UUID),
                "allocation_review_propose",
                REAUTH_TIME,
            )

        with pytest.raises(MissingTrustedReauthorizationActorError):
            _reauthorize(session)
        session.rollback()
        session.refresh(legacy)
        session.refresh(old_grant)
        assert legacy.company_generation_id is None
        assert legacy.active is True
        assert legacy.deactivated_at is None
        assert old_grant.active is True
        assert session.execute(select(CompanyMembership)).scalars().all() == [legacy]
        assert session.execute(select(TrustedReauthorizationAuditEvent)).scalars().all() == []


def test_forged_inactive_and_revoked_actor_contexts_are_rejected(authority):
    engine, _, _ = authority
    with Session(engine, autoflush=False) as session:
        contexts = (
            "operator-1",
            {"subject_id": "operator-1", "active": True},
            SimpleNamespace(subject_id="operator-1", active=True),
            SimpleNamespace(subject_id="operator-1", active=False),
            SimpleNamespace(subject_id="operator-1", active=True, revoked=True),
        )
        for context in contexts:
            with pytest.raises(UntrustedReauthorizationActorError):
                _reauthorize(session, authorization_context=context)
        assert session.execute(select(CompanyMembership)).scalars().all() == []
        assert session.execute(select(TrustedReauthorizationAuditEvent)).scalars().all() == []


def test_fabricated_trusted_context_still_cannot_authorize_before_a2_2(authority):
    engine, _, _ = authority
    forged_context = object.__new__(TrustedReauthorizationContext)
    with Session(engine, autoflush=False) as session:
        with pytest.raises(TrustedReauthorizationUnavailableError):
            _reauthorize(session, authorization_context=forged_context)
        assert session.execute(select(CompanyMembership)).scalars().all() == []
        assert session.execute(select(CompanyCapabilityGrant)).scalars().all() == []
        assert session.execute(select(TrustedReauthorizationAuditEvent)).scalars().all() == []


def test_company_identity_mismatches_and_self_grant_escalation_fail_closed(authority):
    engine, _, _ = authority
    with Session(engine, autoflush=False) as session:
        forged_actor = SimpleNamespace(subject_id="member-1", capability="allocation_review_decide")
        for arguments in (
            {"company_id": "other"},
            {"registry_uuid": OTHER_REGISTRY_UUID},
            {"company_generation": 2},
            {"subject_id": "operator-1"},
        ):
            with pytest.raises(UntrustedReauthorizationActorError):
                _reauthorize(session, authorization_context=forged_actor, **arguments)
        with pytest.raises(TrustedReauthorizationError, match="execution authority"):
            _reauthorize(
                session,
                authorization_context=forged_actor,
                capabilities=("allocation_review_execute",),
            )
        with pytest.raises(TypeError):
            reauthorize_company_membership(
                session,
                authorized_by_subject_id="operator-1",
            )
        with pytest.raises(TypeError, match="authorized_by_subject_id"):
            reauthorize_company_membership(
                session,
                authorization_context=None,
                subject_id="member-1",
                company_id="c1",
                company_generation=1,
                registry_uuid=REGISTRY_UUID,
                capabilities=("allocation_review_propose",),
                reason_code="trusted_reauthorization",
                authorized_at=REAUTH_TIME,
                authorized_by_subject_id="forged-operator",
            )
        assert session.execute(select(CompanyMembership)).scalars().all() == []
        assert session.execute(select(CompanyCapabilityGrant)).scalars().all() == []
        assert session.execute(select(TrustedReauthorizationAuditEvent)).scalars().all() == []


def test_allowlisted_reauthorization_reason_codes_only():
    assert validate_reauthorization_reason_code("trusted_reauthorization") == (
        "trusted_reauthorization"
    )
    with pytest.raises(TrustedReauthorizationError, match="reason_code"):
        validate_reauthorization_reason_code("Approved by the trusted operator")


def test_arbitrary_audit_reason_is_rejected_by_database(authority):
    engine, _, _ = authority
    with Session(engine) as session:
        session.add(
            TrustedReauthorizationAuditEvent(
                action="company_deleted",
                actor_subject_id="system:company-lifecycle",
                subject_id="system:company-lifecycle",
                company_id="c1",
                company_generation=1,
                registry_uuid=REGISTRY_UUID,
                capabilities_json="[]",
                reason_code="raw request text containing private details",
                created_at=REAUTH_TIME,
                memberships_revoked=0,
            )
        )
        with pytest.raises(IntegrityError, match="reason code is invalid"):
            session.commit()
        session.rollback()
        assert session.execute(select(TrustedReauthorizationAuditEvent)).scalars().all() == []


def test_concurrent_reauthorization_attempts_fail_closed_without_actor_source(authority):
    engine, _, _ = authority
    barrier = Barrier(2)

    def attempt():
        barrier.wait()
        with Session(engine, autoflush=False) as session:
            try:
                _reauthorize(session)
            except MissingTrustedReauthorizationActorError:
                return "disabled"

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: attempt(), range(2)))
    assert results == ["disabled", "disabled"]
    with Session(engine) as session:
        assert session.execute(select(CompanyMembership)).scalars().all() == []
        assert session.execute(select(TrustedReauthorizationAuditEvent)).scalars().all() == []


def test_reauthorization_audit_is_append_only(authority):
    engine, _, _ = authority
    with Session(engine) as session:
        event = TrustedReauthorizationAuditEvent(
            action="company_deleted",
            actor_subject_id="system:company-lifecycle",
            subject_id="system:company-lifecycle",
            company_id="c1",
            company_generation=1,
            registry_uuid=REGISTRY_UUID,
            capabilities_json="[]",
            reason_code="company_deletion_confirmed",
            created_at=REAUTH_TIME,
            memberships_revoked=0,
        )
        session.add(event)
        session.commit()
        audit_id = session.execute(
            select(TrustedReauthorizationAuditEvent.id)
        ).scalar_one()
        with pytest.raises(IntegrityError, match="append-only"):
            session.execute(
                text(
                    "UPDATE trusted_reauthorization_audit_events "
                    "SET reason='tampered' WHERE id=:id"
                ),
                {"id": audit_id},
            )
            session.commit()
        session.rollback()
        with pytest.raises(IntegrityError, match="append-only"):
            session.execute(
                text("DELETE FROM trusted_reauthorization_audit_events WHERE id=:id"),
                {"id": audit_id},
            )
            session.commit()
        session.rollback()
        assert session.get(TrustedReauthorizationAuditEvent, audit_id).reason_code == (
            "company_deletion_confirmed"
        )


def test_verified_membership_uuid_binding_cannot_be_rewritten(authority):
    engine, _, _ = authority
    with Session(engine) as session:
        membership = CompanyMembership(
            subject_id="member-1",
            company_id="c1",
            company_generation=1,
            company_generation_id=REGISTRY_UUID,
            active=True,
            valid_from=BASE_TIME,
            created_at=BASE_TIME,
        )
        session.add(membership)
        session.commit()
        with pytest.raises(IntegrityError, match="identity is immutable"):
            session.execute(
                text(
                    "UPDATE company_memberships SET company_generation_id=:uuid "
                    "WHERE id=:id"
                ),
                {"uuid": OTHER_REGISTRY_UUID, "id": membership.id},
            )
            session.commit()
        session.rollback()
        membership = session.get(CompanyMembership, membership.id)
        assert membership.company_generation_id == REGISTRY_UUID


def _make_legacy_master(database_path):
    conn = sqlite3.connect(database_path)
    conn.executescript(
        """
        CREATE TABLE companies (
            id VARCHAR(32) PRIMARY KEY,
            generation_id VARCHAR(36) NOT NULL,
            name VARCHAR(200) NOT NULL,
            created_at DATETIME NOT NULL
        );
        INSERT INTO companies VALUES (
            'c1', '11111111-1111-4111-8111-111111111111',
            'Synthetic legacy books', '2026-01-01 00:00:00.000000'
        );
        CREATE TABLE company_memberships (
            id INTEGER PRIMARY KEY,
            subject_id VARCHAR(128) NOT NULL,
            company_id VARCHAR(32) NOT NULL,
            company_generation INTEGER NOT NULL,
            active BOOLEAN NOT NULL,
            valid_from DATETIME NOT NULL,
            valid_until DATETIME,
            created_at DATETIME NOT NULL,
            deactivated_at DATETIME,
            UNIQUE(subject_id, company_id, company_generation)
        );
        INSERT INTO company_memberships VALUES (
            41, 'member-1', 'c1', 1, 1,
            '2026-01-01 00:00:00.000000', NULL,
            '2026-01-01 00:00:00.000000', NULL
        );
        """
    )
    conn.close()

    engine = create_engine(f"sqlite:///{database_path}", future=True)
    MasterBase.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE trusted_reauthorization_audit_events")
        conn.exec_driver_sql("DROP TABLE company_incarnations")
        conn.execute(
            text(
                "INSERT INTO authenticated_subjects "
                "(subject_id, authentication_method, provider_subject, active, "
                "credential_version, created_at) "
                "VALUES ('member-1', 'internal_adapter', 'member-1', 1, 0, "
                "'2026-01-01 00:00:00.000000')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO company_capability_grants "
                "(id, membership_id, capability, active, valid_from, created_at) "
                "VALUES (73, 41, 'allocation_review_propose', 1, "
                "'2026-01-01 00:00:00.000000', '2026-01-01 00:00:00.000000')"
            )
        )
    engine.dispose()


def test_populated_legacy_migration_backs_up_preserves_rows_and_reruns(tmp_path):
    database_path = tmp_path / "legacy-master.db"
    backup_dir = tmp_path / "backups"
    _make_legacy_master(database_path)

    changed = master_migrations.migrate_master_identity_registry(database_path, backup_dir)
    assert any(value.startswith("backup:") for value in changed)
    backups = list(backup_dir.glob("master-a21-*.sqlite3"))
    assert len(backups) == 1
    with sqlite3.connect(database_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert conn.execute(
            "SELECT id, company_generation, generation_id FROM companies"
        ).fetchone() == ("c1", 1, "11111111-1111-4111-8111-111111111111")
        assert conn.execute(
            "SELECT id, company_generation_id FROM company_memberships"
        ).fetchone() == (41, None)
        assert conn.execute(
            "SELECT id, membership_id FROM company_capability_grants"
        ).fetchone() == (73, 41)
        assert conn.execute(
            "SELECT subject_id FROM authenticated_subjects"
        ).fetchone() == ("member-1",)
        assert conn.execute(
            "SELECT registry_uuid FROM company_incarnations"
        ).fetchone() == ("11111111-1111-4111-8111-111111111111",)
    with sqlite3.connect(backups[0]) as backup:
        assert backup.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert backup.execute("SELECT id FROM company_memberships").fetchone() == (41,)

    assert master_migrations.migrate_master_identity_registry(database_path, backup_dir) == []


def test_version_one_audit_migration_preserves_historical_rows_and_ids(tmp_path):
    database_path = tmp_path / "legacy-audit-master.db"
    backup_dir = tmp_path / "backups"
    _make_legacy_master(database_path)
    with sqlite3.connect(database_path) as conn:
        conn.executescript(
            """
            CREATE TABLE trusted_reauthorization_audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action VARCHAR(50) NOT NULL,
                actor_subject_id VARCHAR(128) NOT NULL,
                subject_id VARCHAR(128) NOT NULL,
                company_id VARCHAR(32) NOT NULL,
                company_generation INTEGER NOT NULL,
                registry_uuid VARCHAR(36) NOT NULL,
                capabilities_json TEXT NOT NULL,
                reason VARCHAR(1000) NOT NULL,
                created_at DATETIME NOT NULL,
                CONSTRAINT ck_reauthorization_audit_action
                    CHECK (action = 'membership_reauthorized'),
                CONSTRAINT ck_reauthorization_audit_generation_positive
                    CHECK (company_generation >= 1),
                CONSTRAINT ck_reauthorization_audit_reason_nonblank
                    CHECK (length(trim(reason)) > 0),
                CONSTRAINT ck_reauthorization_audit_uuid_length
                    CHECK (length(registry_uuid) = 36)
            );
            INSERT INTO trusted_reauthorization_audit_events VALUES (
                17, 'membership_reauthorized', 'operator-old', 'member-1', 'c1', 1,
                '11111111-1111-4111-8111-111111111111',
                '["allocation_review_propose"]', 'Historical free text retained',
                '2026-01-02 00:00:00.000000'
            );
            """
        )

    changed = master_migrations.migrate_master_identity_registry(database_path, backup_dir)
    assert any(value.startswith("backup:") for value in changed)
    with sqlite3.connect(database_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert conn.execute(
            "SELECT id, action, actor_subject_id, company_id, company_generation, "
            "registry_uuid, reason, memberships_revoked "
            "FROM trusted_reauthorization_audit_events"
        ).fetchone() == (
            17,
            "membership_reauthorized",
            "operator-old",
            "c1",
            1,
            REGISTRY_UUID,
            "Historical free text retained",
            None,
        )
    with sqlite3.connect(next(backup_dir.glob("master-a21-*.sqlite3"))) as backup:
        assert backup.execute(
            "SELECT id, reason FROM trusted_reauthorization_audit_events"
        ).fetchone() == (17, "Historical free text retained")


def test_populated_master_migration_failure_rolls_back_schema_and_data(tmp_path, monkeypatch):
    database_path = tmp_path / "rollback-master.db"
    backup_dir = tmp_path / "backups"
    _make_legacy_master(database_path)
    real_apply = master_migrations._apply_identity_migration

    def fail_after_schema_work(conn):
        real_apply(conn)
        raise RuntimeError("synthetic migration interruption")

    monkeypatch.setattr(master_migrations, "_apply_identity_migration", fail_after_schema_work)
    with pytest.raises(RuntimeError, match="synthetic migration interruption"):
        master_migrations.migrate_master_identity_registry(database_path, backup_dir)

    with sqlite3.connect(database_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert "company_generation" not in {
            row[1] for row in conn.execute("PRAGMA table_info(companies)")
        }
        assert "company_generation_id" not in {
            row[1] for row in conn.execute("PRAGMA table_info(company_memberships)")
        }
        assert conn.execute("SELECT id FROM company_memberships").fetchone() == (41,)
        assert conn.execute(
            "SELECT id, membership_id FROM company_capability_grants"
        ).fetchone() == (73, 41)
        assert conn.execute(
            "SELECT subject_id FROM authenticated_subjects"
        ).fetchone() == ("member-1",)
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('company_incarnations', 'trusted_reauthorization_audit_events')"
        ).fetchall() == []
    assert len(list(backup_dir.glob("master-a21-*.sqlite3"))) == 1


def test_populated_master_migration_refuses_conflicting_incarnation_history(tmp_path):
    database_path = tmp_path / "ambiguous-master.db"
    backup_dir = tmp_path / "backups"
    _make_legacy_master(database_path)
    with sqlite3.connect(database_path) as conn:
        conn.execute(
            "CREATE TABLE company_incarnations ("
            "registry_uuid TEXT PRIMARY KEY, company_id TEXT NOT NULL, "
            "company_generation INTEGER NOT NULL, created_at DATETIME NOT NULL, "
            "deleted_at DATETIME)"
        )
        conn.execute(
            "INSERT INTO company_incarnations VALUES (?, ?, ?, ?, NULL)",
            (REGISTRY_UUID, "other-company", 1, "2025-01-01 00:00:00.000000"),
        )

    from app.db.errors import DataRecoveryRequiredError

    with pytest.raises(DataRecoveryRequiredError, match="conflicts with retained"):
        master_migrations.migrate_master_identity_registry(database_path, backup_dir)
    with sqlite3.connect(database_path) as conn:
        assert "company_generation" not in {
            row[1] for row in conn.execute("PRAGMA table_info(companies)")
        }
        assert conn.execute("SELECT id FROM company_memberships").fetchone() == (41,)
    assert len(list(backup_dir.glob("master-a21-*.sqlite3"))) == 1


def test_populated_rebuild_fails_closed_when_verified_backup_is_unavailable(
    tmp_path, monkeypatch
):
    database_path = tmp_path / "no-backup-master.db"
    backup_dir = tmp_path / "backups"
    _make_legacy_master(database_path)

    def fail_backup(*_args, **_kwargs):
        raise RuntimeError("synthetic backup verification failure")

    monkeypatch.setattr(master_migrations, "_verify_backup", fail_backup)
    from app.db.errors import DataRecoveryRequiredError

    with pytest.raises(DataRecoveryRequiredError, match="create and verify a WAL-aware master"):
        master_migrations.migrate_master_identity_registry(database_path, backup_dir)
    with sqlite3.connect(database_path) as conn:
        assert "company_generation" not in {
            row[1] for row in conn.execute("PRAGMA table_info(companies)")
        }
        assert "company_generation_id" not in {
            row[1] for row in conn.execute("PRAGMA table_info(company_memberships)")
        }
        assert conn.execute("SELECT id FROM company_memberships").fetchone() == (41,)
    assert list(backup_dir.glob("master-a21-*.sqlite3")) == []