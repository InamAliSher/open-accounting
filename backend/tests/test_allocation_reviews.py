from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from decimal import Decimal
from threading import Barrier

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.base import CompanyBase
from app.db.company import begin_sqlite_immediate
from app.db.errors import DataRecoveryRequiredError
from app.db.migrations import run_company_migrations
from app.models.company import AllocationHistoryBaselineFinalization
from app.services.allocation_batches import _MISSING_LOCK_CONTEXT, prepare_allocation_intent
from app.services.allocation_history import capture_legacy_allocation_baseline
from app.services.allocation_reviews import (
    DuplicateProposalIntentError,
    ProposalIdempotencyConflictError,
    ProposalIntegrityError,
    AllocationReviewProposalWriteError,
    create_allocation_review_proposal,
)
from app.services import allocation_reviews as allocation_reviews_service
from app.services.authorization import AuthorizedCompanyPrincipal, AuthenticatedPrincipal, CompanyContext


@pytest.fixture(autouse=True)
def fixed_proposal_clock(monkeypatch):
    monkeypatch.setattr(
        allocation_reviews_service,
        "_utc_now",
        lambda: datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC),
    )


@pytest.fixture
def company_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'books.db'}", future=True)

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_connection, _):
        dbapi_connection.execute("PRAGMA foreign_keys = ON")

    CompanyBase.metadata.create_all(engine)
    run_company_migrations(engine)

    with Session(engine) as session:
        session.execute(
            text(
                "INSERT INTO accounts (id, code, name, type, is_gst, active) "
                "VALUES (1, '1000', 'Cash', 'ASSET', 0, 1), "
                "(2, '2000', 'Payables', 'LIABILITY', 0, 1), "
                "(3, '2200', 'GST clearing', 'LIABILITY', 1, 1)"
            )
        )
        session.execute(
            text(
                "INSERT INTO bank_accounts (id, name, opening_balance, is_active) "
                "VALUES (1, 'Bank', 0, 1)"
            )
        )
        session.execute(
            text(
                "INSERT INTO contacts (id, kind, name, active, created_at) "
                "VALUES (1, 'supplier', 'Acme', 1, '2026-01-01 00:00:00')"
            )
        )
        session.execute(
            text(
                "INSERT INTO invoices (id, direction, contact_id, invoice_number, issue_date, "
                "currency, subtotal, gst_amount, total, gst_inclusive, status, paid_amount, "
                "source, created_at, updated_at) "
                "VALUES (1, 'AP', 1, 'INV-1', '2026-01-01', 'AUD', 10, 1, 11, 1, 'draft', 0, "
                "'manual', '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
            )
        )
        session.execute(
            text(
                "INSERT INTO bank_transactions (id, bank_account_id, direction, amount, occurred_at, "
                "gst_amount, tax_code, unapplied_amount) "
                "VALUES (10, 1, 'out', '12.00', '2026-02-01', '1.00', 'standard', 0)"
            )
        )
        session.execute(
            text(
                "INSERT INTO invoice_payment_allocations (id, bank_transaction_id, invoice_id, amount, gst_amount, created_at) "
                "VALUES (100, 10, 1, '11.00', '1.00', '2026-02-01 00:00:00')"
            )
        )
        session.execute(
            text(
                "INSERT INTO invoice_payment_tax_components (id, allocation_id, tax_code, gross_amount, gst_amount) "
                "VALUES (101, 100, 'standard', '11.00', '1.00')"
            )
        )
        session.commit()

        baseline = capture_legacy_allocation_baseline(
            session,
            bank_transaction_id=10,
            observed_at=datetime(2026, 2, 2, 9, 30, tzinfo=UTC),
        )
        assert baseline.status == "complete"
        session.commit()
    yield engine
    engine.dispose()


def test_prepare_allocation_intent_requires_lock_context_and_normalizes_lines(company_db):
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        with pytest.raises(ValueError, match="books_locked_through is required"):
            prepare_allocation_intent(
                db=session,
                bank_transaction_id=10,
                operation="allocation_correction",
                effective_date=date(2026, 2, 1),
                expected_prior_version=0,
                lines=[{"source_kind": "bill", "invoice_or_bill_id": 1, "gross_cents": 1100, "gst_cents": 100, "tax_components": [("standard", 1100, 100)]}],
                residual_cents=100,
                residual_account_id=2,
                baseline_finalization_id=1,
                books_locked_through=_MISSING_LOCK_CONTEXT,
                knowledge_as_of=datetime(2026, 2, 3, tzinfo=UTC),
            )

        prepared = prepare_allocation_intent(
            db=session,
            bank_transaction_id=10,
            operation="allocation_correction",
            effective_date=date(2026, 2, 1),
            expected_prior_version=0,
            lines=[{"source_kind": "bill", "invoice_or_bill_id": 1, "gross_cents": 1100, "gst_cents": 100, "tax_components": [("standard", 1100, 100)]}],
            residual_cents=100,
            residual_account_id=2,
            baseline_finalization_id=1,
            books_locked_through=date(2026, 1, 31),
            knowledge_as_of=datetime(2026, 2, 3, tzinfo=UTC),
        )
        assert prepared.operation == "allocation_correction"
        assert prepared.bank_cash_snapshot_cents == 1200
        assert prepared.requested_after_vector == (('bill', 'standard', 1100, 100),)
        assert prepared.before_vector == (('bill', 'standard', 1100, 100),)
        assert prepared.vector_diff == ()


