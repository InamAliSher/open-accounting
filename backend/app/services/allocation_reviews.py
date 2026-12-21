from __future__ import annotations

import hashlib
import json
import re
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Callable

from sqlalchemy import text
from sqlalchemy.orm import Session

from ..db.company import begin_sqlite_immediate
from ..db.decision_hash import canonical_decision_hash, decision_hash_payload
from .allocation_batches import PreparedAllocationIntent, prepare_allocation_intent
from .allocation_batches import _MISSING_LOCK_CONTEXT
from .authorization import (
    AuthenticatedPrincipal,
    AuthorizedCompanyPrincipal,
    CompanyContext,
    require_allocation_review_capability,
)


class AllocationReviewProposalConflictError(ValueError):
    pass


class AllocationReviewProposalValidationError(ValueError):
    pass


class AllocationReviewProposalWriteError(RuntimeError):
    pass


class ProposalIdempotencyConflictError(AllocationReviewProposalConflictError):
    pass


class DuplicateProposalIntentError(AllocationReviewProposalConflictError):
    pass


class ProposalIntegrityError(AllocationReviewProposalValidationError):
    pass


class AllocationReviewDecisionConflictError(AllocationReviewProposalConflictError):
    pass


class AllocationReviewDecisionValidationError(AllocationReviewProposalValidationError):
    pass


class AllocationReviewDecisionIntegrityError(AllocationReviewDecisionValidationError):
    pass


_ALLOCATION_REVIEW_PROPOSAL_TTL = timedelta(hours=24)
_CANONICAL_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.(\d{6})$")
_LOWER_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DECISION_TYPES = frozenset({"approved", "rejected"})


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _hash_payload(value: Any) -> str:
    import hashlib

    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _coerce_clock() -> datetime:
    value = _utc_now()
    if not isinstance(value, datetime):
        raise AllocationReviewProposalValidationError("trusted clock must return a datetime")
    normalized = _as_utc(value)
    if not normalized.year or normalized.microsecond < 0:
        raise AllocationReviewProposalValidationError("trusted clock returned a malformed datetime")
    return normalized


def _canonical_timestamp(value: datetime) -> str:
    normalized = _as_utc(value)
    text = normalized.isoformat(sep=" ", timespec="microseconds")
    if normalized.tzinfo is not None:
        text = text[:-6] if text.endswith("+00:00") else text
    if not _CANONICAL_TIMESTAMP_RE.fullmatch(text):
        raise AllocationReviewProposalValidationError("malformed canonical UTC timestamp")
    return text


def _canonical_line_tuple(line: Any) -> tuple[str, int, int, int, tuple[tuple[str, int, int], ...]]:
    components = tuple(sorted((str(code).strip(), int(gross), int(gst)) for code, gross, gst in line.tax_components))
    return (str(line.source_kind), int(line.invoice_or_bill_id), int(line.gross_cents), int(line.gst_cents), components)


@dataclass
class AllocationReviewProposalResult:
    proposal_id: int
    company_id: str
    company_generation: int
    operation: str
    expected_prior_version: int
    intent_hash: str
    proposal_hash: str
    replayed: bool = False


@dataclass(frozen=True, slots=True)
class AllocationReviewDecisionResult:
    decision_id: int
    proposal_id: int
    proposal_hash: str
    intent_hash: str
    decision_type: str
    reviewer_subject_id: str
    reviewer_membership_id: int
    company_id: str
    company_generation: int
    reason: str
    decided_at: str
    idempotency_key: str
    decision_hash: str
    replayed: bool = False


def _canonical_intent_payload(prepared: PreparedAllocationIntent, proposer: AuthorizedCompanyPrincipal, company_context: CompanyContext) -> dict[str, Any]:
    ordered_lines = sorted(prepared.lines, key=_canonical_line_tuple)
    return {
        "canonicalization_version": prepared.canonicalization_version,
        "company_id": company_context.company_id,
        "company_generation": company_context.generation,
        "proposer_subject_id": proposer.subject_id,
        "proposer_membership_id": proposer.membership_id,
        "operation": prepared.operation,
        "bank_transaction_id": prepared.bank_transaction_id,
        "effective_date": prepared.effective_date.isoformat(),
        "expected_prior_version": prepared.expected_prior_version,
        "lines": [
            {
                "source_kind": line.source_kind,
                "invoice_or_bill_id": line.invoice_or_bill_id,
                "gross_cents": line.gross_cents,
                "gst_cents": line.gst_cents,
                "tax_components": [
                    {"tax_code": code, "gross_cents": gross, "gst_cents": gst}
                    for code, gross, gst in line.tax_components
                ],
            }
            for line in ordered_lines
        ],
        "residual_cents": prepared.residual_cents,
        "residual_account_id": prepared.residual_account_id,
        "baseline_finalization_id": prepared.baseline_finalization_id,
        "bank_cash_snapshot_cents": prepared.bank_cash_snapshot_cents,
        "before_vector": list(prepared.before_vector),
        "requested_after_vector": list(prepared.requested_after_vector),
        "vector_diff": list(prepared.vector_diff),
        "normalized_tax_components": list(prepared.normalized_tax_components),
        "evidence_reference": prepared.evidence_reference,
        "evidence_digest": prepared.evidence_digest,
        "reason": prepared.reason,
    }


_PARENT_COLUMNS = frozenset({
    "id", "company_id", "company_generation", "proposer_subject_id", "proposer_membership_id",
    "bank_transaction_id", "operation", "expected_prior_version", "effective_date",
    "baseline_finalization_id", "bank_cash_snapshot_cents", "residual_cents", "residual_account_id",
    "evidence_reference", "evidence_digest", "reason", "canonicalization_version", "intent_hash",
    "idempotency_key", "proposal_hash", "created_at", "expires_at",
})
_LINE_COLUMNS = frozenset({
    "id", "proposal_id", "line_order", "source_kind", "invoice_or_bill_id", "gross_cents", "gst_cents",
})
_COMPONENT_COLUMNS = frozenset({
    "id", "proposal_line_id", "component_order", "tax_code", "gross_cents", "gst_cents",
})
_FINALIZATION_COLUMNS = frozenset({
    "id", "proposal_id", "line_count", "component_count", "total_allocated_cents", "total_gst_cents",
    "residual_cents", "bank_cash_snapshot_cents", "before_vector_json", "requested_after_vector_json",
    "vector_diff_json", "canonical_payload_json", "proposal_hash", "created_at", "finalized_at",
})
_DECISION_COLUMNS = frozenset({
    "id", "proposal_id", "proposal_hash", "intent_hash", "decision_type",
    "reviewer_subject_id", "reviewer_membership_id", "company_id",
    "company_generation", "reason", "decided_at", "idempotency_key", "decision_hash",
})
_TAX_CODES = frozenset({"standard", "gst_free", "input_taxed", "capital", "none"})


def _integrity_error(message: str) -> ProposalIntegrityError:
    return ProposalIntegrityError(f"Existing proposal {message}")


def _decision_integrity_error(message: str) -> AllocationReviewDecisionIntegrityError:
    return AllocationReviewDecisionIntegrityError(f"Existing allocation-review decision {message}")


def _stored_int(value: Any, field: str, *, minimum: int | None = None) -> int:
    if type(value) is not int or (minimum is not None and value < minimum):
        raise _integrity_error(f"field {field} is malformed")
    return value


def _stored_nullable_int(value: Any, field: str) -> int | None:
    if value is None:
        return None
    return _stored_int(value, field)


