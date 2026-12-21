"""Versioned transactional migrations for the master identity registry."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from time import time_ns
from uuid import UUID, uuid4

from sqlalchemy.dialects.sqlite import dialect
from sqlalchemy.schema import CreateIndex, CreateTable

from ..models.master import (
    CompanyIncarnation,
    CompanyMembership,
    TrustedReauthorizationAuditEvent,
)
from .errors import DataRecoveryRequiredError


MASTER_IDENTITY_SCHEMA_VERSION = 2
_MEMBERSHIP_COLUMNS = {
    "id",
    "subject_id",
    "company_id",
    "company_generation",
    "company_generation_id",
    "active",
    "valid_from",
    "valid_until",
    "created_at",
    "deactivated_at",
}
_LEGACY_MEMBERSHIP_COLUMNS = _MEMBERSHIP_COLUMNS - {"company_generation_id"}


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _has_legacy_membership_uniqueness(conn: sqlite3.Connection) -> bool:
    for row in conn.execute('PRAGMA index_list("company_memberships")'):
        _sequence, _name, unique, _origin, partial = row
        if not unique or partial:
            continue
        index_name = row[1]
        indexed_columns = tuple(
            item[2] for item in conn.execute(f'PRAGMA index_info("{index_name}")')
        )
        if indexed_columns == ("subject_id", "company_id", "company_generation"):
            return True
    return False


def _has_legacy_audit_action_constraint(conn: sqlite3.Connection) -> bool:
    if not _table_exists(conn, "trusted_reauthorization_audit_events"):
        return False
    sql = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' "
        "AND name='trusted_reauthorization_audit_events'"
    ).fetchone()[0]
    return "ck_reauthorization_audit_action" in (sql or "").lower()


def _verify_backup(source: sqlite3.Connection, destination_path: Path) -> None:
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    destination = sqlite3.connect(destination_path)
    try:
        source.backup(destination)
        result = destination.execute("PRAGMA integrity_check").fetchone()
        if result != ("ok",):
            raise RuntimeError("SQLite backup failed integrity_check")
        for table in (
            "companies",
            "company_memberships",
            "company_capability_grants",
            "trusted_reauthorization_audit_events",
        ):
            if _table_exists(source, table) != _table_exists(destination, table):
                raise RuntimeError(f"SQLite backup is missing {table}")
            if _table_exists(source, table):
                source_count = source.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
                backup_count = destination.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
                if source_count != backup_count:
                    raise RuntimeError(f"SQLite backup row count differs for {table}")
    except Exception:
        destination.close()
        destination_path.unlink(missing_ok=True)
        raise
    else:
        destination.close()


def _create_verified_backup(
    database_path: Path,
    backup_dir: Path,
) -> Path:
    backup_path = backup_dir / f"master-a21-{time_ns()}-{uuid4().hex}.sqlite3"
    source = sqlite3.connect(database_path, timeout=5)
    try:
        _verify_backup(source, backup_path)
    except Exception as exc:
        raise DataRecoveryRequiredError(
            "Could not create and verify a WAL-aware master database backup; "
            "the identity migration was not started."
        ) from exc
    finally:
        source.close()
    return backup_path


def _validate_uuid(value: object, *, field: str, row_id: object) -> str:
    if not isinstance(value, str):
        raise DataRecoveryRequiredError(
            f"Malformed company registry UUID in {field} for row {row_id}"
        )
    try:
        canonical = str(UUID(value))
    except ValueError as exc:
        raise DataRecoveryRequiredError(
            f"Malformed company registry UUID in {field} for row {row_id}"
        ) from exc
    if canonical != value:
        raise DataRecoveryRequiredError(
            f"Noncanonical company registry UUID in {field} for row {row_id}"
        )
    return canonical


def _rebuild_memberships(conn: sqlite3.Connection) -> None:
    existing_columns = _columns(conn, "company_memberships")
    if existing_columns not in (_LEGACY_MEMBERSHIP_COLUMNS, _MEMBERSHIP_COLUMNS):
        raise DataRecoveryRequiredError(
            "The populated master company_memberships schema is incompatible "
            "with the identity migration; no membership or grant rows were changed."
        )

    ddl = str(CreateTable(CompanyMembership.__table__).compile(dialect=dialect()))
    ddl = ddl.replace(
        'CREATE TABLE company_memberships',
        'CREATE TABLE company_memberships__a21',
        1,
    )
    conn.execute(ddl)
    copy_columns = sorted(existing_columns)
    column_sql = ", ".join(f'"{column}"' for column in copy_columns)
    conn.execute(
        f"INSERT INTO company_memberships__a21 ({column_sql}) "
        f"SELECT {column_sql} FROM company_memberships"
    )
    conn.execute("DROP TABLE company_memberships")
    conn.execute(
        "ALTER TABLE company_memberships__a21 RENAME TO company_memberships"
    )


def _rebuild_reauthorization_audit(conn: sqlite3.Connection) -> None:
    table = TrustedReauthorizationAuditEvent.__table__
    ddl = str(CreateTable(table).compile(dialect=dialect()))
    conn.execute(
        ddl.replace(
            "CREATE TABLE trusted_reauthorization_audit_events",
            "CREATE TABLE trusted_reauthorization_audit_events__a21",
            1,
        )
    )
    existing_columns = _columns(conn, "trusted_reauthorization_audit_events")
    copied_columns = sorted(
        existing_columns & {column.name for column in table.columns}
    )
    column_sql = ", ".join(f'"{column}"' for column in copied_columns)
    conn.execute(
        "INSERT INTO trusted_reauthorization_audit_events__a21 "
        f"({column_sql}) SELECT {column_sql} "
        "FROM trusted_reauthorization_audit_events"
    )
    conn.execute("DROP TABLE trusted_reauthorization_audit_events")
    conn.execute(
        "ALTER TABLE trusted_reauthorization_audit_events__a21 "
        "RENAME TO trusted_reauthorization_audit_events"
    )


def _apply_identity_migration(conn: sqlite3.Connection) -> list[str]:
    if not _table_exists(conn, "companies") or not _table_exists(conn, "company_memberships"):
        raise DataRecoveryRequiredError(
            "The master identity migration requires the companies and "
            "company_memberships tables."
        )

    company_columns = _columns(conn, "companies")
    required_company_columns = {"id", "generation_id", "name", "created_at"}
    if not required_company_columns <= company_columns:
        raise DataRecoveryRequiredError(
            "The populated master companies schema is incompatible with the "
            "identity migration."
        )

    membership_columns = _columns(conn, "company_memberships")
    if not _LEGACY_MEMBERSHIP_COLUMNS <= membership_columns:
        raise DataRecoveryRequiredError(
            "The populated master company_memberships schema is incompatible "
            "with the identity migration."
        )
    if membership_columns - _MEMBERSHIP_COLUMNS:
        raise DataRecoveryRequiredError(
            "The populated master company_memberships schema has unknown "
            "columns; migration refused to discard them."
        )

    for model in (CompanyIncarnation, TrustedReauthorizationAuditEvent):
        if not _table_exists(conn, model.__tablename__):
            conn.execute(
                str(CreateTable(model.__table__).compile(dialect=dialect()))
            )
    if "memberships_revoked" not in _columns(
        conn, "trusted_reauthorization_audit_events"
    ):
        conn.execute(
            "ALTER TABLE trusted_reauthorization_audit_events "
            "ADD COLUMN memberships_revoked INTEGER"
        )
    if _has_legacy_audit_action_constraint(conn):
        _rebuild_reauthorization_audit(conn)
    for index in CompanyIncarnation.__table__.indexes:
        conn.execute(
            str(CreateIndex(index, if_not_exists=True).compile(dialect=dialect()))
        )

    changed: list[str] = []
    if "company_generation" not in company_columns:
        conn.execute(
            "ALTER TABLE companies ADD COLUMN company_generation INTEGER NOT NULL DEFAULT 1"
        )
        company_columns.add("company_generation")
        changed.append("companies.company_generation")
    if "company_generation_id" not in membership_columns:
        conn.execute(
            "ALTER TABLE company_memberships "
            "ADD COLUMN company_generation_id VARCHAR(36)"
        )
        changed.append("company_memberships.company_generation_id")

    conn.execute(
        "UPDATE companies SET company_generation=1 "
        "WHERE company_generation IS NULL"
    )
    malformed_generations = conn.execute(
        "SELECT id FROM companies WHERE typeof(company_generation) != 'integer' "
        "OR company_generation < 1"
    ).fetchall()
    if malformed_generations:
        raise DataRecoveryRequiredError(
            "The master company registry contains an invalid integer generation."
        )

    for company_id, registry_uuid, generation, created_at in conn.execute(
        "SELECT id, generation_id, company_generation, created_at FROM companies"
    ).fetchall():
        _validate_uuid(registry_uuid, field="companies.generation_id", row_id=company_id)
        existing_incarnation = conn.execute(
            "SELECT company_id, company_generation, deleted_at "
            "FROM company_incarnations WHERE registry_uuid=?",
            (registry_uuid,),
        ).fetchone()
        if existing_incarnation is not None:
            if existing_incarnation != (company_id, generation, None):
                raise DataRecoveryRequiredError(
                    "The master company registry conflicts with retained "
                    "incarnation history."
                )
            continue
        generation_collision = conn.execute(
            "SELECT registry_uuid FROM company_incarnations "
            "WHERE company_id=? AND company_generation=?",
            (company_id, generation),
        ).fetchone()
        if generation_collision is not None:
            raise DataRecoveryRequiredError(
                "The master company integer generation conflicts with retained "
                "incarnation history."
            )
        conn.execute(
            "INSERT INTO company_incarnations "
            "(registry_uuid, company_id, company_generation, created_at, deleted_at) "
            "VALUES (?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP), NULL)",
            (registry_uuid, company_id, generation, created_at),
        )

    for membership_id, registry_uuid in conn.execute(
        "SELECT id, company_generation_id FROM company_memberships "
        "WHERE company_generation_id IS NOT NULL"
    ).fetchall():
        _validate_uuid(
            registry_uuid,
            field="company_memberships.company_generation_id",
            row_id=membership_id,
        )

    if _has_legacy_membership_uniqueness(conn):
        _rebuild_memberships(conn)
        changed.append("rebuild:company_memberships")

    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS companies_company_generation_required_insert "
        "BEFORE INSERT ON companies WHEN NEW.company_generation IS NULL "
        "OR typeof(NEW.company_generation) != 'integer' OR NEW.company_generation < 1 "
        "BEGIN SELECT RAISE(ABORT, 'company integer generation is required'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS companies_company_generation_sequence_insert "
        "BEFORE INSERT ON companies WHEN EXISTS (SELECT 1 FROM company_incarnations "
        "WHERE company_id = NEW.id) AND NEW.company_generation != ("
        "SELECT MAX(company_generation) + 1 FROM company_incarnations "
        "WHERE company_id = NEW.id) "
        "BEGIN SELECT RAISE(ABORT, 'company integer generation must advance from retained history'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS companies_company_generation_immutable "
        "BEFORE UPDATE OF company_generation ON companies "
        "WHEN NEW.company_generation IS NOT OLD.company_generation "
        "BEGIN SELECT RAISE(ABORT, 'company integer generation is immutable'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS company_incarnations_identity_immutable "
        "BEFORE UPDATE ON company_incarnations "
        "WHEN NEW.registry_uuid IS NOT OLD.registry_uuid "
        "OR NEW.company_id IS NOT OLD.company_id "
        "OR NEW.company_generation IS NOT OLD.company_generation "
        "OR NEW.created_at IS NOT OLD.created_at "
        "OR (OLD.deleted_at IS NOT NULL AND NEW.deleted_at IS NOT OLD.deleted_at) "
        "OR (OLD.deleted_at IS NULL AND NEW.deleted_at IS NOT NULL "
        "AND NEW.deleted_at < OLD.created_at) "
        "BEGIN SELECT RAISE(ABORT, 'company incarnation identity is immutable'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS company_incarnations_no_delete "
        "BEFORE DELETE ON company_incarnations "
        "BEGIN SELECT RAISE(ABORT, 'company incarnation history cannot be deleted'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS reauthorization_audit_no_update "
        "BEFORE UPDATE ON trusted_reauthorization_audit_events "
        "BEGIN SELECT RAISE(ABORT, 'reauthorization audit evidence is append-only'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS reauthorization_audit_no_delete "
        "BEFORE DELETE ON trusted_reauthorization_audit_events "
        "BEGIN SELECT RAISE(ABORT, 'reauthorization audit evidence is append-only'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS reauthorization_audit_insert_guard "
        "BEFORE INSERT ON trusted_reauthorization_audit_events "
        "WHEN NEW.action NOT IN ('membership_reauthorized', 'company_deleted', "
        "'company_delete_cleanup_failed') OR NEW.reason NOT IN "
        "('trusted_reauthorization', 'company_deletion_confirmed', "
        "'post_commit_cleanup_failed') OR "
        "(NEW.action='membership_reauthorized' AND NEW.reason!='trusted_reauthorization') OR "
        "(NEW.action='company_deleted' AND (NEW.reason!='company_deletion_confirmed' "
        "OR NEW.actor_subject_id!='system:company-lifecycle' "
        "OR NEW.subject_id!='system:company-lifecycle')) OR "
        "(NEW.action='company_delete_cleanup_failed' AND (NEW.reason!='post_commit_cleanup_failed' "
        "OR NEW.actor_subject_id!='system:company-lifecycle' "
        "OR NEW.subject_id!='system:company-lifecycle')) OR "
        "NEW.memberships_revoked IS NULL OR typeof(NEW.memberships_revoked)!='integer' "
        "OR NEW.memberships_revoked<0 "
        "BEGIN SELECT RAISE(ABORT, 'security audit event type or reason code is invalid'); END"
    )

    conn.execute(
        f"PRAGMA user_version = {MASTER_IDENTITY_SCHEMA_VERSION}"
    )
    violations = conn.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        raise DataRecoveryRequiredError(
            "The master identity migration would leave broken foreign-key "
            "references; transaction rolled back."
        )
    return changed


def migrate_master_identity_registry(
    database_path: Path,
    backup_directory: Path,
) -> list[str]:
    """Install the A2.1 identity schema with atomic DDL and a verified backup."""

    conn = sqlite3.connect(database_path, timeout=5, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > MASTER_IDENTITY_SCHEMA_VERSION:
            raise DataRecoveryRequiredError(
                f"Master identity schema version {version} is newer than this application supports."
            )
        if version == MASTER_IDENTITY_SCHEMA_VERSION:
            if (
                not _table_exists(conn, "company_incarnations")
                or not _table_exists(conn, "trusted_reauthorization_audit_events")
                or "company_generation" not in _columns(conn, "companies")
                or "company_generation_id" not in _columns(conn, "company_memberships")
                or "memberships_revoked"
                not in _columns(conn, "trusted_reauthorization_audit_events")
            ):
                raise DataRecoveryRequiredError(
                    "The master identity schema version is marked installed but "
                    "required identity tables or columns are missing."
                )
            conn.rollback()
            return []

        populated_rebuild = (
            _table_exists(conn, "company_memberships")
            and conn.execute("SELECT count(*) FROM company_memberships").fetchone()[0] > 0
            and _has_legacy_membership_uniqueness(conn)
        ) or (
            _table_exists(conn, "trusted_reauthorization_audit_events")
            and conn.execute(
                "SELECT count(*) FROM trusted_reauthorization_audit_events"
            ).fetchone()[0] > 0
            and _has_legacy_audit_action_constraint(conn)
        )
        backup_path = (
            _create_verified_backup(database_path, backup_directory)
            if populated_rebuild
            else None
        )
        try:
            changed = _apply_identity_migration(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        conn.execute("PRAGMA foreign_keys = ON")

        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise DataRecoveryRequiredError(
                "The migrated master registry failed foreign-key validation."
            )
        if backup_path is not None:
            changed.insert(0, f"backup:{backup_path.name}")
        return changed
    finally:
        if conn.in_transaction:
            conn.rollback()
        conn.close()