def test_create_allocation_review_proposal_creates_immutable_proposal(company_db):
    proposer = AuthorizedCompanyPrincipal(
        subject_id="subject-123",
        company_id="c1",
        company_generation=1,
        membership_id=7,
        capability="allocation_review_propose",
        authorization_at=datetime(2026, 1, 2, tzinfo=UTC),
    )
    assert type(proposer) is AuthorizedCompanyPrincipal

    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        result = create_allocation_review_proposal(
            session,
            authorized_proposer=proposer,
            company_context=CompanyContext("c1", 1),
            bank_transaction_id=10,
            operation="allocation_correction",
            effective_date=date(2026, 2, 1),
            expected_prior_version=0,
            lines=[{"source_kind": "bill", "invoice_or_bill_id": 1, "gross_cents": 1100, "gst_cents": 100, "tax_components": [("standard", 1100, 100)]}],
            residual_cents=100,
            residual_account_id=2,
            baseline_finalization_id=1,
            books_locked_through=date(2026, 1, 31),
            evidence_reference="https://example.test/ev/1",
            evidence_digest="a" * 64,
            evidence_bytes=None,
            reason="Need to adjust an allocation.",
            idempotency_key="proposal-key-1",
        )

        assert result.proposal_id > 0
        assert result.expected_prior_version == 0
        assert len(result.intent_hash) == 64
        assert len(result.proposal_hash) == 64
        assert result.replayed is False
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_proposals")).scalar_one() == 1
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_proposal_lines")).scalar_one() == 1
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_proposal_tax_components")).scalar_one() == 1
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_proposal_finalizations")).scalar_one() == 1

        replay = create_allocation_review_proposal(
            session,
            authorized_proposer=proposer,
            company_context=CompanyContext("c1", 1),
            bank_transaction_id=10,
            operation="allocation_correction",
            effective_date=date(2026, 2, 1),
            expected_prior_version=0,
            lines=[{"source_kind": "bill", "invoice_or_bill_id": 1, "gross_cents": 1100, "gst_cents": 100, "tax_components": [("standard", 1100, 100)]}],
            residual_cents=100,
            residual_account_id=2,
            baseline_finalization_id=1,
            books_locked_through=date(2026, 1, 31),
            evidence_reference="https://example.test/ev/1",
            evidence_digest="a" * 64,
            evidence_bytes=None,
            reason="Need to adjust an allocation.",
            idempotency_key="proposal-key-1",
        )
        assert replay.replayed is True
        assert replay.proposal_id == result.proposal_id


def _valid_propose_principal():
    return AuthorizedCompanyPrincipal(
        subject_id="subject-123",
        company_id="c1",
        company_generation=1,
        membership_id=7,
        capability="allocation_review_propose",
        authorization_at=datetime(2026, 1, 2, tzinfo=UTC),
    )


def _create_kwargs(principal, **overrides):
    values = {
        "authorized_proposer": principal,
        "company_context": CompanyContext("c1", 1),
        "bank_transaction_id": 10,
        "operation": "allocation_correction",
        "effective_date": date(2026, 2, 1),
        "expected_prior_version": 0,
        "lines": [{"source_kind": "bill", "invoice_or_bill_id": 1, "gross_cents": 1100, "gst_cents": 100, "tax_components": [("standard", 1100, 100)]}],
        "residual_cents": 100,
        "residual_account_id": 2,
        "baseline_finalization_id": 1,
        "books_locked_through": date(2026, 1, 31),
        "evidence_reference": "https://example.test/ev/1",
        "evidence_digest": "a" * 64,
        "evidence_bytes": None,
        "reason": "Need to adjust an allocation.",
        "idempotency_key": "proposal-key",
    }
    values.update(overrides)
    return values


@pytest.mark.parametrize("principal", [None, {}, object(), "subject-123"])
def test_proposal_rejects_missing_or_lookalike_principals(company_db, principal):
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        with pytest.raises(ValueError):
            create_allocation_review_proposal(session, **_create_kwargs(principal))


