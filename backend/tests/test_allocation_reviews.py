from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from decimal import Decimal
from threading import Barrier, Event

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.db.base import CompanyBase, MasterBase
from app.db.company import begin_sqlite_immediate
from app.db.errors import DataRecoveryRequiredError
from app.db.decision_hash import canonical_decision_hash
from app.db import master as master_db_module
from app.db.migrations import run_company_migrations
from app.db.schema_sync import MIGRATION_INDEX_SIGNATURES, detect_drift, sqlite_index_matches
from app.models.company import AllocationHistoryBaselineFinalization
from app.models.master import AuthenticatedSubject, Company, CompanyCapabilityGrant, CompanyMembership
from app.services.allocation_batches import _MISSING_LOCK_CONTEXT, prepare_allocation_intent
from app.services import allocation_batches as allocation_batches_service
from app.services.allocation_history import capture_legacy_allocation_baseline
from app.services.allocation_reviews import (
    DuplicateProposalIntentError,
    ProposalIdempotencyConflictError,
    ProposalIntegrityError,
    AllocationReviewProposalWriteError,
    create_allocation_review_proposal,
    decide_allocation_review_proposal,
    read_allocation_review_decision,
    AllocationReviewDecisionConflictError,
    AllocationReviewDecisionIntegrityError,
    AllocationReviewDecisionValidationError,
)
from app.services import allocation_reviews as allocation_reviews_service
from app.services.authorization import (
    AuthorizedCompanyPrincipal,
    AuthenticatedPrincipal,
    CapabilityRequiredError,
    CompanyContext,
    CompanyGenerationMismatchError,
    InactiveCapabilityGrantError,
    require_allocation_review_capability,
)
from app.services.allocation_reviews import (
    _coordinate_allocation_review_proposal as coordinate_allocation_review_proposal,
    _coordinate_read_allocation_review_decision as coordinate_read_allocation_review_decision,
)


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


def decide_allocation_review_proposal(db, **kwargs):
    return allocation_reviews_service._record_allocation_review_decision(db, **kwargs)


def read_allocation_review_decision(db, **kwargs):
    return allocation_reviews_service._read_allocation_review_decision(db, **kwargs)


@pytest.fixture
def decision_authority(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'master-authority.db'}",
        future=True,
        connect_args={"check_same_thread": False, "timeout": 5},
    )

    @event.listens_for(engine, "connect")
    def _enable_master_guards(dbapi_connection, _):
        dbapi_connection.execute("PRAGMA foreign_keys = ON")
        dbapi_connection.execute("PRAGMA journal_mode = WAL")
        dbapi_connection.execute("PRAGMA busy_timeout = 5000")

    MasterBase.metadata.create_all(engine)
    master_db_module._repair_master_authorization_schema(engine)
    registry_generation_id = "33333333-3333-4333-8333-333333333333"
    with Session(engine) as session:
        session.add(
            Company(
                id="c1",
                generation_id=registry_generation_id,
                company_generation=1,
                name="Synthetic Books",
            )
        )
        session.add(AuthenticatedSubject(
            subject_id="subject-reviewer",
            authentication_method="internal_adapter",
            provider_subject="subject-reviewer",
            active=True,
            credential_version=1,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            deactivated_at=None,
        ))
        session.flush()
        membership = CompanyMembership(
            subject_id="subject-reviewer",
            company_id="c1",
            company_generation=1,
            company_generation_id=registry_generation_id,
            active=True,
            valid_from=datetime(2026, 1, 1, tzinfo=UTC),
            valid_until=None,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            deactivated_at=None,
        )
        session.add(membership)
        session.flush()
        session.add(CompanyCapabilityGrant(
            membership_id=membership.id,
            capability="allocation_review_decide",
            active=True,
            valid_from=datetime(2026, 1, 1, tzinfo=UTC),
            valid_until=None,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            revoked_at=None,
        ))
        session.commit()
    yield {
        "engine": engine,
        "session_factory": sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True),
        "registry_generation_id": registry_generation_id,
    }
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


def _valid_decision_reviewer(**overrides):
    values = {
        "subject_id": "subject-reviewer",
        "company_id": "c1",
        "company_generation": 1,
        "membership_id": 8,
        "capability": "allocation_review_decide",
        "authorization_at": datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC),
    }
    values.update(overrides)
    return AuthorizedCompanyPrincipal(**values)


def _decision_kwargs(proposal_id, **overrides):
    values = {
        "authorized_reviewer": _valid_decision_reviewer(),
        "company_context": CompanyContext("c1", 1),
        "proposal_id": proposal_id,
        "decision_type": "approved",
        "reason": "Independent review completed.",
        "idempotency_key": "decision-key-1",
        "books_locked_through": date(2026, 1, 31),
    }
    values.update(overrides)
    return values


def _authenticated_reviewer(subject_id="subject-reviewer"):
    return AuthenticatedPrincipal(
        subject_id=subject_id,
        authentication_method="internal_adapter",
        authenticated_at=datetime(2026, 2, 3, 4, 0, 0, tzinfo=UTC),
        credential_version=1,
    )


