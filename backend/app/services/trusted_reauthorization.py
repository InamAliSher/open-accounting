"""Fail-closed reauthorization boundary pending A2.2 trusted authentication."""

from __future__ import annotations

from typing import Iterable

from app.services.authorization import ALLOCATION_REVIEW_CAPABILITIES, CompanyContext


REAUTHORIZATION_REASON_CODES = frozenset({"trusted_reauthorization"})
REAUTHORIZABLE_CAPABILITIES = ALLOCATION_REVIEW_CAPABILITIES - {
    "allocation_review_execute"
}


class TrustedReauthorizationError(RuntimeError):
    """The reauthorization request is invalid or cannot be trusted."""


class MissingTrustedReauthorizationActorError(TrustedReauthorizationError):
    """No trusted actor context was supplied."""


class UntrustedReauthorizationActorError(TrustedReauthorizationError):
    """The actor context did not originate from a trusted source."""


class TrustedReauthorizationUnavailableError(TrustedReauthorizationError):
    """A2.2 has not provided an enforceable actor authority source yet."""


class DuplicateActiveMembershipError(TrustedReauthorizationError):
    """An active membership already exists for this exact incarnation."""


class TrustedReauthorizationContext:
    """Opaque placeholder for the future trusted A2.2 adapter context.

    No issuer exists before A2.2. The public constructor intentionally fails,
    and even an internally forged instance cannot authorize this operation.
    """

    __slots__ = ()

    def __new__(cls):
        raise TypeError("Trusted reauthorization context has no issuer before A2.2")


def validate_reauthorization_reason_code(reason_code: object) -> str:
    if type(reason_code) is not str or reason_code not in REAUTHORIZATION_REASON_CODES:
        raise TrustedReauthorizationError("reason_code is not an allowed reauthorization code")
    return reason_code


def reauthorize_company_membership(
    master_db,
    *,
    authorization_context: object,
    subject_id: str,
    company_id: str,
    company_generation: int,
    registry_uuid: str,
    capabilities: Iterable[str],
    reason_code: str,
    authorized_at,
):
    """Reject issuance until a real trusted actor source is implemented.

    A2.1 has no authentication adapter capable of minting an unforgeable actor
    context. Caller-supplied subject IDs, resolver-shaped objects, and even a
    fabricated placeholder therefore cannot create membership or grant rows.
    """

    validate_reauthorization_reason_code(reason_code)
    CompanyContext(company_id, company_generation, registry_uuid)
    if isinstance(capabilities, (str, bytes)):
        raise TrustedReauthorizationError("capabilities must be a collection of names")
    requested = tuple(capabilities)
    if not requested or any(
        type(capability) is not str or capability not in REAUTHORIZABLE_CAPABILITIES
        for capability in requested
    ):
        raise TrustedReauthorizationError(
            "capabilities are empty, unsupported, or include execution authority"
        )
    if authorization_context is None:
        raise MissingTrustedReauthorizationActorError(
            "A trusted reauthorization actor is required"
        )
    if type(authorization_context) is not TrustedReauthorizationContext:
        raise UntrustedReauthorizationActorError(
            "Caller-supplied identities and lookalike contexts are not trusted"
        )
    raise TrustedReauthorizationUnavailableError(
        "No trusted A2.2 actor source is configured; reauthorization is disabled"
    )