def test_proposal_rejects_principal_subclasses(company_db):
    class DerivedPrincipal(AuthorizedCompanyPrincipal):
        pass

    base = _valid_propose_principal()
    principal = DerivedPrincipal(
        subject_id=base.subject_id,
        company_id=base.company_id,
        company_generation=base.company_generation,
        membership_id=base.membership_id,
        capability=base.capability,
        authorization_at=base.authorization_at,
    )
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        with pytest.raises(ValueError, match="AuthorizedCompanyPrincipal"):
            create_allocation_review_proposal(session, **_create_kwargs(principal))


def test_proposal_rejects_attribute_lookalike_principal(company_db):
    class PrincipalLookalike:
        subject_id = "subject-123"
        company_id = "c1"
        company_generation = 1
        membership_id = 7
        capability = "allocation_review_propose"
        authorization_at = datetime(2026, 1, 2, tzinfo=UTC)

    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        with pytest.raises(ValueError, match="AuthorizedCompanyPrincipal"):
            create_allocation_review_proposal(
                session, **_create_kwargs(PrincipalLookalike())
            )


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"capability": "allocation_review_decide"}, "capability"),
        ({"company_id": "other"}, "company mismatch"),
        ({"company_generation": 2}, "generation mismatch"),
    ],
)
def test_proposal_rejects_wrong_principal_snapshot(company_db, changes, message):
    principal = _valid_propose_principal()
    principal = AuthorizedCompanyPrincipal(
        subject_id=principal.subject_id,
        company_id=changes.get("company_id", principal.company_id),
        company_generation=changes.get("company_generation", principal.company_generation),
        membership_id=principal.membership_id,
        capability=changes.get("capability", principal.capability),
        authorization_at=principal.authorization_at,
    )
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        with pytest.raises(ValueError, match=message):
            create_allocation_review_proposal(session, **_create_kwargs(principal))


def test_proposal_rejects_missing_or_malformed_lock_context(company_db):
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        with pytest.raises(ValueError, match="books_locked_through"):
            create_allocation_review_proposal(
                session,
                **_create_kwargs(_valid_propose_principal(), books_locked_through=None),
            )


def test_proposal_rejects_locked_effective_date(company_db):
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        with pytest.raises(ValueError):
            create_allocation_review_proposal(
                session,
                **_create_kwargs(
                    _valid_propose_principal(),
                    effective_date=date(2026, 1, 31),
                    books_locked_through=date(2026, 1, 31),
                ),
            )


def test_proposal_rejects_evidence_bytes_mismatch_before_insert(company_db):
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        with pytest.raises(ValueError, match="do not match"):
            create_allocation_review_proposal(
                session,
                **_create_kwargs(
                    _valid_propose_principal(),
                    evidence_bytes=b"different evidence",
                ),
            )
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_proposals")).scalar_one() == 0


def test_proposal_same_key_different_intent_conflicts(company_db):
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        create_allocation_review_proposal(session, **_create_kwargs(_valid_propose_principal()))
        with pytest.raises(ProposalIdempotencyConflictError):
            create_allocation_review_proposal(
                session,
                **_create_kwargs(
                    _valid_propose_principal(),
                    reason="Different authority-bearing reason.",
                ),
            )


def test_proposal_same_intent_different_key_conflicts(company_db):
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        create_allocation_review_proposal(session, **_create_kwargs(_valid_propose_principal()))
        with pytest.raises(DuplicateProposalIntentError):
            create_allocation_review_proposal(
                session,
                **_create_kwargs(
                    _valid_propose_principal(),
                    idempotency_key="proposal-key-2",
                ),
            )


def test_proposal_enforces_append_only_triggers(company_db):
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        result = create_allocation_review_proposal(session, **_create_kwargs(_valid_propose_principal()))
        with pytest.raises(Exception):
            session.execute(
                text("UPDATE allocation_review_proposals SET reason='changed' WHERE id=:id"),
                {"id": result.proposal_id},
            )


def test_proposal_caller_rollback_removes_all_artifacts(company_db):
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        create_allocation_review_proposal(session, **_create_kwargs(_valid_propose_principal()))
        session.rollback()

    with Session(company_db) as session:
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_proposals")).scalar_one() == 0
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_proposal_lines")).scalar_one() == 0
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_proposal_tax_components")).scalar_one() == 0
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_proposal_finalizations")).scalar_one() == 0


def _financial_state(session):
    tables = (
        "allocation_batches",
        "allocation_batch_lines",
        "allocation_batch_tax_components",
        "allocation_batch_finalizations",
        "bank_transactions",
        "invoice_payment_allocations",
        "invoice_payment_tax_components",
        "invoices",
        "bills",
    )
    existing = {
        row[0]
        for row in session.execute(
            text("SELECT name FROM sqlite_master WHERE type='table'")
        ).all()
    }
    return {
        table: session.execute(text(f'SELECT * FROM "{table}" ORDER BY rowid')).all()
        for table in tables
        if table in existing
    }