def _coordinate_decision(company_db, authority, proposal_id, **overrides):
    values = {
        "master_session_factory": authority["session_factory"],
        "company_session_factory": lambda _company_id: Session(company_db),
        "authenticated_reviewer": _authenticated_reviewer(),
        "company_context": CompanyContext("c1", 1),
        "company_registry_generation_id": authority["registry_generation_id"],
        "proposal_id": proposal_id,
        "decision_type": "approved",
        "reason": "Independent review completed.",
        "idempotency_key": "decision-key-1",
    }
    values.update(overrides)
    return coordinate_allocation_review_proposal(**values)


def _revoke_decision_capability(authority):
    with Session(authority["engine"]) as session:
        session.execute(
            text(
                "UPDATE company_capability_grants SET active=0, revoked_at=:at "
                "WHERE capability='allocation_review_decide'"
            ),
            {"at": "2026-02-03 04:05:07.000000"},
        )
        session.commit()


def _lock_books_through(authority, locked_through):
    with Session(authority["engine"]) as session:
        company = session.get(Company, "c1")
        company.books_locked_through = locked_through
        session.commit()


def _decision_count(company_db):
    with Session(company_db) as session:
        return session.execute(
            text("SELECT COUNT(*) FROM allocation_review_decisions")
        ).scalar_one()


@pytest.mark.parametrize("revocation_timing", ["after_issuance", "before_creation"])
def test_coordinator_rejects_revoked_permission_and_persists_nothing(
    company_db, decision_authority, revocation_timing
):
    proposal = _create_committed_proposal(company_db)
    if revocation_timing == "after_issuance":
        with Session(decision_authority["engine"]) as master_session:
            stale_authorization = require_allocation_review_capability(
                master_session,
                _authenticated_reviewer(),
                CompanyContext(
                    "c1", 1, decision_authority["registry_generation_id"]
                ),
                "allocation_review_decide",
                datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC),
            )
        _revoke_decision_capability(decision_authority)
        with pytest.raises(TypeError):
            allocation_reviews_service.decide_allocation_review_proposal(
                authorized_reviewer=stale_authorization,
                company_context=CompanyContext(
                    "c1", 1, decision_authority["registry_generation_id"]
                ),
                company_registry_generation_id=decision_authority["registry_generation_id"],
                proposal_id=proposal.proposal_id,
                decision_type="approved",
                reason="Independent review completed.",
                idempotency_key="decision-key-1",
            )
    else:
        _revoke_decision_capability(decision_authority)

    with pytest.raises((CapabilityRequiredError, InactiveCapabilityGrantError)):
        _coordinate_decision(company_db, decision_authority, proposal.proposal_id)
    assert _decision_count(company_db) == 0


def test_public_decision_api_does_not_accept_caller_selected_databases():
    with pytest.raises(TypeError):
        allocation_reviews_service.decide_allocation_review_proposal(
            master_session_factory=lambda: None,
            company_session_factory=lambda _company_id: None,
            authenticated_reviewer=_authenticated_reviewer(),
            company_context=CompanyContext("c1", 1),
            company_registry_generation_id="registry-generation-c1",
            proposal_id=1,
            decision_type="approved",
            reason="Independent review completed.",
            idempotency_key="decision-key-1",
        )


@pytest.mark.parametrize("generation_source", ["authorization", "registry"])
def test_coordinator_rejects_wrong_company_generation(
    company_db, decision_authority, generation_source
):
    proposal = _create_committed_proposal(company_db)
    changes = (
        {"company_context": CompanyContext("c1", 2)}
        if generation_source == "authorization"
        else {"company_registry_generation_id": "stale-registry-generation"}
    )
    with pytest.raises(CompanyGenerationMismatchError if generation_source == "authorization" else AllocationReviewDecisionValidationError):
        _coordinate_decision(
            company_db, decision_authority, proposal.proposal_id, **changes
        )
    assert _decision_count(company_db) == 0


def test_coordinator_rejects_period_locked_after_prior_snapshot(
    company_db, decision_authority
):
    proposal = _create_committed_proposal(company_db)
    with Session(decision_authority["engine"]) as master_session:
        assert master_session.get(Company, "c1").books_locked_through is None
    _lock_books_through(decision_authority, date(2026, 2, 1))
    with pytest.raises(AllocationReviewDecisionValidationError, match="locked"):
        _coordinate_decision(company_db, decision_authority, proposal.proposal_id)
    assert _decision_count(company_db) == 0


def test_concurrent_permission_revocation_waits_until_decision_commit(
    company_db, decision_authority, monkeypatch
):
    proposal = _create_committed_proposal(company_db)
    preparation_entered = Event()
    continue_preparation = Event()
    revocation_attempted = Event()
    revocation_finished = Event()
    original_writer = allocation_reviews_service._record_allocation_review_decision

    def pause_during_preparation(*args, **kwargs):
        preparation_entered.set()
        assert continue_preparation.wait(5)
        return original_writer(*args, **kwargs)

    monkeypatch.setattr(
        allocation_reviews_service,
        "_record_allocation_review_decision",
        pause_during_preparation,
    )

    def revoke():
        revocation_attempted.set()
        try:
            _revoke_decision_capability(decision_authority)
        finally:
            revocation_finished.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        decision_future = pool.submit(
            _coordinate_decision, company_db, decision_authority, proposal.proposal_id
        )
        assert preparation_entered.wait(5)
        revoke_future = pool.submit(revoke)
        assert revocation_attempted.wait(5)
        assert not revocation_finished.wait(0.1)
        continue_preparation.set()
        result = decision_future.result(timeout=10)
        revoke_future.result(timeout=10)
    assert result.decision_type == "approved"
    assert revocation_finished.is_set()
    assert _decision_count(company_db) == 1


