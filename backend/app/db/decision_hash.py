from __future__ import annotations

import hashlib
import json
from typing import Any


DECISION_CANONICALIZATION_VERSION = "allocation-review-decision-v1"
DECISION_HASH_FIELDS = (
    "proposal_id",
    "proposal_hash",
    "intent_hash",
    "decision_type",
    "reviewer_subject_id",
    "reviewer_membership_id",
    "company_id",
    "company_generation",
    "reason",
    "decided_at",
    "idempotency_key",
)


def decision_hash_payload(values: dict[str, Any]) -> dict[str, Any]:
    return {
        "canonicalization_version": DECISION_CANONICALIZATION_VERSION,
        **{field: values[field] for field in DECISION_HASH_FIELDS},
    }


def canonical_decision_hash(values: dict[str, Any]) -> str:
    canonical = json.dumps(
        decision_hash_payload(values),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def allocation_review_decision_hash(*values: Any) -> str:
    if len(values) != len(DECISION_HASH_FIELDS):
        return ""
    payload = dict(zip(DECISION_HASH_FIELDS, values, strict=True))
    try:
        return canonical_decision_hash(payload)
    except (TypeError, ValueError):
        return ""


def register_allocation_review_decision_hash(dbapi_connection: Any) -> None:
    dbapi_connection.create_function(
        "allocation_review_decision_hash",
        len(DECISION_HASH_FIELDS),
        allocation_review_decision_hash,
        deterministic=True,
    )