def test_concurrent_identical_proposals_replay_one_record(company_db):
    barrier = Barrier(2)

    def propose():
        with Session(company_db) as session:
            barrier.wait(timeout=5)
            result = create_allocation_review_proposal(
                session, **_create_kwargs(_valid_propose_principal())
            )
            session.commit()
            return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: propose(), range(2)))

    assert sorted(result.replayed for result in results) == [False, True]
    assert results[0].proposal_id == results[1].proposal_id
    with Session(company_db) as session:
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_proposals")).scalar_one() == 1
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_proposal_finalizations")).scalar_one() == 1


def test_concurrent_identical_intent_different_keys_conflicts(company_db):
    barrier = Barrier(2)

    def propose(index):
        with Session(company_db) as session:
            barrier.wait(timeout=5)
            kwargs = _create_kwargs(
                _valid_propose_principal(), idempotency_key=f"parallel-key-{index}"
            )
            try:
                result = create_allocation_review_proposal(session, **kwargs)
            except DuplicateProposalIntentError:
                session.rollback()
                return "conflict"
            session.commit()
            return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(propose, (1, 2)))

    assert sum(result == "conflict" for result in results) == 1
    assert sum(result != "conflict" for result in results) == 1
    with Session(company_db) as session:
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_proposals")).scalar_one() == 1


class _SubstitutedMappings:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return self._rows

    def first(self):
        return self._rows[0] if self._rows else None


def _substitute_proposal_read(session, table, mutate):
    original_execute = session.execute
    intercepted = 0

    def execute(statement, *args, **kwargs):
        nonlocal intercepted
        result = original_execute(statement, *args, **kwargs)
        if f"SELECT * FROM {table}" not in str(statement):
            return result
        rows = [dict(row) for row in result.mappings().all()]
        mutate(rows)
        intercepted += 1
        return _SubstitutedMappings(rows)

    session.execute = execute
    return lambda: intercepted


def _create_committed_proposal(company_db):
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        result = create_allocation_review_proposal(
            session, **_create_kwargs(_valid_propose_principal())
        )
        session.commit()
        return result


@pytest.mark.parametrize(
    ("table", "field", "value"),
    [
        ("allocation_review_proposals", "company_id", "other"),
        ("allocation_review_proposals", "company_generation", 2),
        ("allocation_review_proposals", "proposer_subject_id", "other-subject"),
        ("allocation_review_proposals", "proposer_membership_id", 8),
        ("allocation_review_proposals", "bank_transaction_id", 11),
        ("allocation_review_proposals", "operation", "allocation_reversal"),
        ("allocation_review_proposals", "expected_prior_version", 1),
        ("allocation_review_proposals", "effective_date", "2026-02-02"),
        ("allocation_review_proposals", "baseline_finalization_id", 2),
        ("allocation_review_proposals", "bank_cash_snapshot_cents", 1201),
        ("allocation_review_proposals", "residual_cents", 101),
        ("allocation_review_proposals", "residual_account_id", 3),
        ("allocation_review_proposals", "evidence_reference", "https://example.test/other"),
        ("allocation_review_proposals", "evidence_digest", "b" * 64),
        ("allocation_review_proposals", "reason", "Changed reason"),
        ("allocation_review_proposals", "canonicalization_version", "other-version"),
        ("allocation_review_proposals", "intent_hash", "0" * 64),
        ("allocation_review_proposals", "idempotency_key", "other-key"),
        ("allocation_review_proposals", "proposal_hash", "0" * 64),
        ("allocation_review_proposals", "created_at", "not-a-time"),
        ("allocation_review_proposals", "expires_at", "2026-02-04 05:05:06.000000"),
        ("allocation_review_proposal_lines", "gross_cents", 1099),
        ("allocation_review_proposal_lines", "line_order", 1),
        ("allocation_review_proposal_lines", "invoice_or_bill_id", 2),
        ("allocation_review_proposal_tax_components", "gross_cents", 1099),
        ("allocation_review_proposal_tax_components", "component_order", 1),
        ("allocation_review_proposal_tax_components", "tax_code", "gst_free"),
        ("allocation_review_proposal_finalizations", "line_count", 2),
        ("allocation_review_proposal_finalizations", "component_count", 2),
        ("allocation_review_proposal_finalizations", "total_allocated_cents", 1099),
        ("allocation_review_proposal_finalizations", "total_gst_cents", 99),
        ("allocation_review_proposal_finalizations", "residual_cents", 101),
        ("allocation_review_proposal_finalizations", "bank_cash_snapshot_cents", 1201),
        ("allocation_review_proposal_finalizations", "requested_after_vector_json", "[]"),
        ("allocation_review_proposal_finalizations", "vector_diff_json", "[[\"bill\",\"standard\",1,0]]"),
        ("allocation_review_proposal_finalizations", "created_at", "2026-02-03 04:05:07.000000"),
        ("allocation_review_proposal_finalizations", "finalized_at", "not-a-time"),
        ("allocation_review_proposal_finalizations", "proposal_hash", "0" * 64),
        ("allocation_review_proposal_finalizations", "before_vector_json", "{"),
        ("allocation_review_proposal_finalizations", "canonical_payload_json", "{"),
    ],
)
def test_corrupted_persisted_proposal_read_is_rejected_without_replacement(
    company_db, table, field, value
):
    result = _create_committed_proposal(company_db)
    with Session(company_db) as session:
        begin_sqlite_immediate(session)

        def mutate(rows):
            assert len(rows) == 1
            rows[0][field] = value

        intercepted = _substitute_proposal_read(session, table, mutate)
        with pytest.raises(ProposalIntegrityError):
            create_allocation_review_proposal(
                session, **_create_kwargs(_valid_propose_principal())
            )
        assert intercepted() == 1
        session.rollback()

    with Session(company_db) as session:
        assert session.execute(
            text("SELECT COUNT(*) FROM allocation_review_proposals WHERE id=:id"),
            {"id": result.proposal_id},
        ).scalar_one() == 1
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_proposals")).scalar_one() == 1