def test_permission_revocation_immediately_before_company_commit_waits(
    company_db, decision_authority
):
    proposal = _create_committed_proposal(company_db)
    before_commit = Event()
    continue_commit = Event()
    revocation_attempted = Event()
    revocation_finished = Event()

    class PausingCommitSession(Session):
        def commit(self):
            before_commit.set()
            assert continue_commit.wait(5)
            return super().commit()

    def company_factory(_company_id):
        return PausingCommitSession(bind=company_db)

    def decide():
        return coordinate_allocation_review_proposal(
            master_session_factory=decision_authority["session_factory"],
            company_session_factory=company_factory,
            authenticated_reviewer=_authenticated_reviewer(),
            company_context=CompanyContext("c1", 1),
            company_registry_generation_id=decision_authority["registry_generation_id"],
            proposal_id=proposal.proposal_id,
            decision_type="approved",
            reason="Independent review completed.",
            idempotency_key="decision-key-1",
        )

    def revoke():
        revocation_attempted.set()
        try:
            _revoke_decision_capability(decision_authority)
        finally:
            revocation_finished.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        decision_future = pool.submit(decide)
        assert before_commit.wait(5)
        revoke_future = pool.submit(revoke)
        assert revocation_attempted.wait(5)
        assert not revocation_finished.wait(0.1)
        continue_commit.set()
        result = decision_future.result(timeout=10)
        revoke_future.result(timeout=10)
    assert result.decision_id > 0
    assert _decision_count(company_db) == 1


def test_concurrent_period_lock_waits_until_decision_commit(
    company_db, decision_authority, monkeypatch
):
    proposal = _create_committed_proposal(company_db)
    preparation_entered = Event()
    continue_preparation = Event()
    lock_attempted = Event()
    lock_finished = Event()
    original_writer = allocation_reviews_service._record_allocation_review_decision

    def pause_during_preparation(*args, **kwargs):
        preparation_entered.set()
        assert continue_preparation.wait(5)
        return original_writer(*args, **kwargs)

    monkeypatch.setattr(
        allocation_reviews_service,
        "_record_allocation_review_decision",
        pause_during_preparation,
    )

    def lock_period():
        lock_attempted.set()
        try:
            _lock_books_through(decision_authority, date(2026, 2, 1))
        finally:
            lock_finished.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        decision_future = pool.submit(
            _coordinate_decision, company_db, decision_authority, proposal.proposal_id
        )
        assert preparation_entered.wait(5)
        lock_future = pool.submit(lock_period)
        assert lock_attempted.wait(5)
        assert not lock_finished.wait(0.1)
        continue_preparation.set()
        result = decision_future.result(timeout=10)
        lock_future.result(timeout=10)
    assert result.decision_id > 0
    assert lock_finished.is_set()
    assert _decision_count(company_db) == 1


def test_coordinator_fails_closed_on_session_factory_failure(
    company_db, decision_authority
):
    proposal = _create_committed_proposal(company_db)

    def unavailable_company(_company_id):
        raise RuntimeError("synthetic company connection failure")

    with pytest.raises(RuntimeError, match="company connection failure"):
        coordinate_allocation_review_proposal(
            master_session_factory=decision_authority["session_factory"],
            company_session_factory=unavailable_company,
            authenticated_reviewer=_authenticated_reviewer(),
            company_context=CompanyContext("c1", 1),
            company_registry_generation_id=decision_authority["registry_generation_id"],
            proposal_id=proposal.proposal_id,
            decision_type="approved",
            reason="Independent review completed.",
            idempotency_key="decision-key-1",
        )
    assert _decision_count(company_db) == 0


def test_coordinator_fails_closed_on_master_connection_failure(
    company_db, decision_authority
):
    proposal = _create_committed_proposal(company_db)
    broken_engine = create_engine("sqlite://", future=True)

    @event.listens_for(broken_engine, "connect")
    def _fail_connect(_connection, _record):
        raise RuntimeError("synthetic master connection failure")

    with pytest.raises(Exception):
        coordinate_allocation_review_proposal(
            master_session_factory=lambda: Session(broken_engine),
            company_session_factory=lambda _company_id: Session(company_db),
            authenticated_reviewer=_authenticated_reviewer(),
            company_context=CompanyContext("c1", 1),
            company_registry_generation_id=decision_authority["registry_generation_id"],
            proposal_id=proposal.proposal_id,
            decision_type="approved",
            reason="Independent review completed.",
            idempotency_key="decision-key-1",
        )
    broken_engine.dispose()
    assert _decision_count(company_db) == 0


