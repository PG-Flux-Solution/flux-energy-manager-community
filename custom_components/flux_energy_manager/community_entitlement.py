"""Local Community test context, without production entitlement authority."""

from dataclasses import dataclass
from enum import StrEnum
from typing import ClassVar

from .device_counting import COMMUNITY_LIMIT, CommunityCountPreview, QuotaStatus


class QuotaDiagnosticStatus(StrEnum):
    NO_PREVIEW = "no_preview"
    SCOPE_MISMATCH = "scope_mismatch"
    AVAILABLE = "available"


@dataclass(frozen=True, slots=True)
class CommunityQuotaDiagnostic:
    """Quota evidence for the requested scope only."""

    status: QuotaDiagnosticStatus
    preview: CommunityCountPreview | None = None

    @property
    def quota_status(self) -> QuotaStatus | None:
        return self.preview.quota_status if self.preview is not None else None


@dataclass(frozen=True, slots=True)
class CommunityTestContext:
    """Synthetic Community context with no admission or entitlement decision.

    The scope comes from the caller. Quota evidence neither authenticates
    that scope nor establishes any right to use or manage a device.
    """

    scope: str
    quota: CommunityQuotaDiagnostic
    consumer_limit: ClassVar[int] = COMMUNITY_LIMIT
    test_only: ClassVar[bool] = True
    production_entitlement_confirmed: ClassVar[bool] = False


def build_community_test_context(
    scope: str, preview: CommunityCountPreview | None = None,
) -> CommunityTestContext:
    """Build an offline test context and keep foreign quota data out of it."""
    if not isinstance(scope, str) or not scope.strip():
        raise ValueError("scope must be a non-empty string")
    if preview is None:
        quota = CommunityQuotaDiagnostic(QuotaDiagnosticStatus.NO_PREVIEW)
    elif preview.scope != scope:
        quota = CommunityQuotaDiagnostic(QuotaDiagnosticStatus.SCOPE_MISMATCH)
    else:
        quota = CommunityQuotaDiagnostic(QuotaDiagnosticStatus.AVAILABLE, preview)
    return CommunityTestContext(scope, quota)