@pytest.mark.parametrize("mode", ["missing", "extra"])
def test_replay_rejects_missing_or_unexpected_sealed_authority_fields(company_db, mode):
    _create_committed_proposal(company_db)
    with Session(company_db) as session:
        begin_sqlite_immediate(session)

        def mutate(rows):
            assert len(rows) == 1
            payload = json.loads(rows[0]["canonical_payload_json"])
            if mode == "missing":
                del payload["evidence_digest"]
            else:
                payload["unexpected_authority_field"] = "unexpected"
            rows[0]["canonical_payload_json"] = json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )

        intercepted = _substitute_proposal_read(
            session, "allocation_review_proposal_finalizations", mutate
        )
        with pytest.raises(ProposalIntegrityError):
            create_allocation_review_proposal(
                session, **_create_kwargs(_valid_propose_principal())
            )
        assert intercepted() == 1
        session.rollback()


@pytest.mark.parametrize(
    "table",
    [
        "allocation_review_proposals",
        "allocation_review_proposal_lines",
        "allocation_review_proposal_tax_components",
        "allocation_review_proposal_finalizations",
    ],
)
def test_replay_rejects_incomplete_persisted_tables_without_replacement(company_db, table):
    result = _create_committed_proposal(company_db)
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        intercepted = _substitute_proposal_read(
            session, table, lambda rows: rows.clear()
        )
        with pytest.raises(ProposalIntegrityError):
            create_allocation_review_proposal(
                session, **_create_kwargs(_valid_propose_principal())
            )
        assert intercepted() == 1
        session.rollback()
    with Session(company_db) as session:
        assert session.execute(
            text("SELECT COUNT(*) FROM allocation_review_proposals WHERE id=:id"),
            {"id": result.proposal_id},
        ).scalar_one() == 1


@pytest.mark.parametrize("mode", ["missing", "extra"])
def test_replay_rejects_missing_or_extra_persisted_parent_columns(company_db, mode):
    _create_committed_proposal(company_db)
    with Session(company_db) as session:
        begin_sqlite_immediate(session)

        def mutate(rows):
            if mode == "missing":
                del rows[0]["evidence_digest"]
            else:
                rows[0]["unexpected_authority_field"] = "unexpected"

        intercepted = _substitute_proposal_read(
            session, "allocation_review_proposals", mutate
        )
        with pytest.raises(ProposalIntegrityError):
            create_allocation_review_proposal(
                session, **_create_kwargs(_valid_propose_principal())
            )
        assert intercepted() == 1
        session.rollback()


@pytest.mark.parametrize("value", [1100.0, "1100", True])
def test_replay_rejects_non_integer_stored_cents(company_db, value):
    _create_committed_proposal(company_db)
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        intercepted = _substitute_proposal_read(
            session,
            "allocation_review_proposal_lines",
            lambda rows: rows[0].__setitem__("gross_cents", value),
        )
        with pytest.raises(ProposalIntegrityError, match="gross_cents is malformed"):
            create_allocation_review_proposal(
                session, **_create_kwargs(_valid_propose_principal())
            )
        assert intercepted() == 1
        session.rollback()