def test_coordinator_rolls_back_company_commit_failure(company_db, decision_authority):
    proposal = _create_committed_proposal(company_db)

    class FailingCommitSession(Session):
        def commit(self):
            raise RuntimeError("synthetic company commit failure")

    with pytest.raises(RuntimeError, match="company commit failure"):
        coordinate_allocation_review_proposal(
            master_session_factory=decision_authority["session_factory"],
            company_session_factory=lambda _company_id: FailingCommitSession(bind=company_db),
            authenticated_reviewer=_authenticated_reviewer(),
            company_context=CompanyContext("c1", 1),
            company_registry_generation_id=decision_authority["registry_generation_id"],
            proposal_id=proposal.proposal_id,
            decision_type="approved",
            reason="Independent review completed.",
            idempotency_key="decision-key-1",
        )
    assert _decision_count(company_db) == 0


@pytest.mark.parametrize("coordinator_kind", ["write", "read"])
@pytest.mark.parametrize("failing_cleanup", ["rollback", "close"])
def test_company_cleanup_failure_does_not_skip_master_cleanup(
    company_db,
    decision_authority,
    monkeypatch,
    coordinator_kind,
    failing_cleanup,
):
    proposal = _create_committed_proposal(company_db)
    events = []

    class TrackingMasterSession(Session):
        def rollback(self):
            events.append("master.rollback")
            return super().rollback()

        def close(self):
            events.append("master.close")
            return super().close()

    class FaultyCompanySession(Session):
        def rollback(self):
            events.append("company.rollback")
            result = super().rollback()
            if failing_cleanup == "rollback":
                raise RuntimeError("synthetic company rollback cleanup failure")
            return result

        def close(self):
            events.append("company.close")
            result = super().close()
            if failing_cleanup == "close":
                raise RuntimeError("synthetic company close cleanup failure")
            return result

    def master_factory():
        return TrackingMasterSession(bind=decision_authority["engine"])

    def company_factory(_company_id):
        return FaultyCompanySession(bind=company_db)

    if coordinator_kind == "write":
        monkeypatch.setattr(
            allocation_reviews_service,
            "_record_allocation_review_decision",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                RuntimeError("synthetic primary decision failure")
            ),
        )
    else:
        monkeypatch.setattr(
            allocation_reviews_service,
            "_read_allocation_review_decision",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                RuntimeError("synthetic primary decision failure")
            ),
        )

    with Session(company_db) as snapshot_session:
        before_financial = _financial_state(snapshot_session)
    with pytest.raises(RuntimeError, match="primary decision failure") as raised:
        if coordinator_kind == "write":
            _coordinate_decision(
                company_db,
                {
                    **decision_authority,
                    "session_factory": master_factory,
                },
                proposal.proposal_id,
                company_session_factory=company_factory,
            )
        else:
            coordinate_read_allocation_review_decision(
                master_session_factory=master_factory,
                company_session_factory=company_factory,
                authenticated_reviewer=_authenticated_reviewer(),
                company_context=CompanyContext("c1", 1),
                company_registry_generation_id=decision_authority["registry_generation_id"],
                decision_id=1,
            )

    assert events.count("company.rollback") >= 1
    assert events.count("company.close") == 1
    assert events.count("master.rollback") >= 1
    assert events.count("master.close") == 1
    notes = getattr(raised.value, "__notes__", [])
    assert any(f"company {failing_cleanup}" in note for note in notes)
    assert _decision_count(company_db) == 0
    with Session(company_db) as session:
        assert _financial_state(session) == before_financial


def test_coordinator_exact_replay_and_currently_authorized_read(company_db, decision_authority):
    proposal = _create_committed_proposal(company_db)
    first = _coordinate_decision(company_db, decision_authority, proposal.proposal_id)
    replay = _coordinate_decision(company_db, decision_authority, proposal.proposal_id)
    assert replay.replayed is True
    assert replay.decision_id == first.decision_id
    assert replay.decided_at == first.decided_at
    assert replay.decision_hash == first.decision_hash
    read = coordinate_read_allocation_review_decision(
        master_session_factory=decision_authority["session_factory"],
        company_session_factory=lambda _company_id: Session(company_db),
        authenticated_reviewer=_authenticated_reviewer(),
        company_context=CompanyContext("c1", 1),
        company_registry_generation_id=decision_authority["registry_generation_id"],
        decision_id=first.decision_id,
    )
    assert read.decision_id == first.decision_id


@pytest.mark.parametrize("changed_field", ["reviewer", "reason"])
def test_coordinator_replay_conflicts_on_changed_reviewer_or_reason(
    company_db, decision_authority, changed_field
):
    proposal = _create_committed_proposal(company_db)
    first = _coordinate_decision(company_db, decision_authority, proposal.proposal_id)
    if changed_field == "reviewer":
        with Session(decision_authority["engine"]) as session:
            session.add(AuthenticatedSubject(
                subject_id="subject-reviewer-2",
                authentication_method="internal_adapter",
                provider_subject="subject-reviewer-2",
                active=True,
                credential_version=1,
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
                deactivated_at=None,
            ))
            session.flush()
            membership = CompanyMembership(
                subject_id="subject-reviewer-2",
                company_id="c1",
                company_generation=1,
                company_generation_id=decision_authority["registry_generation_id"],
                active=True,
                valid_from=datetime(2026, 1, 1, tzinfo=UTC),
                valid_until=None,
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
                deactivated_at=None,
            )
            session.add(membership)
            session.flush()
            session.add(CompanyCapabilityGrant(
                membership_id=membership.id,
                capability="allocation_review_decide",
                active=True,
                valid_from=datetime(2026, 1, 1, tzinfo=UTC),
                valid_until=None,
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
                revoked_at=None,
            ))
            session.commit()
        overrides = {"authenticated_reviewer": _authenticated_reviewer("subject-reviewer-2")}
    else:
        overrides = {"reason": "A different decision reason."}
    with pytest.raises(AllocationReviewDecisionConflictError):
        _coordinate_decision(
            company_db, decision_authority, proposal.proposal_id, **overrides
        )
    assert _decision_count(company_db) == 1
    assert first.decision_id > 0