def _stored_text(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise _integrity_error(f"field {field} is malformed")
    return value


def _stored_date(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise _integrity_error(f"field {field} is malformed")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise _integrity_error(f"field {field} is malformed") from exc
    if parsed.isoformat() != value:
        raise _integrity_error(f"field {field} is not canonical")
    return value


def _stored_timestamp(value: Any, field: str) -> tuple[datetime, str]:
    if not isinstance(value, str) or not _CANONICAL_TIMESTAMP_RE.fullmatch(value):
        raise _integrity_error(f"timestamp {field} is malformed")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d %H:%M:%S.%f")
    except ValueError as exc:
        raise _integrity_error(f"timestamp {field} is malformed") from exc
    if _canonical_timestamp(parsed) != value:
        raise _integrity_error(f"timestamp {field} is not canonical UTC")
    return parsed.replace(tzinfo=UTC), value


def _stored_json(value: Any, field: str) -> Any:
    if not isinstance(value, str):
        raise _integrity_error(f"JSON field {field} is malformed")

    def unique_object(pairs):
        result = {}
        for key, item in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = item
        return result

    def reject_constant(constant):
        raise ValueError(f"invalid JSON constant {constant}")

    try:
        parsed = json.loads(value, object_pairs_hook=unique_object, parse_constant=reject_constant)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise _integrity_error(f"JSON field {field} is malformed") from exc
    if _canonical_json(parsed) != value:
        raise _integrity_error(f"JSON field {field} is not canonical")
    return parsed


def _stored_vector(value: Any, field: str, *, allow_negative: bool) -> list[list[Any]]:
    parsed = _stored_json(value, field)
    if not isinstance(parsed, list):
        raise _integrity_error(f"vector {field} is malformed")
    vector: list[list[Any]] = []
    for row in parsed:
        if (
            not isinstance(row, list)
            or len(row) != 4
            or type(row[0]) is not str
            or row[0] not in {"invoice", "bill"}
            or type(row[1]) is not str
            or row[1] not in _TAX_CODES
        ):
            raise _integrity_error(f"vector {field} is malformed")
        gross = _stored_int(row[2], f"{field}.gross_cents")
        gst = _stored_int(row[3], f"{field}.gst_cents")
        if not allow_negative and (gross < 0 or gst < 0):
            raise _integrity_error(f"vector {field} contains negative cents")
        vector.append([row[0], row[1], gross, gst])
    if vector != sorted(vector):
        raise _integrity_error(f"vector {field} is not ordered")
    return vector


def _sealed_payload(parent: dict[str, Any], lines: list[dict[str, Any]], finalization: dict[str, Any]):
    payload = {**parent, "lines": lines, "finalization": finalization}
    proposal_hash = _hash_payload(payload)
    payload["proposal_hash"] = proposal_hash
    payload["finalization"] = {**finalization, "proposal_hash": proposal_hash}
    return payload, proposal_hash


def _persisted_intent_payload(parent: dict[str, Any], lines: list[dict[str, Any]], vectors: dict[str, Any]):
    ordered_lines = sorted(
        lines,
        key=lambda line: (
            line["source_kind"], line["invoice_or_bill_id"], line["gross_cents"], line["gst_cents"],
            tuple((item["tax_code"], item["gross_cents"], item["gst_cents"]) for item in line["tax_components"]),
        ),
    )
    intent_lines = [
        {
            "source_kind": line["source_kind"],
            "invoice_or_bill_id": line["invoice_or_bill_id"],
            "gross_cents": line["gross_cents"],
            "gst_cents": line["gst_cents"],
            "tax_components": [
                {"tax_code": item["tax_code"], "gross_cents": item["gross_cents"], "gst_cents": item["gst_cents"]}
                for item in line["tax_components"]
            ],
        }
        for line in ordered_lines
    ]
    normalized_components = sorted(
        (component["tax_code"], component["gross_cents"], component["gst_cents"])
        for line in lines
        for component in line["tax_components"]
    )
    return {
        "canonicalization_version": parent["canonicalization_version"],
        "company_id": parent["company_id"],
        "company_generation": parent["company_generation"],
        "proposer_subject_id": parent["proposer_subject_id"],
        "proposer_membership_id": parent["proposer_membership_id"],
        "operation": parent["operation"],
        "bank_transaction_id": parent["bank_transaction_id"],
        "effective_date": parent["effective_date"],
        "expected_prior_version": parent["expected_prior_version"],
        "lines": intent_lines,
        "residual_cents": parent["residual_cents"],
        "residual_account_id": parent["residual_account_id"],
        "baseline_finalization_id": parent["baseline_finalization_id"],
        "bank_cash_snapshot_cents": parent["bank_cash_snapshot_cents"],
        "before_vector": vectors["before_vector"],
        "requested_after_vector": vectors["requested_after_vector"],
        "vector_diff": vectors["vector_diff"],
        "normalized_tax_components": normalized_components,
        "evidence_reference": parent["evidence_reference"],
        "evidence_digest": parent["evidence_digest"],
        "reason": parent["reason"],
    }


def _validate_complete_replay(
    db: Session,
    *,
    proposal_id: int,
    company_id: str,
    company_generation: int,
    idempotency_key: str,
) -> dict[str, Any]:
    parent_row = db.execute(
        text("SELECT * FROM allocation_review_proposals WHERE id=:id"), {"id": proposal_id}
    ).mappings().first()
    if parent_row is None or set(parent_row) != _PARENT_COLUMNS:
        raise _integrity_error("parent row is missing or has unexpected fields")

    parent = {
        "company_id": _stored_text(parent_row["company_id"], "company_id"),
        "company_generation": _stored_int(parent_row["company_generation"], "company_generation", minimum=0),
        "proposer_subject_id": _stored_text(parent_row["proposer_subject_id"], "proposer_subject_id"),
        "proposer_membership_id": _stored_int(parent_row["proposer_membership_id"], "proposer_membership_id", minimum=1),
        "bank_transaction_id": _stored_int(parent_row["bank_transaction_id"], "bank_transaction_id", minimum=1),
        "operation": _stored_text(parent_row["operation"], "operation"),
        "expected_prior_version": _stored_int(parent_row["expected_prior_version"], "expected_prior_version", minimum=0),
        "effective_date": _stored_date(parent_row["effective_date"], "effective_date"),
        "baseline_finalization_id": _stored_nullable_int(parent_row["baseline_finalization_id"], "baseline_finalization_id"),
        "bank_cash_snapshot_cents": _stored_int(parent_row["bank_cash_snapshot_cents"], "bank_cash_snapshot_cents", minimum=0),
        "residual_cents": _stored_int(parent_row["residual_cents"], "residual_cents", minimum=0),
        "residual_account_id": _stored_nullable_int(parent_row["residual_account_id"], "residual_account_id"),
        "evidence_reference": _stored_text(parent_row["evidence_reference"], "evidence_reference"),
        "evidence_digest": _stored_text(parent_row["evidence_digest"], "evidence_digest"),
        "reason": _stored_text(parent_row["reason"], "reason"),
        "canonicalization_version": _stored_text(parent_row["canonicalization_version"], "canonicalization_version"),
        "intent_hash": _stored_text(parent_row["intent_hash"], "intent_hash"),
        "idempotency_key": _stored_text(parent_row["idempotency_key"], "idempotency_key"),
    }
    if parent["company_id"] != company_id or parent["company_generation"] != company_generation:
        raise _integrity_error("company authority snapshot does not match the replay scope")
    if parent["idempotency_key"] != idempotency_key:
        raise _integrity_error("idempotency key does not match the replay request")
    if parent["operation"] not in {"allocation_correction", "allocation_reversal", "allocation_reallocation"}:
        raise _integrity_error("operation is invalid")
    if not parent["proposer_subject_id"] or not parent["canonicalization_version"]:
        raise _integrity_error("authority snapshot is incomplete")
    if not parent["evidence_reference"] or parent["evidence_reference"].strip() != parent["evidence_reference"]:
        raise _integrity_error("evidence reference is malformed")
    if not _LOWER_SHA256_RE.fullmatch(parent["evidence_digest"]):
        raise _integrity_error("evidence digest is malformed")
    if not parent["reason"] or parent["reason"].strip() != parent["reason"]:
        raise _integrity_error("reason is malformed")
    if not _LOWER_SHA256_RE.fullmatch(parent["intent_hash"]):
        raise _integrity_error("intent hash is malformed")
    if not _LOWER_SHA256_RE.fullmatch(_stored_text(parent_row["proposal_hash"], "proposal_hash")):
        raise _integrity_error("proposal hash is malformed")
    if parent["residual_cents"] == 0 and parent["residual_account_id"] is not None:
        raise _integrity_error("residual account does not match residual cents")
    if parent["residual_cents"] > 0 and parent["residual_account_id"] is None:
        raise _integrity_error("residual account is missing")

    created_at, created_text = _stored_timestamp(parent_row["created_at"], "created_at")
    expires_at, expires_text = _stored_timestamp(parent_row["expires_at"], "expires_at")
    if expires_at - created_at != _ALLOCATION_REVIEW_PROPOSAL_TTL:
        raise _integrity_error("expiry does not match the server TTL")

    line_rows = db.execute(
        text("SELECT * FROM allocation_review_proposal_lines WHERE proposal_id=:id ORDER BY line_order, id"),
        {"id": proposal_id},
    ).mappings().all()
    lines: list[dict[str, Any]] = []
    component_count = 0
    total_allocated = 0
    total_gst = 0
    for expected_order, line_row in enumerate(line_rows):
        if set(line_row) != _LINE_COLUMNS:
            raise _integrity_error("line has missing or unexpected fields")
        line_id = _stored_int(line_row["id"], "line.id", minimum=1)
        if _stored_int(line_row["proposal_id"], "line.proposal_id") != proposal_id:
            raise _integrity_error("line belongs to another proposal")
        line_order = _stored_int(line_row["line_order"], "line.line_order", minimum=0)
        if line_order != expected_order:
            raise _integrity_error("line ordering is incomplete")
        source_kind = _stored_text(line_row["source_kind"], "line.source_kind")
        if source_kind not in {"invoice", "bill"}:
            raise _integrity_error("line source kind is invalid")
        document_id = _stored_int(line_row["invoice_or_bill_id"], "line.invoice_or_bill_id", minimum=1)
        gross = _stored_int(line_row["gross_cents"], "line.gross_cents", minimum=1)
        gst = _stored_int(line_row["gst_cents"], "line.gst_cents", minimum=0)
        if gst > gross:
            raise _integrity_error("line GST exceeds gross cents")

        component_rows = db.execute(
            text("SELECT * FROM allocation_review_proposal_tax_components WHERE proposal_line_id=:id ORDER BY component_order, id"),
            {"id": line_id},
        ).mappings().all()
        components: list[dict[str, Any]] = []
        for component_order, component_row in enumerate(component_rows):
            if set(component_row) != _COMPONENT_COLUMNS:
                raise _integrity_error("tax component has missing or unexpected fields")
            if _stored_int(component_row["proposal_line_id"], "component.proposal_line_id") != line_id:
                raise _integrity_error("tax component belongs to another line")
            stored_order = _stored_int(component_row["component_order"], "component.component_order", minimum=0)
            if stored_order != component_order:
                raise _integrity_error("tax component ordering is incomplete")
            tax_code = _stored_text(component_row["tax_code"], "component.tax_code")
            if tax_code not in _TAX_CODES:
                raise _integrity_error("tax component code is invalid")
            component_gross = _stored_int(component_row["gross_cents"], "component.gross_cents", minimum=1)
            component_gst = _stored_int(component_row["gst_cents"], "component.gst_cents", minimum=0)
            if component_gst > component_gross:
                raise _integrity_error("tax component GST exceeds gross cents")
            components.append({
                "component_order": stored_order,
                "tax_code": tax_code,
                "gross_cents": component_gross,
                "gst_cents": component_gst,
            })
        if not components or len({component["tax_code"] for component in components}) != len(components):
            raise _integrity_error("line tax components are incomplete or duplicated")
        if sum(item["gross_cents"] for item in components) != gross or sum(item["gst_cents"] for item in components) != gst:
            raise _integrity_error("line does not reconcile to its tax components")
        component_count += len(components)
        total_allocated += gross
        total_gst += gst
        lines.append({
            "line_order": line_order,
            "source_kind": source_kind,
            "invoice_or_bill_id": document_id,
            "gross_cents": gross,
            "gst_cents": gst,
            "tax_components": components,
        })
    if len({(line["source_kind"], line["invoice_or_bill_id"]) for line in lines}) != len(lines):
        raise _integrity_error("lines contain duplicate documents")

    final_rows = db.execute(
        text("SELECT * FROM allocation_review_proposal_finalizations WHERE proposal_id=:id"),
        {"id": proposal_id},
    ).mappings().all()
    if len(final_rows) != 1 or set(final_rows[0]) != _FINALIZATION_COLUMNS:
        raise _integrity_error("must have exactly one complete finalization")
    final_row = final_rows[0]
    if _stored_int(final_row["proposal_id"], "finalization.proposal_id") != proposal_id:
        raise _integrity_error("finalization belongs to another proposal")
    line_count = _stored_int(final_row["line_count"], "line_count", minimum=0)
    stored_component_count = _stored_int(final_row["component_count"], "component_count", minimum=0)
    total_allocated = _stored_int(final_row["total_allocated_cents"], "total_allocated_cents", minimum=0)
    total_gst = _stored_int(final_row["total_gst_cents"], "total_gst_cents", minimum=0)
    final_residual = _stored_int(final_row["residual_cents"], "finalization.residual_cents", minimum=0)
    final_cash = _stored_int(final_row["bank_cash_snapshot_cents"], "finalization.bank_cash_snapshot_cents", minimum=0)
    if line_count != len(lines) or stored_component_count != component_count:
        raise _integrity_error("finalization counts do not reconcile")
    if total_allocated != sum(line["gross_cents"] for line in lines) or total_gst != sum(line["gst_cents"] for line in lines):
        raise _integrity_error("finalization totals do not reconcile to lines")
    if final_residual != parent["residual_cents"] or final_cash != parent["bank_cash_snapshot_cents"]:
        raise _integrity_error("finalization snapshots do not match the parent")
    if total_allocated + final_residual != final_cash:
        raise _integrity_error("finalization monetary totals do not reconcile")

    before_vector = _stored_vector(final_row["before_vector_json"], "before_vector_json", allow_negative=False)
    requested_vector = _stored_vector(final_row["requested_after_vector_json"], "requested_after_vector_json", allow_negative=False)
    vector_diff = _stored_vector(final_row["vector_diff_json"], "vector_diff_json", allow_negative=True)
    final_created_at, final_created_text = _stored_timestamp(final_row["created_at"], "finalization.created_at")
    finalized_at, finalized_text = _stored_timestamp(final_row["finalized_at"], "finalized_at")
    if final_created_at != created_at or finalized_at < final_created_at:
        raise _integrity_error("finalization timestamps do not match the parent")

    intent_payload = _persisted_intent_payload(
        parent,
        lines,
        {"before_vector": before_vector, "requested_after_vector": requested_vector, "vector_diff": vector_diff},
    )
    if _hash_payload(intent_payload) != parent["intent_hash"]:
        raise _integrity_error("intent hash does not match persisted authority content")

    parent_payload = {
        **parent,
        "created_at": created_text,
        "expires_at": expires_text,
    }
    final_payload = {
        "line_count": line_count,
        "component_count": stored_component_count,
        "total_allocated_cents": total_allocated,
        "total_gst_cents": total_gst,
        "residual_cents": final_residual,
        "bank_cash_snapshot_cents": final_cash,
        "before_vector": before_vector,
        "requested_after_vector": requested_vector,
        "vector_diff": vector_diff,
        "created_at": final_created_text,
        "finalized_at": finalized_text,
    }
    expected_payload, computed_hash = _sealed_payload(parent_payload, lines, final_payload)
    parent_hash = _stored_text(parent_row["proposal_hash"], "proposal_hash")
    final_hash = _stored_text(final_row["proposal_hash"], "finalization.proposal_hash")
    if parent_hash != computed_hash or final_hash != computed_hash:
        raise _integrity_error("proposal hash does not seal the reconstructed envelope")
    if not _LOWER_SHA256_RE.fullmatch(parent_hash):
        raise _integrity_error("proposal hash is malformed")
    canonical_payload = _stored_json(final_row["canonical_payload_json"], "canonical_payload_json")
    if not isinstance(canonical_payload, dict) or canonical_payload != expected_payload:
        raise _integrity_error("canonical payload has missing, extra, or mismatched fields")
    return {
        **expected_payload,
        "created_at_datetime": created_at,
        "expires_at_datetime": expires_at,
    }


def _decision_hash_payload(values: dict[str, Any]) -> dict[str, Any]:
    return decision_hash_payload(values)


def _load_sealed_proposal(
    db: Session,
    *,
    proposal_id: int,
    company_id: str,
    company_generation: int,
) -> dict[str, Any]:
    row = db.execute(
        text("SELECT idempotency_key FROM allocation_review_proposals WHERE id=:id"),
        {"id": proposal_id},
    ).mappings().first()
    if row is None:
        raise _integrity_error("parent row is missing")
    proposal_key = _stored_text(row["idempotency_key"], "idempotency_key")
    if not proposal_key or proposal_key.strip() != proposal_key or len(proposal_key) > 128:
        raise _integrity_error("idempotency key is malformed")
    try:
        return _validate_complete_replay(
            db,
            proposal_id=proposal_id,
            company_id=company_id,
            company_generation=company_generation,
            idempotency_key=proposal_key,
        )
    except ProposalIntegrityError:
        raise
    except Exception as exc:
        raise _integrity_error("could not be completely verified") from exc


def _validated_decision_row(row: Any) -> dict[str, Any]:
    if row is None or set(row) != _DECISION_COLUMNS:
        raise _decision_integrity_error("row is missing or has unexpected fields")
    values = {
        "id": _stored_int(row["id"], "id", minimum=1),
        "proposal_id": _stored_int(row["proposal_id"], "proposal_id", minimum=1),
        "proposal_hash": _stored_text(row["proposal_hash"], "proposal_hash"),
        "intent_hash": _stored_text(row["intent_hash"], "intent_hash"),
        "decision_type": _stored_text(row["decision_type"], "decision_type"),
        "reviewer_subject_id": _stored_text(row["reviewer_subject_id"], "reviewer_subject_id"),
        "reviewer_membership_id": _stored_int(row["reviewer_membership_id"], "reviewer_membership_id", minimum=1),
        "company_id": _stored_text(row["company_id"], "company_id"),
        "company_generation": _stored_int(row["company_generation"], "company_generation", minimum=0),
        "reason": _stored_text(row["reason"], "reason"),
        "idempotency_key": _stored_text(row["idempotency_key"], "idempotency_key"),
        "decision_hash": _stored_text(row["decision_hash"], "decision_hash"),
    }
    _stored_timestamp(row["decided_at"], "decided_at")
    values["decided_at"] = row["decided_at"]
    if values["decision_type"] not in _DECISION_TYPES:
        raise _decision_integrity_error("decision_type is invalid")
    if not values["reviewer_subject_id"] or values["reviewer_subject_id"].strip() != values["reviewer_subject_id"]:
        raise _decision_integrity_error("reviewer subject is malformed")
    if len(values["reviewer_subject_id"]) > 128 or re.search(r"\s", values["reviewer_subject_id"]):
        raise _decision_integrity_error("reviewer subject is malformed")
    if not values["company_id"] or values["company_id"].strip() != values["company_id"]:
        raise _decision_integrity_error("company ID is malformed")
    if len(values["company_id"]) > 32 or re.search(r"\s", values["company_id"]):
        raise _decision_integrity_error("company ID is malformed")
    if not values["reason"] or values["reason"].strip() != values["reason"] or len(values["reason"]) > 1000:
        raise _decision_integrity_error("reason is malformed")
    if not values["idempotency_key"] or values["idempotency_key"].strip() != values["idempotency_key"] or len(values["idempotency_key"]) > 128:
        raise _decision_integrity_error("idempotency key is malformed")
    if not _LOWER_SHA256_RE.fullmatch(values["proposal_hash"]):
        raise _decision_integrity_error("proposal_hash is malformed")
    if not _LOWER_SHA256_RE.fullmatch(values["intent_hash"]):
        raise _decision_integrity_error("intent_hash is malformed")
    if not _LOWER_SHA256_RE.fullmatch(values["decision_hash"]):
        raise _decision_integrity_error("decision_hash is malformed")
    if canonical_decision_hash(values) != values["decision_hash"]:
        raise _decision_integrity_error("hash does not match canonical authority content")
    return values


def _verify_decision_and_proposal(db: Session, row: Any) -> dict[str, Any]:
    values = _validated_decision_row(row)
    sealed = _load_sealed_proposal(
        db,
        proposal_id=values["proposal_id"],
        company_id=values["company_id"],
        company_generation=values["company_generation"],
    )
    if (
        values["proposal_hash"] != sealed["proposal_hash"]
        or values["intent_hash"] != sealed["intent_hash"]
    ):
        raise _decision_integrity_error("is not bound to the exact sealed proposal hashes")
    if values["reviewer_subject_id"] == sealed["proposer_subject_id"]:
        raise _decision_integrity_error("violates stable-subject separation of duties")
    return {**values, "sealed_proposal": sealed}


def _decision_result(values: dict[str, Any], *, replayed: bool) -> AllocationReviewDecisionResult:
    return AllocationReviewDecisionResult(
        decision_id=values["id"],
        proposal_id=values["proposal_id"],
        proposal_hash=values["proposal_hash"],
        intent_hash=values["intent_hash"],
        decision_type=values["decision_type"],
        reviewer_subject_id=values["reviewer_subject_id"],
        reviewer_membership_id=values["reviewer_membership_id"],
        company_id=values["company_id"],
        company_generation=values["company_generation"],
        reason=values["reason"],
        decided_at=values["decided_at"],
        idempotency_key=values["idempotency_key"],
        decision_hash=values["decision_hash"],
        replayed=replayed,
    )


def _read_allocation_review_decision(
    db: Session,
    *,
    decision_id: int,
    company_context: CompanyContext,
) -> AllocationReviewDecisionResult:
    """Read and verify a decision and its referenced sealed proposal."""
    if not isinstance(company_context, CompanyContext):
        raise AllocationReviewDecisionValidationError("company_context must be a CompanyContext")
    if type(decision_id) is not int or decision_id < 1:
        raise AllocationReviewDecisionValidationError("decision_id must be a positive integer")
    row = db.execute(
        text("SELECT * FROM allocation_review_decisions WHERE id=:id"),
        {"id": decision_id},
    ).mappings().first()
    if row is None:
        raise AllocationReviewDecisionValidationError("decision does not exist")
    values = _verify_decision_and_proposal(db, row)
    if (
        values["company_id"] != company_context.company_id
        or values["company_generation"] != company_context.generation
    ):
        raise AllocationReviewDecisionValidationError("decision company scope mismatch")
    return _decision_result(values, replayed=False)


def _validate_reviewer(
    authorized_reviewer: AuthorizedCompanyPrincipal,
    company_context: CompanyContext,
) -> None:
    if type(authorized_reviewer) is not AuthorizedCompanyPrincipal:
        raise AllocationReviewDecisionValidationError(
            "authorized_reviewer must be an AuthorizedCompanyPrincipal"
        )
    if authorized_reviewer.capability != "allocation_review_decide":
        raise AllocationReviewDecisionValidationError(
            "Principal lacks the allocation_review_decide capability"
        )
    if not isinstance(company_context, CompanyContext):
        raise AllocationReviewDecisionValidationError("company_context must be a CompanyContext")
    if (
        authorized_reviewer.company_id != company_context.company_id
        or authorized_reviewer.company_generation != company_context.generation
    ):
        raise AllocationReviewDecisionValidationError("Authorized reviewer company scope mismatch")
    if type(authorized_reviewer.company_generation) is not int or authorized_reviewer.company_generation < 0:
        raise AllocationReviewDecisionValidationError("reviewer company generation is malformed")
    if not isinstance(authorized_reviewer.authorization_at, datetime):
        raise AllocationReviewDecisionValidationError("reviewer authorization snapshot timestamp is malformed")
    subject_id = authorized_reviewer.subject_id
    if (
        not isinstance(subject_id, str)
        or not subject_id
        or subject_id != subject_id.strip()
        or len(subject_id) > 128
        or re.search(r"\s", subject_id)
    ):
        raise AllocationReviewDecisionValidationError("reviewer subject ID is malformed")
    if type(authorized_reviewer.membership_id) is not int or authorized_reviewer.membership_id < 1:
        raise AllocationReviewDecisionValidationError("reviewer membership ID is malformed")


def _validate_live_proposal_state(
    db: Session,
    *,
    sealed: dict[str, Any],
    books_locked_through: date | None | object,
    knowledge_as_of: datetime,
) -> None:
    finalization = sealed["finalization"]
    lines = [
        {
            "source_kind": line["source_kind"],
            "invoice_or_bill_id": line["invoice_or_bill_id"],
            "gross_cents": line["gross_cents"],
            "gst_cents": line["gst_cents"],
            "tax_components": [
                (component["tax_code"], component["gross_cents"], component["gst_cents"])
                for component in line["tax_components"]
            ],
        }
        for line in sealed["lines"]
    ]
    try:
        prepared = prepare_allocation_intent(
            db=db,
            bank_transaction_id=sealed["bank_transaction_id"],
            operation=sealed["operation"],
            effective_date=sealed["effective_date"],
            expected_prior_version=sealed["expected_prior_version"],
            lines=lines,
            residual_cents=sealed["residual_cents"],
            residual_account_id=sealed["residual_account_id"],
            baseline_finalization_id=sealed["baseline_finalization_id"],
            books_locked_through=books_locked_through,
            knowledge_as_of=knowledge_as_of,
            evidence_reference=sealed["evidence_reference"],
            evidence_digest=sealed["evidence_digest"],
            reason=sealed["reason"],
        )
    except Exception as exc:
        raise AllocationReviewDecisionValidationError(
            "Proposal is expired, stale, locked, or no longer matches authoritative financial state"
        ) from exc
    if (
        prepared.bank_cash_snapshot_cents != sealed["bank_cash_snapshot_cents"]
        or [list(item) for item in prepared.before_vector] != finalization["before_vector"]
        or [list(item) for item in prepared.requested_after_vector] != finalization["requested_after_vector"]
        or [list(item) for item in prepared.vector_diff] != finalization["vector_diff"]
    ):
        raise AllocationReviewDecisionValidationError(
            "Proposal no longer matches authoritative allocation or bank-cash state"
        )


def _record_allocation_review_decision(
    db: Session,
    *,
    authorized_reviewer: AuthorizedCompanyPrincipal,
    company_context: CompanyContext,
    proposal_id: int,
    decision_type: str,
    reason: str,
    idempotency_key: str,
    books_locked_through: date | None | object = _MISSING_LOCK_CONTEXT,
) -> AllocationReviewDecisionResult:
    """Low-level decision writer. Only the trusted coordinator may call this."""
    _validate_reviewer(authorized_reviewer, company_context)
    if type(proposal_id) is not int or proposal_id < 1:
        raise AllocationReviewDecisionValidationError("proposal_id must be a positive integer")
    if not isinstance(decision_type, str) or decision_type not in _DECISION_TYPES:
        raise AllocationReviewDecisionValidationError("decision_type must be approved or rejected")
    if not isinstance(reason, str) or not reason.strip() or reason != reason.strip() or len(reason) > 1000:
        raise AllocationReviewDecisionValidationError("reason must be canonical, nonblank, and at most 1000 characters")
    if (
        not isinstance(idempotency_key, str)
        or not idempotency_key.strip()
        or idempotency_key != idempotency_key.strip()
        or len(idempotency_key) > 128
    ):
        raise AllocationReviewDecisionValidationError("idempotency_key must be canonical, nonblank, and at most 128 characters")
    if books_locked_through is _MISSING_LOCK_CONTEXT:
        raise AllocationReviewDecisionValidationError("a fresh books_locked_through snapshot is required")
    if isinstance(books_locked_through, datetime):
        books_locked_through = books_locked_through.date()
    if books_locked_through is not None and not isinstance(books_locked_through, date):
        raise AllocationReviewDecisionValidationError("books_locked_through must be a date or None")

    begin_sqlite_immediate(db)
    matches = db.execute(
        text(
            "SELECT * FROM allocation_review_decisions WHERE proposal_id=:proposal_id "
            "OR (company_id=:company_id AND company_generation=:company_generation "
            "AND idempotency_key=:idempotency_key) ORDER BY id"
        ),
        {
            "proposal_id": proposal_id,
            "company_id": company_context.company_id,
            "company_generation": company_context.generation,
            "idempotency_key": idempotency_key,
        },
    ).mappings().all()
    if len(matches) > 2:
        raise _decision_integrity_error("has multiple conflicting uniqueness matches")
    verified = [_verify_decision_and_proposal(db, row) for row in matches]
    for existing in verified:
        if existing["company_id"] == company_context.company_id and existing["company_generation"] == company_context.generation:
            continue
        if existing["proposal_id"] == proposal_id:
            raise AllocationReviewDecisionConflictError("Proposal already has a decision in another company scope")

    by_proposal = [item for item in verified if item["proposal_id"] == proposal_id]
    by_key = [
        item for item in verified
        if item["company_id"] == company_context.company_id
        and item["company_generation"] == company_context.generation
        and item["idempotency_key"] == idempotency_key
    ]
    if by_proposal or by_key:
        if len(by_proposal) == 1 and len(by_key) == 1 and by_proposal[0]["id"] == by_key[0]["id"]:
            existing = by_proposal[0]
            semantic_match = (
                existing["decision_type"] == decision_type
                and existing["reviewer_subject_id"] == authorized_reviewer.subject_id
                and existing["reviewer_membership_id"] == authorized_reviewer.membership_id
                and existing["company_id"] == company_context.company_id
                and existing["company_generation"] == company_context.generation
                and existing["reason"] == reason
                and existing["idempotency_key"] == idempotency_key
            )
            if semantic_match:
                return _decision_result(existing, replayed=True)
        raise AllocationReviewDecisionConflictError(
            "Proposal or scoped idempotency key is already bound to a different decision"
        )

    sealed = _load_sealed_proposal(
        db,
        proposal_id=proposal_id,
        company_id=company_context.company_id,
        company_generation=company_context.generation,
    )
    if authorized_reviewer.subject_id == sealed["proposer_subject_id"]:
        raise AllocationReviewDecisionValidationError("A proposer may not decide their own allocation proposal")

    decided_at = _coerce_clock()
    if _as_utc(authorized_reviewer.authorization_at) > decided_at:
        raise AllocationReviewDecisionValidationError("reviewer authorization snapshot is from the future")
    if decided_at >= sealed["expires_at_datetime"]:
        raise AllocationReviewDecisionValidationError("Proposal has expired")
    _validate_live_proposal_state(
        db,
        sealed=sealed,
        books_locked_through=books_locked_through,
        knowledge_as_of=decided_at,
    )

    values = {
        "proposal_id": proposal_id,
        "proposal_hash": sealed["proposal_hash"],
        "intent_hash": sealed["intent_hash"],
        "decision_type": decision_type,
        "reviewer_subject_id": authorized_reviewer.subject_id,
        "reviewer_membership_id": authorized_reviewer.membership_id,
        "company_id": company_context.company_id,
        "company_generation": company_context.generation,
        "reason": reason,
        "decided_at": _canonical_timestamp(decided_at),
        "idempotency_key": idempotency_key,
    }
    decision_hash = canonical_decision_hash(values)
    decision_id = db.execute(
        text(
            "INSERT INTO allocation_review_decisions (proposal_id, proposal_hash, intent_hash, decision_type, "
            "reviewer_subject_id, reviewer_membership_id, company_id, company_generation, reason, decided_at, "
            "idempotency_key, decision_hash) VALUES (:proposal_id, :proposal_hash, :intent_hash, :decision_type, "
            ":reviewer_subject_id, :reviewer_membership_id, :company_id, :company_generation, :reason, :decided_at, "
            ":idempotency_key, :decision_hash)"
        ),
        {**values, "decision_hash": decision_hash},
    ).lastrowid
    return _decision_result(
        {"id": int(decision_id), **values, "decision_hash": decision_hash},
        replayed=False,
    )


def _current_decision_authority(
    master_db: Session,
    *,
    authenticated_reviewer: AuthenticatedPrincipal,
    company_context: CompanyContext,
    company_registry_generation_id: str,
) -> tuple[AuthorizedCompanyPrincipal, date | None]:
    from ..models.master import Company

    if type(authenticated_reviewer) is not AuthenticatedPrincipal:
        raise AllocationReviewDecisionValidationError(
            "authenticated_reviewer must be a trusted AuthenticatedPrincipal"
        )
    if (
        not isinstance(company_registry_generation_id, str)
        or not company_registry_generation_id
        or company_registry_generation_id != company_registry_generation_id.strip()
    ):
        raise AllocationReviewDecisionValidationError(
            "company_registry_generation_id must be canonical and nonblank"
        )
    company = master_db.get(Company, company_context.company_id)
    if company is None:
        raise AllocationReviewDecisionValidationError("Company is not present in the master registry")
    if company.generation_id != company_registry_generation_id:
        raise AllocationReviewDecisionValidationError("Company registry generation mismatch")
    if (
        company_context.registry_uuid is not None
        and company_context.registry_uuid != company_registry_generation_id
    ):
        raise AllocationReviewDecisionValidationError("Company registry UUID context mismatch")
    bound_company_context = CompanyContext(
        company_context.company_id,
        company_context.generation,
        company_registry_generation_id,
    )
    operation_at = _coerce_clock()
    reviewer = require_allocation_review_capability(
        master_db,
        authenticated_reviewer,
        bound_company_context,
        "allocation_review_decide",
        operation_at,
    )
    return reviewer, company.books_locked_through


def _cleanup_coordinated_sessions(
    company_db: Session | None,
    master_db: Session | None,
) -> None:
    operational_error = sys.exception()
    cleanup_errors: list[BaseException] = []
    for session in (company_db, master_db):
        if session is None:
            continue
        for cleanup in (session.rollback, session.close):
            try:
                cleanup()
            except BaseException as exc:
                cleanup_errors.append(exc)
    if not cleanup_errors:
        return

    if operational_error is not None:
        for error in cleanup_errors:
            if hasattr(operational_error, "add_note"):
                operational_error.add_note(f"Session cleanup also failed: {error!r}")
        return

    primary_error, *secondary_errors = cleanup_errors
    for error in secondary_errors:
        if hasattr(primary_error, "add_note"):
            primary_error.add_note(f"Additional session cleanup failure: {error!r}")
    raise primary_error


def _coordinate_allocation_review_proposal(
    *,
    master_session_factory: Callable[[], Session],
    company_session_factory: Callable[[str], Session],
    authenticated_reviewer: AuthenticatedPrincipal,
    company_context: CompanyContext,
    company_registry_generation_id: str,
    proposal_id: int,
    decision_type: str,
    reason: str,
    idempotency_key: str,
) -> AllocationReviewDecisionResult:
    """Coordinate current master authorization and lock state through commit.

    The coordinator owns both sessions' final commit/rollback. It holds a
    master SQLite ``BEGIN IMMEDIATE`` transaction while resolving current
    authorization and the period lock, then keeps that lock until the company
    decision transaction commits or rolls back. This serializes all writers
    to the same master SQLite file; it does not create a distributed atomic
    transaction across the master and company databases.
    """
    if not isinstance(company_context, CompanyContext):
        raise AllocationReviewDecisionValidationError("company_context must be a CompanyContext")
    from ..db.company import company_lifecycle_lock
    from ..db.master import begin_master_immediate

    master_db: Session | None = None
    company_db: Session | None = None
    with company_lifecycle_lock(company_context.company_id):
        try:
            master_db = master_session_factory()
            begin_master_immediate(master_db)
            authorized_reviewer, books_locked_through = _current_decision_authority(
                master_db,
                authenticated_reviewer=authenticated_reviewer,
                company_context=company_context,
                company_registry_generation_id=company_registry_generation_id,
            )
            company_db = company_session_factory(company_context.company_id)
            begin_sqlite_immediate(company_db)
            result = _record_allocation_review_decision(
                company_db,
                authorized_reviewer=authorized_reviewer,
                company_context=company_context,
                proposal_id=proposal_id,
                decision_type=decision_type,
                reason=reason,
                idempotency_key=idempotency_key,
                books_locked_through=books_locked_through,
            )
            company_db.commit()
            return result
        finally:
            _cleanup_coordinated_sessions(company_db, master_db)


def decide_allocation_review_proposal(
    *,
    authenticated_reviewer: AuthenticatedPrincipal,
    company_context: CompanyContext,
    company_registry_generation_id: str,
    proposal_id: int,
    decision_type: str,
    reason: str,
    idempotency_key: str,
) -> AllocationReviewDecisionResult:
    """Use application-owned database factories for a coordinated decision."""
    from ..db.company import company_session
    from ..db.master import MasterSession

    return _coordinate_allocation_review_proposal(
        master_session_factory=MasterSession,
        company_session_factory=company_session,
        authenticated_reviewer=authenticated_reviewer,
        company_context=company_context,
        company_registry_generation_id=company_registry_generation_id,
        proposal_id=proposal_id,
        decision_type=decision_type,
        reason=reason,
        idempotency_key=idempotency_key,
    )


def _coordinate_read_allocation_review_decision(
    *,
    master_session_factory: Callable[[], Session],
    company_session_factory: Callable[[str], Session],
    authenticated_reviewer: AuthenticatedPrincipal,
    company_context: CompanyContext,
    company_registry_generation_id: str,
    decision_id: int,
) -> AllocationReviewDecisionResult:
    """Read a decision only after current decision capability is resolved."""
    if not isinstance(company_context, CompanyContext):
        raise AllocationReviewDecisionValidationError("company_context must be a CompanyContext")
    from ..db.company import company_lifecycle_lock
    from ..db.master import begin_master_immediate

    master_db: Session | None = None
    company_db: Session | None = None
    with company_lifecycle_lock(company_context.company_id):
        try:
            master_db = master_session_factory()
            begin_master_immediate(master_db)
            _current_decision_authority(
                master_db,
                authenticated_reviewer=authenticated_reviewer,
                company_context=company_context,
                company_registry_generation_id=company_registry_generation_id,
            )
            company_db = company_session_factory(company_context.company_id)
            return _read_allocation_review_decision(
                company_db,
                decision_id=decision_id,
                company_context=company_context,
            )
        finally:
            _cleanup_coordinated_sessions(company_db, master_db)


def read_allocation_review_decision(
    *,
    authenticated_reviewer: AuthenticatedPrincipal,
    company_context: CompanyContext,
    company_registry_generation_id: str,
    decision_id: int,
) -> AllocationReviewDecisionResult:
    """Read with current authorization using application-owned DB factories."""
    from ..db.company import company_session
    from ..db.master import MasterSession

    return _coordinate_read_allocation_review_decision(
        master_session_factory=MasterSession,
        company_session_factory=company_session,
        authenticated_reviewer=authenticated_reviewer,
        company_context=company_context,
        company_registry_generation_id=company_registry_generation_id,
        decision_id=decision_id,
    )


def create_allocation_review_proposal(
    db: Session,
    *,
    authorized_proposer: AuthorizedCompanyPrincipal,
    company_context: CompanyContext,
    bank_transaction_id: int,
    operation: str,
    effective_date: date | str,
    expected_prior_version: int,
    lines: list[dict[str, Any]],
    residual_cents: int,
    residual_account_id: int | None,
    baseline_finalization_id: int,
    books_locked_through: date | None,
    evidence_reference: str,
    evidence_digest: str,
    evidence_bytes: bytes | None = None,
    reason: str,
    idempotency_key: str,
) -> AllocationReviewProposalResult:
    """Create one immutable proposal; the caller owns commit and rollback."""
    if type(authorized_proposer) is not AuthorizedCompanyPrincipal:
        raise AllocationReviewProposalValidationError("authorized_proposer must be an AuthorizedCompanyPrincipal")
    if authorized_proposer.capability != "allocation_review_propose":
        raise AllocationReviewProposalValidationError("Principal lacks the allocation_review_propose capability")
    if not isinstance(company_context, CompanyContext):
        raise AllocationReviewProposalValidationError("company_context must be a CompanyContext")
    if books_locked_through is None:
        raise AllocationReviewProposalValidationError("books_locked_through is required as detached accounting lock context")
    if authorized_proposer.company_id != company_context.company_id:
        raise AllocationReviewProposalValidationError("Authorized principal company mismatch")
    if authorized_proposer.company_generation != company_context.generation:
        raise AllocationReviewProposalValidationError("Authorized principal generation mismatch")

    if not isinstance(evidence_reference, str) or evidence_reference.strip() == "" or evidence_reference != evidence_reference.strip():
        raise AllocationReviewProposalValidationError("evidence_reference must be canonical and nonblank")
    if len(evidence_reference) > 500:
        raise AllocationReviewProposalValidationError("evidence_reference exceeds the 500-character limit")
    if not isinstance(evidence_digest, str) or not _LOWER_SHA256_RE.fullmatch(evidence_digest):
        raise AllocationReviewProposalValidationError("evidence_digest must be lowercase 64-character SHA-256")
    if evidence_bytes is not None:
        if not isinstance(evidence_bytes, bytes):
            raise AllocationReviewProposalValidationError("evidence_bytes must be bytes")
        if hashlib.sha256(evidence_bytes).hexdigest() != evidence_digest:
            raise AllocationReviewProposalValidationError("evidence bytes do not match evidence_digest")
    if not isinstance(reason, str) or not reason.strip() or reason != reason.strip():
        raise AllocationReviewProposalValidationError("reason must be canonical and nonblank")
    if len(reason) > 1000:
        raise AllocationReviewProposalValidationError("reason exceeds the 1000-character limit")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip() or idempotency_key != idempotency_key.strip():
        raise AllocationReviewProposalValidationError("idempotency_key must be canonical and nonblank")
    if len(idempotency_key) > 128:
        raise AllocationReviewProposalValidationError("idempotency_key exceeds the 128-character limit")

    begin_sqlite_immediate(db)
    existing = db.execute(
        text(
            "SELECT id FROM allocation_review_proposals "
            "WHERE company_id=:company_id AND company_generation=:company_generation "
            "AND idempotency_key=:idempotency_key ORDER BY id DESC LIMIT 2"
        ),
        {
            "company_id": company_context.company_id,
            "company_generation": company_context.generation,
            "idempotency_key": idempotency_key,
        },
    ).scalars().all()
    if len(existing) > 1:
        raise ProposalIntegrityError("Scoped idempotency key has multiple proposal parents")
    if existing:
        proposal_id = _stored_int(existing[0], "id", minimum=1)
        sealed = _validate_complete_replay(
            db,
            proposal_id=proposal_id,
            company_id=company_context.company_id,
            company_generation=company_context.generation,
            idempotency_key=idempotency_key,
        )
        created_at = sealed["created_at_datetime"]
        prepared = prepare_allocation_intent(
            db=db,
            bank_transaction_id=bank_transaction_id,
            operation=operation,
            effective_date=effective_date,
            expected_prior_version=expected_prior_version,
            lines=lines,
            residual_cents=residual_cents,
            residual_account_id=residual_account_id,
            baseline_finalization_id=baseline_finalization_id,
            books_locked_through=books_locked_through,
            knowledge_as_of=created_at,
            evidence_reference=evidence_reference,
            evidence_digest=evidence_digest,
            reason=reason,
        )
        intent_hash = _hash_payload(
            _canonical_intent_payload(prepared, authorized_proposer, company_context)
        )
        if intent_hash != sealed["intent_hash"]:
            raise ProposalIdempotencyConflictError(
                "idempotency_key is already bound to a different allocation review intent"
            )
        return AllocationReviewProposalResult(
            proposal_id=proposal_id,
            company_id=company_context.company_id,
            company_generation=company_context.generation,
            operation=operation,
            expected_prior_version=expected_prior_version,
            intent_hash=intent_hash,
            proposal_hash=sealed["proposal_hash"],
            replayed=True,
        )

    created_at = _coerce_clock()
    created_text = _canonical_timestamp(created_at)
    expires_at = created_at + _ALLOCATION_REVIEW_PROPOSAL_TTL
    expires_text = _canonical_timestamp(expires_at)
    if expires_at <= created_at:
        raise AllocationReviewProposalValidationError("expires_at must be later than created_at")

    prepared = prepare_allocation_intent(
        db=db,
        bank_transaction_id=bank_transaction_id,
        operation=operation,
        effective_date=effective_date,
        expected_prior_version=expected_prior_version,
        lines=lines,
        residual_cents=residual_cents,
        residual_account_id=residual_account_id,
        baseline_finalization_id=baseline_finalization_id,
        books_locked_through=books_locked_through,
        knowledge_as_of=created_at,
        evidence_reference=evidence_reference,
        evidence_digest=evidence_digest,
        reason=reason,
    )

    intent_hash = _hash_payload(_canonical_intent_payload(prepared, authorized_proposer, company_context))

    duplicate = db.execute(
        text(
            "SELECT id FROM allocation_review_proposals "
            "WHERE company_id=:company_id AND company_generation=:company_generation AND intent_hash=:intent_hash LIMIT 1"
        ),
        {
            "company_id": company_context.company_id,
            "company_generation": company_context.generation,
            "intent_hash": intent_hash,
        },
    ).first()
    if duplicate is not None:
        raise DuplicateProposalIntentError("The identical intent is already bound to an idempotency key")

    ordered_lines = sorted(prepared.lines, key=_canonical_line_tuple)
    line_payload = [
        {
            "line_order": line_order,
            "source_kind": line.source_kind,
            "invoice_or_bill_id": line.invoice_or_bill_id,
            "gross_cents": line.gross_cents,
            "gst_cents": line.gst_cents,
            "tax_components": [
                {
                    "component_order": component_order,
                    "tax_code": code,
                    "gross_cents": gross,
                    "gst_cents": gst,
                }
                for component_order, (code, gross, gst) in enumerate(sorted(line.tax_components))
            ],
        }
        for line_order, line in enumerate(ordered_lines)
    ]
    component_count = sum(len(line.tax_components) for line in ordered_lines)
    total_allocated = sum(line.gross_cents for line in ordered_lines)
    total_gst = sum(line.gst_cents for line in ordered_lines)
    parent_payload = {
        "company_id": company_context.company_id,
        "company_generation": company_context.generation,
        "proposer_subject_id": authorized_proposer.subject_id,
        "proposer_membership_id": authorized_proposer.membership_id,
        "bank_transaction_id": bank_transaction_id,
        "operation": prepared.operation,
        "expected_prior_version": expected_prior_version,
        "effective_date": prepared.effective_date.isoformat(),
        "baseline_finalization_id": baseline_finalization_id,
        "bank_cash_snapshot_cents": prepared.bank_cash_snapshot_cents,
        "residual_cents": prepared.residual_cents,
        "residual_account_id": prepared.residual_account_id,
        "evidence_reference": evidence_reference,
        "evidence_digest": evidence_digest,
        "reason": reason,
        "canonicalization_version": prepared.canonicalization_version,
        "intent_hash": intent_hash,
        "idempotency_key": idempotency_key,
        "created_at": created_text,
        "expires_at": expires_text,
    }
    finalization_payload = {
        "line_count": len(ordered_lines),
        "component_count": component_count,
        "total_allocated_cents": total_allocated,
        "total_gst_cents": total_gst,
        "residual_cents": prepared.residual_cents,
        "bank_cash_snapshot_cents": prepared.bank_cash_snapshot_cents,
        "before_vector": [list(item) for item in prepared.before_vector],
        "requested_after_vector": [list(item) for item in prepared.requested_after_vector],
        "vector_diff": [list(item) for item in prepared.vector_diff],
        "created_at": created_text,
        "finalized_at": created_text,
    }
    proposal_payload, proposal_hash = _sealed_payload(parent_payload, line_payload, finalization_payload)

    try:
        proposal_id = db.execute(
            text(
                "INSERT INTO allocation_review_proposals (company_id, company_generation, proposer_subject_id, proposer_membership_id, "
                "bank_transaction_id, operation, expected_prior_version, effective_date, baseline_finalization_id, bank_cash_snapshot_cents, "
                "residual_cents, residual_account_id, evidence_reference, evidence_digest, reason, canonicalization_version, intent_hash, "
                "idempotency_key, proposal_hash, created_at, expires_at) VALUES (:company_id, :company_generation, :proposer_subject_id, "
                ":proposer_membership_id, :bank_transaction_id, :operation, :expected_prior_version, :effective_date, :baseline_finalization_id, "
                ":bank_cash_snapshot_cents, :residual_cents, :residual_account_id, :evidence_reference, :evidence_digest, :reason, "
                ":canonicalization_version, :intent_hash, :idempotency_key, :proposal_hash, :created_at, :expires_at)"
            ),
            {
                "company_id": company_context.company_id,
                "company_generation": company_context.generation,
                "proposer_subject_id": authorized_proposer.subject_id,
                "proposer_membership_id": authorized_proposer.membership_id,
                "bank_transaction_id": bank_transaction_id,
                "operation": prepared.operation,
                "expected_prior_version": expected_prior_version,
                "effective_date": prepared.effective_date.isoformat(),
                "baseline_finalization_id": baseline_finalization_id,
                "bank_cash_snapshot_cents": prepared.bank_cash_snapshot_cents,
                "residual_cents": prepared.residual_cents,
                "residual_account_id": prepared.residual_account_id,
                "evidence_reference": evidence_reference,
                "evidence_digest": evidence_digest,
                "reason": reason,
                "canonicalization_version": prepared.canonicalization_version,
                "intent_hash": intent_hash,
                "idempotency_key": idempotency_key,
                "proposal_hash": proposal_hash,
                "created_at": created_text,
                "expires_at": expires_text,
            },
        ).lastrowid

        for line_order, line in enumerate(ordered_lines):
            line_id = db.execute(
                text(
                    "INSERT INTO allocation_review_proposal_lines (proposal_id, line_order, source_kind, invoice_or_bill_id, gross_cents, gst_cents) "
                    "VALUES (:proposal_id, :line_order, :source_kind, :invoice_or_bill_id, :gross_cents, :gst_cents)"
                ),
                {
                    "proposal_id": proposal_id,
                    "line_order": line_order,
                    "source_kind": line.source_kind,
                    "invoice_or_bill_id": line.invoice_or_bill_id,
                    "gross_cents": line.gross_cents,
                    "gst_cents": line.gst_cents,
                },
            ).lastrowid
            for component_order, (code, gross, gst) in enumerate(sorted(line.tax_components)):
                db.execute(
                    text(
                        "INSERT INTO allocation_review_proposal_tax_components (proposal_line_id, component_order, tax_code, gross_cents, gst_cents) "
                        "VALUES (:proposal_line_id, :component_order, :tax_code, :gross_cents, :gst_cents)"
                    ),
                    {
                        "proposal_line_id": line_id,
                        "component_order": component_order,
                        "tax_code": code,
                        "gross_cents": gross,
                        "gst_cents": gst,
                    },
                )

        db.execute(
            text(
                "INSERT INTO allocation_review_proposal_finalizations (proposal_id, line_count, component_count, total_allocated_cents, "
                "total_gst_cents, residual_cents, bank_cash_snapshot_cents, before_vector_json, requested_after_vector_json, "
                "vector_diff_json, canonical_payload_json, proposal_hash, created_at, finalized_at) "
                "VALUES (:proposal_id, :line_count, :component_count, :total_allocated_cents, :total_gst_cents, :residual_cents, "
                ":bank_cash_snapshot_cents, :before_vector_json, :requested_after_vector_json, :vector_diff_json, :canonical_payload_json, "
                ":proposal_hash, :created_at, :finalized_at)"
            ),
            {
                "proposal_id": proposal_id,
                "line_count": len(ordered_lines),
                "component_count": component_count,
                "total_allocated_cents": total_allocated,
                "total_gst_cents": total_gst,
                "residual_cents": prepared.residual_cents,
                "bank_cash_snapshot_cents": prepared.bank_cash_snapshot_cents,
                "before_vector_json": _canonical_json(list(prepared.before_vector)),
                "requested_after_vector_json": _canonical_json(list(prepared.requested_after_vector)),
                "vector_diff_json": _canonical_json(list(prepared.vector_diff)),
                "canonical_payload_json": _canonical_json(proposal_payload),
                "proposal_hash": proposal_hash,
                "created_at": created_text,
                "finalized_at": created_text,
            },
        )
    except Exception as exc:
        raise AllocationReviewProposalWriteError("Failed to persist immutable allocation review proposal") from exc

    return AllocationReviewProposalResult(
        proposal_id=int(proposal_id),
        company_id=company_context.company_id,
        company_generation=company_context.generation,
        operation=prepared.operation,
        expected_prior_version=expected_prior_version,
        intent_hash=intent_hash,
        proposal_hash=proposal_hash,
        replayed=False,
    )