@pytest.mark.parametrize(
    ("fail_on", "expected_parent", "expected_lines", "expected_components"),
    [
        ("INSERT INTO allocation_review_proposal_lines", 1, 0, 0),
        ("INSERT INTO allocation_review_proposal_tax_components", 1, 1, 0),
        ("INSERT INTO allocation_review_proposal_finalizations", 1, 1, 1),
    ],
)
def test_write_failures_after_each_insert_stage_are_caller_rollback_safe(
    company_db, fail_on, expected_parent, expected_lines, expected_components
):
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        original_execute = session.execute
        injected = False

        def fail_at_stage(statement, *args, **kwargs):
            nonlocal injected
            if not injected and str(statement).lstrip().startswith(fail_on):
                injected = True
                raise RuntimeError("injected proposal persistence failure")
            return original_execute(statement, *args, **kwargs)

        session.execute = fail_at_stage
        with pytest.raises(AllocationReviewProposalWriteError):
            create_allocation_review_proposal(
                session, **_create_kwargs(_valid_propose_principal())
            )
        session.execute = original_execute
        assert injected
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_proposals")).scalar_one() == expected_parent
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_proposal_lines")).scalar_one() == expected_lines
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_proposal_tax_components")).scalar_one() == expected_components
        session.rollback()

    with Session(company_db) as session:
        for table in (
            "allocation_review_proposals",
            "allocation_review_proposal_lines",
            "allocation_review_proposal_tax_components",
            "allocation_review_proposal_finalizations",
        ):
            assert session.execute(text(f'SELECT COUNT(*) FROM "{table}"')).scalar_one() == 0


def test_proposal_does_not_mutate_allocation_or_invoice_financial_state(company_db):
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        before = _financial_state(session)
        create_allocation_review_proposal(
            session, **_create_kwargs(_valid_propose_principal())
        )
        session.commit()

    with Session(company_db) as session:
        assert _financial_state(session) == before


@pytest.mark.parametrize(
    "table",
    (
        "allocation_review_proposals",
        "allocation_review_proposal_lines",
        "allocation_review_proposal_tax_components",
        "allocation_review_proposal_finalizations",
    ),
)
def test_every_proposal_table_rejects_update_and_delete(company_db, table):
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        result = create_allocation_review_proposal(
            session, **_create_kwargs(_valid_propose_principal())
        )
        session.commit()
        row_id = session.execute(
            text(f'SELECT id FROM "{table}" ORDER BY id LIMIT 1')
        ).scalar_one()

    for operation in ("UPDATE", "DELETE"):
        with Session(company_db) as session:
            statement = (
                f'UPDATE "{table}" SET id=id WHERE id=:id'
                if operation == "UPDATE"
                else f'DELETE FROM "{table}" WHERE id=:id'
            )
            with pytest.raises(IntegrityError, match="append-only"):
                session.execute(text(statement), {"id": row_id})
            session.rollback()

    assert result.proposal_id > 0


def test_finalized_proposal_rejects_new_lines_and_components(company_db):
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        result = create_allocation_review_proposal(
            session, **_create_kwargs(_valid_propose_principal())
        )
        line_id = session.execute(
            text("SELECT id FROM allocation_review_proposal_lines WHERE proposal_id=:id"),
            {"id": result.proposal_id},
        ).scalar_one()
        session.commit()

    with Session(company_db) as session:
        with pytest.raises(IntegrityError, match="after finalization"):
            session.execute(
                text(
                    "INSERT INTO allocation_review_proposal_lines "
                    "(proposal_id, line_order, source_kind, invoice_or_bill_id, gross_cents, gst_cents) "
                    "VALUES (:proposal_id, 1, 'bill', 2, 100, 0)"
                ),
                {"proposal_id": result.proposal_id},
            )
        session.rollback()

    with Session(company_db) as session:
        with pytest.raises(IntegrityError, match="after finalization"):
            session.execute(
                text(
                    "INSERT INTO allocation_review_proposal_tax_components "
                    "(proposal_line_id, component_order, tax_code, gross_cents, gst_cents) "
                    "VALUES (:line_id, 1, 'none', 0, 0)"
                ),
                {"line_id": line_id},
            )
        session.rollback()


@pytest.mark.parametrize(
    ("trigger_name", "trigger_sql"),
    [
        ("trg_allocation_review_proposals_no_update", None),
        (
            "trg_allocation_review_proposals_no_update",
            'CREATE TRIGGER "trg_allocation_review_proposals_no_update" '
            "BEFORE UPDATE ON allocation_review_proposals BEGIN SELECT 1; END",
        ),
    ],
)
def test_migration_repairs_missing_and_malformed_proposal_trigger(company_db, trigger_name, trigger_sql):
    with company_db.begin() as conn:
        conn.execute(text(f'DROP TRIGGER IF EXISTS "{trigger_name}"'))
        if trigger_sql:
            conn.exec_driver_sql(trigger_sql)

    applied = run_company_migrations(company_db)
    assert "schema:allocation_review_proposals" in applied
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        create_allocation_review_proposal(
            session, **_create_kwargs(_valid_propose_principal())
        )
        proposal_id = session.execute(
            text("SELECT id FROM allocation_review_proposals ORDER BY id DESC LIMIT 1")
        ).scalar_one()
        with pytest.raises(IntegrityError, match="append-only"):
            session.execute(
                text("UPDATE allocation_review_proposals SET reason='tampered' WHERE id=:id"),
                {"id": proposal_id},
            )
        session.rollback()