def test_coordinator_requires_current_authorization_for_decision_read(
    company_db, decision_authority
):
    proposal = _create_committed_proposal(company_db)
    result = _coordinate_decision(company_db, decision_authority, proposal.proposal_id)
    _revoke_decision_capability(decision_authority)
    with pytest.raises((CapabilityRequiredError, InactiveCapabilityGrantError)):
        coordinate_read_allocation_review_decision(
            master_session_factory=decision_authority["session_factory"],
            company_session_factory=lambda _company_id: Session(company_db),
            authenticated_reviewer=_authenticated_reviewer(),
            company_context=CompanyContext("c1", 1),
            company_registry_generation_id=decision_authority["registry_generation_id"],
            decision_id=result.decision_id,
        )


@pytest.mark.parametrize("decision_type", ["approved", "rejected"])
def test_valid_approval_and_rejection_are_immutable_audits(company_db, decision_type):
    proposal = _create_committed_proposal(company_db)
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        before = _financial_state(session)
        result = decide_allocation_review_proposal(
            session,
            **_decision_kwargs(proposal.proposal_id, decision_type=decision_type),
        )
        assert result.decision_id > 0
        assert result.proposal_id == proposal.proposal_id
        assert result.decision_type == decision_type
        assert result.replayed is False
        session.commit()

    with Session(company_db) as session:
        stored = read_allocation_review_decision(
            session,
            decision_id=result.decision_id,
            company_context=CompanyContext("c1", 1),
        )
        assert stored == result
        assert canonical_decision_hash({
            "proposal_id": stored.proposal_id,
            "proposal_hash": stored.proposal_hash,
            "intent_hash": stored.intent_hash,
            "decision_type": stored.decision_type,
            "reviewer_subject_id": stored.reviewer_subject_id,
            "reviewer_membership_id": stored.reviewer_membership_id,
            "company_id": stored.company_id,
            "company_generation": stored.company_generation,
            "reason": stored.reason,
            "decided_at": stored.decided_at,
            "idempotency_key": stored.idempotency_key,
        }) == stored.decision_hash
        assert session.execute(
            text("SELECT COUNT(*) FROM allocation_review_decisions")
        ).scalar_one() == 1
        assert _financial_state(session) == before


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


def _create_committed_decision(company_db, proposal_id=None, **overrides):
    proposal_id = proposal_id or _create_committed_proposal(company_db).proposal_id
    with Session(company_db) as session:
        result = decide_allocation_review_proposal(
            session,
            **_decision_kwargs(proposal_id, **overrides),
        )
        session.commit()
        return result


@pytest.mark.parametrize("reviewer", [None, object(), "subject-reviewer"])
def test_decision_rejects_missing_or_lookalike_reviewer(company_db, reviewer):
    proposal = _create_committed_proposal(company_db)
    with Session(company_db) as session:
        with pytest.raises(AllocationReviewDecisionValidationError):
            decide_allocation_review_proposal(
                session,
                **_decision_kwargs(proposal.proposal_id, authorized_reviewer=reviewer),
            )


def test_decision_rejects_authorized_principal_subclass(company_db):
    class DerivedPrincipal(AuthorizedCompanyPrincipal):
        pass

    reviewer = _valid_decision_reviewer()
    derived = DerivedPrincipal(
        subject_id=reviewer.subject_id,
        company_id=reviewer.company_id,
        company_generation=reviewer.company_generation,
        membership_id=reviewer.membership_id,
        capability=reviewer.capability,
        authorization_at=reviewer.authorization_at,
    )
    proposal = _create_committed_proposal(company_db)
    with Session(company_db) as session:
        with pytest.raises(AllocationReviewDecisionValidationError, match="AuthorizedCompanyPrincipal"):
            decide_allocation_review_proposal(
                session,
                **_decision_kwargs(proposal.proposal_id, authorized_reviewer=derived),
            )


@pytest.mark.parametrize(
    ("reviewer_changes", "context", "message"),
    [
        ({"capability": "allocation_review_propose"}, CompanyContext("c1", 1), "capability"),
        ({"company_id": "other"}, CompanyContext("c1", 1), "company scope"),
        ({"company_generation": 2}, CompanyContext("c1", 1), "company scope"),
        ({"membership_id": 0}, CompanyContext("c1", 1), "membership"),
        ({"subject_id": "bad subject"}, CompanyContext("c1", 1), "subject ID"),
        ({}, CompanyContext("c1", 2), "company scope"),
    ],
)
def test_decision_rejects_invalid_authority_scope(company_db, reviewer_changes, context, message):
    proposal = _create_committed_proposal(company_db)
    with Session(company_db) as session:
        with pytest.raises(AllocationReviewDecisionValidationError, match=message):
            decide_allocation_review_proposal(
                session,
                **_decision_kwargs(
                    proposal.proposal_id,
                    authorized_reviewer=_valid_decision_reviewer(**reviewer_changes),
                    company_context=context,
                ),
            )


def test_decision_rejects_self_review_by_subject_even_with_different_membership(company_db):
    proposal = _create_committed_proposal(company_db)
    reviewer = _valid_decision_reviewer(subject_id="subject-123", membership_id=999)
    with Session(company_db) as session:
        with pytest.raises(AllocationReviewDecisionValidationError, match="own allocation"):
            decide_allocation_review_proposal(
                session,
                **_decision_kwargs(proposal.proposal_id, authorized_reviewer=reviewer),
            )


def test_decision_requires_explicit_lock_snapshot(company_db):
    proposal = _create_committed_proposal(company_db)
    values = _decision_kwargs(proposal.proposal_id)
    del values["books_locked_through"]
    with Session(company_db) as session:
        with pytest.raises(AllocationReviewDecisionValidationError, match="fresh books_locked_through"):
            decide_allocation_review_proposal(session, **values)


def test_decision_rejects_expired_proposal(company_db, monkeypatch):
    proposal = _create_committed_proposal(company_db)
    monkeypatch.setattr(
        allocation_reviews_service,
        "_utc_now",
        lambda: datetime(2026, 2, 4, 4, 5, 6, tzinfo=UTC),
    )
    with Session(company_db) as session:
        with pytest.raises(AllocationReviewDecisionValidationError, match="expired"):
            decide_allocation_review_proposal(session, **_decision_kwargs(proposal.proposal_id))


def test_decision_rejects_stale_transaction_version(company_db, monkeypatch):
    proposal = _create_committed_proposal(company_db)

    def stale(*_args, **_kwargs):
        raise allocation_batches_service.StaleVersionError("stale synthetic version")

    monkeypatch.setattr(allocation_batches_service, "_validate_priors", stale)
    with Session(company_db) as session:
        with pytest.raises(AllocationReviewDecisionValidationError, match="stale"):
            decide_allocation_review_proposal(session, **_decision_kwargs(proposal.proposal_id))


def test_decision_rejects_locked_period(company_db):
    proposal = _create_committed_proposal(company_db)
    with Session(company_db) as session:
        with pytest.raises(AllocationReviewDecisionValidationError, match="locked"):
            decide_allocation_review_proposal(
                session,
                **_decision_kwargs(proposal.proposal_id, books_locked_through=date(2026, 2, 1)),
            )


def test_decision_rejects_changed_bank_cash_snapshot(company_db):
    proposal = _create_committed_proposal(company_db)
    with Session(company_db) as session:
        session.execute(text("UPDATE bank_transactions SET amount='13.00' WHERE id=10"))
        session.commit()
    with Session(company_db) as session:
        with pytest.raises(AllocationReviewDecisionValidationError, match="financial state"):
            decide_allocation_review_proposal(session, **_decision_kwargs(proposal.proposal_id))


def test_decision_rejects_changed_authoritative_allocation_state(company_db, monkeypatch):
    proposal = _create_committed_proposal(company_db)
    from dataclasses import replace

    prepare = allocation_reviews_service.prepare_allocation_intent

    def changed_authoritative_state(**kwargs):
        prepared = prepare(**kwargs)
        return replace(prepared, before_vector=())

    monkeypatch.setattr(
        allocation_reviews_service,
        "prepare_allocation_intent",
        changed_authoritative_state,
    )
    with Session(company_db) as session:
        with pytest.raises(AllocationReviewDecisionValidationError):
            decide_allocation_review_proposal(session, **_decision_kwargs(proposal.proposal_id))


def test_decision_rejects_corrupted_sealed_proposal(company_db):
    proposal = _create_committed_proposal(company_db)
    with company_db.begin() as conn:
        conn.execute(text('DROP TRIGGER "trg_allocation_review_proposals_no_update"'))
        conn.execute(
            text("UPDATE allocation_review_proposals SET proposal_hash=:hash WHERE id=:id"),
            {"hash": "0" * 64, "id": proposal.proposal_id},
        )
    with Session(company_db) as session:
        with pytest.raises(ProposalIntegrityError):
            decide_allocation_review_proposal(session, **_decision_kwargs(proposal.proposal_id))


def test_decision_exact_replay_preserves_identity_and_never_reads_clock(company_db, monkeypatch):
    proposal = _create_committed_proposal(company_db)
    first = _create_committed_decision(company_db, proposal.proposal_id)
    monkeypatch.setattr(
        allocation_reviews_service,
        "_utc_now",
        lambda: (_ for _ in ()).throw(AssertionError("replay must not read the clock")),
    )
    with Session(company_db) as session:
        replay = decide_allocation_review_proposal(
            session, **_decision_kwargs(proposal.proposal_id)
        )
    assert replay.replayed is True
    assert replay.decision_id == first.decision_id
    assert replay.decided_at == first.decided_at
    assert replay.decision_hash == first.decision_hash
    assert replay.reviewer_subject_id == first.reviewer_subject_id
    assert replay.reviewer_membership_id == first.reviewer_membership_id