def test_proposal_migration_installs_and_is_idempotent():
    engine = create_engine("sqlite://", future=True)
    CompanyBase.metadata.create_all(engine)
    with engine.begin() as conn:
        for table in (
            "allocation_review_proposal_finalizations",
            "allocation_review_proposal_tax_components",
            "allocation_review_proposal_lines",
            "allocation_review_proposals",
        ):
            conn.execute(text(f'DROP TABLE "{table}"'))

    first = run_company_migrations(engine)
    second = run_company_migrations(engine)
    assert "schema:allocation_review_proposals" in first
    assert "schema:allocation_review_proposals" not in second
    engine.dispose()


def test_proposal_migration_repairs_missing_and_malformed_indexes(company_db):
    name = "ix_allocation_review_proposals_proposer"
    with company_db.begin() as conn:
        conn.execute(text(f'DROP INDEX IF EXISTS "{name}"'))
        conn.execute(
            text(f'CREATE INDEX "{name}" ON allocation_review_proposals (reason)')
        )

    applied = run_company_migrations(company_db)
    assert "schema:allocation_review_proposals" in applied
    with company_db.connect() as conn:
        assert conn.execute(
            text("PRAGMA index_info('ix_allocation_review_proposals_proposer')")
        ).all()[0][2] == "proposer_subject_id"

    with company_db.begin() as conn:
        conn.execute(text(f'DROP INDEX "{name}"'))
    repaired_missing = run_company_migrations(company_db)
    assert "schema:allocation_review_proposals" in repaired_missing


def test_proposal_migration_rejects_incompatible_populated_schema(company_db):
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        create_allocation_review_proposal(
            session, **_create_kwargs(_valid_propose_principal())
        )
        session.commit()
    with company_db.begin() as conn:
        conn.execute(
            text("ALTER TABLE allocation_review_proposals ADD COLUMN legacy_extra TEXT")
        )

    with pytest.raises(DataRecoveryRequiredError, match="incompatible populated proposal table"):
        run_company_migrations(company_db)


@pytest.mark.parametrize(
    ("bad_column", "bad_value"),
    [("line_count", 2), ("total_allocated_cents", 1099)],
)
def test_finalization_rejects_incorrect_counts_and_monetary_totals(company_db, bad_column, bad_value):
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        original_execute = session.execute
        injected = False

        def inject_invalid_finalization(statement, *args, **kwargs):
            nonlocal injected
            if "INSERT INTO allocation_review_proposal_finalizations" not in str(statement):
                return original_execute(statement, *args, **kwargs)
            injected = True
            parameters = dict(args[0] if args else kwargs["params"])
            parameters[bad_column] = bad_value
            return original_execute(statement, parameters, **kwargs)

        session.execute = inject_invalid_finalization
        with pytest.raises(AllocationReviewProposalWriteError):
            create_allocation_review_proposal(
                session, **_create_kwargs(_valid_propose_principal())
            )
        assert injected
        session.execute = original_execute
        session.rollback()

    with Session(company_db) as session:
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_proposals")).scalar_one() == 0


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("evidence_digest", "A" * 64, "lowercase 64-character"),
        ("evidence_reference", " https://example.test/evidence ", "canonical"),
        ("reason", " trailing ", "canonical"),
        ("idempotency_key", " key-with-space ", "canonical"),
    ],
)
def test_proposal_rejects_noncanonical_authority_evidence(company_db, field, value, message):
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        with pytest.raises(ValueError, match=message):
            create_allocation_review_proposal(
                session,
                **_create_kwargs(_valid_propose_principal(), **{field: value}),
            )


@pytest.mark.parametrize("field", ["created_at", "expires_at", "clock", "ttl"])
def test_public_creator_rejects_caller_supplied_time_controls(company_db, field):
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        with pytest.raises(TypeError):
            create_allocation_review_proposal(
                session,
                **_create_kwargs(
                    _valid_propose_principal(),
                    **{field: datetime(2026, 2, 3, tzinfo=UTC)},
                ),
            )


def test_server_clock_is_read_once_and_expiry_uses_server_ttl(company_db, monkeypatch):
    now = datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC)
    calls = 0

    def clock():
        nonlocal calls
        calls += 1
        return now

    monkeypatch.setattr(allocation_reviews_service, "_utc_now", clock)
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        result = create_allocation_review_proposal(
            session, **_create_kwargs(_valid_propose_principal())
        )
        stored = session.execute(
            text("SELECT created_at, expires_at FROM allocation_review_proposals WHERE id=:id"),
            {"id": result.proposal_id},
        ).one()
        assert stored.created_at == "2026-02-03 04:05:06.000000"
        assert stored.expires_at == "2026-02-04 04:05:06.000000"
    assert calls == 1