@pytest.mark.parametrize("later_state", ["expired", "stale"])
def test_exact_replay_is_allowed_after_expiry_or_staleness(company_db, monkeypatch, later_state):
    proposal = _create_committed_proposal(company_db)
    first = _create_committed_decision(company_db, proposal.proposal_id)
    if later_state == "expired":
        monkeypatch.setattr(
            allocation_reviews_service,
            "_utc_now",
            lambda: datetime(2026, 2, 4, 4, 5, 6, tzinfo=UTC),
        )
    else:
        monkeypatch.setattr(
            allocation_batches_service,
            "_validate_priors",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                allocation_batches_service.StaleVersionError("proposal became stale")
            ),
        )
    with Session(company_db) as session:
        replay = decide_allocation_review_proposal(
            session, **_decision_kwargs(proposal.proposal_id)
        )
    assert replay.replayed is True
    assert replay.decision_id == first.decision_id
    assert replay.decided_at == first.decided_at
    assert replay.decision_hash == first.decision_hash


def test_decision_conflicting_replay_and_second_key_conflict(company_db):
    proposal = _create_committed_proposal(company_db)
    _create_committed_decision(company_db, proposal.proposal_id)
    with Session(company_db) as session:
        with pytest.raises(AllocationReviewDecisionConflictError):
            decide_allocation_review_proposal(
                session,
                **_decision_kwargs(
                    proposal.proposal_id,
                    decision_type="rejected",
                    idempotency_key="decision-key-2",
                ),
            )


def test_decision_rejects_reused_key_for_another_proposal(company_db):
    first = _create_committed_proposal(company_db)
    with Session(company_db) as session:
        begin_sqlite_immediate(session)
        second = create_allocation_review_proposal(
            session,
            **_create_kwargs(
                _valid_propose_principal(),
                reason="A separate sealed allocation intent.",
                idempotency_key="proposal-key-2",
            ),
        )
        session.commit()
    _create_committed_decision(company_db, first.proposal_id)
    with Session(company_db) as session:
        with pytest.raises(AllocationReviewDecisionConflictError):
            decide_allocation_review_proposal(
                session, **_decision_kwargs(second.proposal_id)
            )


def test_decision_caller_rollback_removes_only_the_uncommitted_decision(company_db):
    proposal = _create_committed_proposal(company_db)
    with Session(company_db) as session:
        before = _financial_state(session)
        session.rollback()
    with Session(company_db) as session:
        result = decide_allocation_review_proposal(
            session, **_decision_kwargs(proposal.proposal_id)
        )
        session.rollback()
        assert result.decision_id > 0
    with Session(company_db) as session:
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_decisions")).scalar_one() == 0
        assert _financial_state(session) == before


def test_corrupted_decision_hash_is_rejected_on_read_and_replay(company_db):
    proposal = _create_committed_proposal(company_db)
    result = _create_committed_decision(company_db, proposal.proposal_id)
    with company_db.begin() as conn:
        conn.execute(text('DROP TRIGGER "trg_allocation_review_decisions_no_update"'))
        conn.execute(
            text("UPDATE allocation_review_decisions SET decision_hash=:hash WHERE id=:id"),
            {"hash": "0" * 64, "id": result.decision_id},
        )
    with Session(company_db) as session:
        with pytest.raises(AllocationReviewDecisionIntegrityError):
            read_allocation_review_decision(
                session,
                decision_id=result.decision_id,
                company_context=CompanyContext("c1", 1),
            )
    with Session(company_db) as session:
        with pytest.raises(AllocationReviewDecisionIntegrityError):
            decide_allocation_review_proposal(
                session, **_decision_kwargs(proposal.proposal_id)
            )


@pytest.mark.parametrize("operation", ["UPDATE", "DELETE", "REPLACE"])
def test_decision_rows_reject_update_delete_and_insert_or_replace(company_db, operation):
    proposal = _create_committed_proposal(company_db)
    result = _create_committed_decision(company_db, proposal.proposal_id)
    with Session(company_db) as session:
        row = dict(session.execute(
            text("SELECT * FROM allocation_review_decisions WHERE id=:id"),
            {"id": result.decision_id},
        ).mappings().one())
    if operation == "UPDATE":
        statement = text("UPDATE allocation_review_decisions SET reason='rewritten' WHERE id=:id")
        params = {"id": result.decision_id}
    elif operation == "DELETE":
        statement = text("DELETE FROM allocation_review_decisions WHERE id=:id")
        params = {"id": result.decision_id}
    else:
        columns = ", ".join(f'"{column}"' for column in row)
        binds = ", ".join(f":{column}" for column in row)
        statement = text(
            f"INSERT OR REPLACE INTO allocation_review_decisions ({columns}) VALUES ({binds})"
        )
        params = row
    with Session(company_db) as session:
        with pytest.raises(IntegrityError, match="append-only"):
            session.execute(statement, params)
        session.rollback()


def test_concurrent_identical_decisions_replay_one_record(company_db):
    proposal = _create_committed_proposal(company_db)
    barrier = Barrier(2)

    def decide():
        with Session(company_db) as session:
            barrier.wait(timeout=5)
            result = decide_allocation_review_proposal(
                session, **_decision_kwargs(proposal.proposal_id)
            )
            session.commit()
            return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: decide(), range(2)))
    assert sorted(result.replayed for result in results) == [False, True]
    assert results[0].decision_id == results[1].decision_id
    assert results[0].decision_hash == results[1].decision_hash
    with Session(company_db) as session:
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_decisions")).scalar_one() == 1


def test_concurrent_conflicting_decisions_serialize_to_one_terminal_choice(company_db):
    proposal = _create_committed_proposal(company_db)
    barrier = Barrier(2)

    def decide(decision_type):
        with Session(company_db) as session:
            barrier.wait(timeout=5)
            try:
                result = decide_allocation_review_proposal(
                    session,
                    **_decision_kwargs(
                        proposal.proposal_id,
                        decision_type=decision_type,
                        idempotency_key=f"decision-{decision_type}",
                    ),
                )
                session.commit()
                return result.decision_type
            except AllocationReviewDecisionConflictError:
                session.rollback()
                return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(decide, ("approved", "rejected")))
    assert sum(value == "conflict" for value in outcomes) == 1
    assert sum(value in {"approved", "rejected"} for value in outcomes) == 1
    with Session(company_db) as session:
        assert session.execute(text("SELECT COUNT(*) FROM allocation_review_decisions")).scalar_one() == 1


def test_decision_migration_install_rerun_index_trigger_repair_and_drift(company_db):
    with company_db.connect() as conn:
        assert conn.execute(text(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='allocation_review_decisions'"
        )).scalar_one() == 1
    assert "schema:allocation_review_decisions" not in run_company_migrations(company_db)

    with company_db.begin() as conn:
        conn.execute(text('DROP INDEX "uq_allocation_review_decision_idempotency"'))
        conn.execute(text(
            "CREATE INDEX uq_allocation_review_decision_idempotency "
            "ON allocation_review_decisions (company_id)"
        ))
        conn.execute(text('DROP TRIGGER "trg_allocation_review_decisions_no_delete"'))
        conn.execute(text(
            "CREATE TRIGGER trg_allocation_review_decisions_no_delete "
            "BEFORE DELETE ON allocation_review_decisions BEGIN SELECT 1; END"
        ))
    repaired = run_company_migrations(company_db)
    assert "schema:allocation_review_decisions" in repaired
    with company_db.connect() as conn:
        assert sqlite_index_matches(
            conn,
            "allocation_review_decisions",
            next(
                signature
                for signature in MIGRATION_INDEX_SIGNATURES["allocation_review_decisions"]
                if signature.name == "uq_allocation_review_decision_idempotency"
            ),
        )
        trigger_sql = conn.execute(text(
            "SELECT sql FROM sqlite_master WHERE type='trigger' "
            "AND name='trg_allocation_review_decisions_no_delete'"
        )).scalar_one()
        assert "append-only" in trigger_sql
    assert detect_drift(company_db, CompanyBase, scope="decision-schema").is_clean


def test_decision_migration_installs_missing_table_and_rejects_populated_incompatible_table(company_db):
    with company_db.begin() as conn:
        conn.execute(text('DROP TABLE "allocation_review_decisions"'))
    first = run_company_migrations(company_db)
    second = run_company_migrations(company_db)
    assert "schema:allocation_review_decisions" in first
    assert "schema:allocation_review_decisions" not in second

    with company_db.begin() as conn:
        conn.execute(text('DROP TABLE "allocation_review_decisions"'))
        conn.execute(text(
            "CREATE TABLE allocation_review_decisions ("
            "id INTEGER PRIMARY KEY, proposal_id INTEGER, proposal_hash TEXT, intent_hash TEXT, "
            "decision_type TEXT, reviewer_subject_id TEXT, reviewer_membership_id INTEGER, "
            "company_id TEXT, company_generation INTEGER, reason TEXT, decided_at TEXT, "
            "idempotency_key TEXT, decision_hash TEXT)"
        ))
        conn.execute(text(
            "INSERT INTO allocation_review_decisions VALUES "
            "(1, 1, 'a', 'b', 'approved', 'reviewer', 8, 'c1', 1, 'reason', "
            "'2026-02-03 04:05:06.000000', 'key', 'c')"
        ))
    with pytest.raises(DataRecoveryRequiredError, match="incompatible populated allocation-review decision table"):
        run_company_migrations(company_db)


def test_decision_hash_udf_is_registered_on_runtime_migration_and_reopened_connections(company_db):
    values = {
        "proposal_id": 1,
        "proposal_hash": "a" * 64,
        "intent_hash": "b" * 64,
        "decision_type": "approved",
        "reviewer_subject_id": "subject-reviewer",
        "reviewer_membership_id": 8,
        "company_id": "c1",
        "company_generation": 1,
        "reason": "Synthetic hash registration check.",
        "decided_at": "2026-02-03 04:05:06.000000",
        "idempotency_key": "decision-key-1",
    }
    expected = canonical_decision_hash(values)
    args = ", ".join(f":{key}" for key in values)
    with company_db.connect() as conn:
        assert conn.execute(
            text(f"SELECT allocation_review_decision_hash({args})"), values
        ).scalar_one() == expected

    database_url = company_db.url
    company_db.dispose()
    reopened = create_engine(database_url, future=True)
    try:
        run_company_migrations(reopened)
        with reopened.connect() as conn:
            assert conn.execute(
                text(f"SELECT allocation_review_decision_hash({args})"), values
            ).scalar_one() == expected
    finally:
        reopened.dispose()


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