@pytest.mark.parametrize(
    ("server_time", "expected"),
    [
        (datetime.fromisoformat("2026-02-03T14:05:06+10:00"), "2026-02-03 04:05:06.000000"),
        (datetime(2026, 2, 3, 14, 5, 6), "2026-02-03 14:05:06.000000"),
    ],
)
def test_server_clock_normalizes_aware_instants_and_treats_naive_as_utc(
    company_db, monkeypatch, server_time, expected
):
    monkeypatch.setattr(allocation_reviews_service, "_utc_now", lambda: server_time)
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        result = create_allocation_review_proposal(
            session, **_create_kwargs(_valid_propose_principal())
        )
        assert session.execute(
            text("SELECT created_at FROM allocation_review_proposals WHERE id=:id"),
            {"id": result.proposal_id},
        ).scalar_one() == expected


def test_intent_hash_excludes_time_and_proposal_hash_seals_timestamps(company_db):
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        result = create_allocation_review_proposal(
            session, **_create_kwargs(_valid_propose_principal())
        )
        parent = dict(session.execute(
            text("SELECT * FROM allocation_review_proposals WHERE id=:id"),
            {"id": result.proposal_id},
        ).mappings().one())
        final = dict(session.execute(
            text("SELECT * FROM allocation_review_proposal_finalizations WHERE proposal_id=:id"),
            {"id": result.proposal_id},
        ).mappings().one())
        payload = json.loads(final["canonical_payload_json"])
        prepared = prepare_allocation_intent(
            db=session,
            bank_transaction_id=10,
            operation="allocation_correction",
            effective_date=date(2026, 2, 1),
            expected_prior_version=0,
            lines=_create_kwargs(_valid_propose_principal())["lines"],
            residual_cents=100,
            residual_account_id=2,
            baseline_finalization_id=1,
            books_locked_through=date(2026, 1, 31),
            knowledge_as_of=datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC),
            evidence_reference="https://example.test/ev/1",
            evidence_digest="a" * 64,
            reason="Need to adjust an allocation.",
        )
        intent_payload = allocation_reviews_service._canonical_intent_payload(
            prepared,
            _valid_propose_principal(),
            CompanyContext("c1", 1),
        )
        assert "created_at" not in intent_payload
        assert "expires_at" not in intent_payload
        assert parent["intent_hash"] == result.intent_hash
        material = {key: value for key, value in payload.items() if key != "proposal_hash"}
        material["finalization"] = {
            key: value
            for key, value in payload["finalization"].items()
            if key != "proposal_hash"
        }
        assert allocation_reviews_service._hash_payload(material) == parent["proposal_hash"]
        changed = dict(material)
        changed["created_at"] = "2026-02-03 04:05:07.000000"
        assert allocation_reviews_service._hash_payload(changed) != parent["proposal_hash"]


def test_proposal_replay_preserves_timestamps_and_canonical_line_order(company_db, monkeypatch):
    with Session(company_db) as session:
        session.execute(
            text(
                "INSERT INTO invoices (id, direction, contact_id, invoice_number, issue_date, "
                "currency, subtotal, gst_amount, total, gst_inclusive, status, paid_amount, "
                "source, created_at, updated_at) VALUES "
                "(2, 'AP', 1, 'INV-2', '2026-01-01', 'AUD', 5.00, 0.50, 5.50, 1, "
                "'draft', 0, 'manual', '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
            )
        )
        session.commit()

    first_lines = [
        {"source_kind": "bill", "invoice_or_bill_id": 1, "gross_cents": 550, "gst_cents": 50, "tax_components": [("standard", 550, 50)]},
        {"source_kind": "bill", "invoice_or_bill_id": 2, "gross_cents": 550, "gst_cents": 50, "tax_components": [("standard", 550, 50)]},
    ]
    fixed_time = datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC)
    monkeypatch.setattr(allocation_reviews_service, "_utc_now", lambda: fixed_time)
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        result = create_allocation_review_proposal(
            session,
            **_create_kwargs(
                _valid_propose_principal(),
                lines=first_lines,
            ),
        )
        stored_timestamps = session.execute(
            text("SELECT created_at, expires_at FROM allocation_review_proposals WHERE id=:id"),
            {"id": result.proposal_id},
        ).one()
        monkeypatch.setattr(
            allocation_reviews_service,
            "_utc_now",
            lambda: pytest.fail("replay must not read the server clock"),
        )
        replay = create_allocation_review_proposal(
            session,
            **_create_kwargs(
                _valid_propose_principal(),
                lines=list(reversed(first_lines)),
            ),
        )
        assert replay.replayed
        assert replay.proposal_id == result.proposal_id
        assert session.execute(
            text("SELECT created_at, expires_at FROM allocation_review_proposals WHERE id=:id"),
            {"id": result.proposal_id},
        ).one() == stored_timestamps
