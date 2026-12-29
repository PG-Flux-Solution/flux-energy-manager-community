"""Local, allowlisted diagnosis codes for isolated Community test views."""

from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction
from math import isfinite
from typing import ClassVar

from .community_entitlement import QuotaDiagnosticStatus
from .community_local_state import CommunityLocalState, EntryIssue, ObservationValidity
from .device_counting import QuotaStatus
from .measurement_contract import Availability, Freshness, Measurement, MeasurementChannel, Quality


class DiagnosticCode(StrEnum):
    AVAILABLE = "available"
    MISSING = "missing"
    INVALID = "invalid"
    STALE = "stale"
    UNKNOWN = "unknown"
    SCOPE_MISMATCH = "scope_mismatch"
    VALID = "valid"
    INSUFFICIENT = "insufficient"
    CONFLICTING = "conflicting"
    NO_PREVIEW = "no_preview"
    BELOW_LIMIT = "below_limit"
    AT_LIMIT = "at_limit"
    EXCEEDED = "exceeded"
    INDETERMINATE = "indeterminate"


class ValueState(StrEnum):
    ZERO = "zero"
    NONZERO = "nonzero"


@dataclass(frozen=True, slots=True)
class Diagnostic:
    code: DiagnosticCode
    value_state: ValueState | None = None
    detail_codes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CommunityDiagnostics:
    entry: Diagnostic
    quota: Diagnostic
    measurement: Diagnostic
    cost: Diagnostic
    test_only: ClassVar[bool] = True
    production_entitlement_confirmed: ClassVar[bool] = False


# Map existing states to local codes. Only recognized status strings can
# become detail codes; free-text reasons are not copied.
_ENTRY = {
    ObservationValidity.VALID: DiagnosticCode.VALID,
    ObservationValidity.INSUFFICIENT: DiagnosticCode.INSUFFICIENT,
    ObservationValidity.CONFLICTING: DiagnosticCode.CONFLICTING,
}
_QUOTA = {
    QuotaStatus.BELOW_LIMIT: DiagnosticCode.BELOW_LIMIT,
    QuotaStatus.AT_LIMIT: DiagnosticCode.AT_LIMIT,
    QuotaStatus.EXCEEDED: DiagnosticCode.EXCEEDED,
    QuotaStatus.INDETERMINATE: DiagnosticCode.INDETERMINATE,
}
_COST = {
    "baseline_initialized": DiagnosticCode.AVAILABLE,
    "estimated": DiagnosticCode.AVAILABLE,
    "unchanged": DiagnosticCode.AVAILABLE,
    "unallocated_energy": DiagnosticCode.INSUFFICIENT,
    "counter_reset": DiagnosticCode.INSUFFICIENT,
    "out_of_order_counter": DiagnosticCode.INSUFFICIENT,
    "loading_storage": DiagnosticCode.INSUFFICIENT,
    "export_counter_not_configured": DiagnosticCode.MISSING,
    "storage_load_failed": DiagnosticCode.INVALID,
    "invalid_data": DiagnosticCode.INVALID,
}


def _entry_diagnostic(scope: str, state: CommunityLocalState) -> Diagnostic:
    if (state.observation is not None and state.observation.scope != scope
            or EntryIssue.SCOPE_MISMATCH in state.entry_issues):
        return Diagnostic(DiagnosticCode.SCOPE_MISMATCH)
    if EntryIssue.MISSING_OBSERVATION in state.entry_issues:
        return Diagnostic(DiagnosticCode.MISSING)
    if state.observation is None:
        return Diagnostic(DiagnosticCode.UNKNOWN)
    code = _ENTRY.get(state.validity, DiagnosticCode.UNKNOWN) if isinstance(
        state.validity, ObservationValidity,
    ) else DiagnosticCode.UNKNOWN
    details = tuple(issue.value for issue in EntryIssue if issue in state.entry_issues)
    return Diagnostic(code, detail_codes=details)


def _quota_diagnostic(scope: str, state: CommunityLocalState) -> Diagnostic:
    quota = state.quota
    preview = quota.preview
    if quota.status is QuotaDiagnosticStatus.SCOPE_MISMATCH or (preview is not None and preview.scope != scope):
        return Diagnostic(DiagnosticCode.SCOPE_MISMATCH)
    if quota.status is QuotaDiagnosticStatus.NO_PREVIEW and preview is None:
        return Diagnostic(DiagnosticCode.NO_PREVIEW)
    if quota.status is QuotaDiagnosticStatus.AVAILABLE and preview is not None:
        return Diagnostic(_QUOTA.get(quota.quota_status, DiagnosticCode.UNKNOWN))
    return Diagnostic(DiagnosticCode.UNKNOWN)


def _measurement_diagnostic(channel: MeasurementChannel | None, measurement: Measurement | None) -> Diagnostic:
    if measurement is None:
        return Diagnostic(DiagnosticCode.MISSING)
    if not isinstance(measurement, Measurement) or not isinstance(channel, MeasurementChannel):
        return Diagnostic(DiagnosticCode.UNKNOWN)
    if measurement.binding.channel != channel:
        return Diagnostic(DiagnosticCode.SCOPE_MISMATCH)
    if measurement.availability is Availability.MISSING:
        return Diagnostic(DiagnosticCode.MISSING)
    if measurement.availability is Availability.INVALID:
        return Diagnostic(DiagnosticCode.INVALID)
    if measurement.availability is not Availability.AVAILABLE:
        return Diagnostic(DiagnosticCode.UNKNOWN)
    if measurement.freshness is Freshness.STALE:
        return Diagnostic(DiagnosticCode.STALE)
    if measurement.freshness is not Freshness.FRESH:
        return Diagnostic(DiagnosticCode.UNKNOWN)
    value_state = ValueState.ZERO if measurement.value == 0 else ValueState.NONZERO
    quality = tuple(item.value for item in Quality if item is measurement.quality)
    return Diagnostic(DiagnosticCode.AVAILABLE, value_state, quality)


def _cost_diagnostic(scope: str, cost_scope: str | None, attributes: dict | None, value) -> Diagnostic:
    if attributes is None:
        return Diagnostic(DiagnosticCode.MISSING)
    if type(cost_scope) is not str or not cost_scope.strip() or type(attributes) is not dict:
        return Diagnostic(DiagnosticCode.UNKNOWN)
    if cost_scope != scope:
        return Diagnostic(DiagnosticCode.SCOPE_MISMATCH)
    status = attributes.get("status")
    if type(status) is not str:
        return Diagnostic(DiagnosticCode.UNKNOWN)
    code = _COST.get(status, DiagnosticCode.UNKNOWN)
    reason = attributes.get("reason")
    if status == "storage_load_failed" and type(reason) is str and reason == "existing_cost_ledger_missing":
        return Diagnostic(DiagnosticCode.MISSING, detail_codes=("existing_cost_ledger_missing",))
    details = (status,) if code is not DiagnosticCode.UNKNOWN else ()
    if code is not DiagnosticCode.AVAILABLE:
        return Diagnostic(code, detail_codes=details)
    if value is None:
        return Diagnostic(DiagnosticCode.INSUFFICIENT, detail_codes=details)
    if type(value) not in (int, float, Fraction) or (type(value) is float and not isfinite(value)):
        return Diagnostic(DiagnosticCode.INVALID, detail_codes=details)
    return Diagnostic(code, ValueState.ZERO if value == 0 else ValueState.NONZERO, details)


def project_community_diagnostics(
    scope: str,
    *,
    state: CommunityLocalState | None = None,
    channel: MeasurementChannel | None = None,
    measurement: Measurement | None = None,
    cost_scope: str | None = None,
    cost_attributes: dict | None = None,
    cost_value: int | float | Fraction | None = None,
) -> CommunityDiagnostics:
    """Project separate, caller-bound entry, quota, measurement and cost evidence.

    The entry/cost scope and full measurement channel are independent input
    boundaries. Only fixed codes and numeric presence classes leave this view.
    No input identities, readings, configuration, or free text are returned.
    """
    if type(scope) is not str or not scope.strip():
        raise ValueError("scope must be a non-empty string")
    if state is None:
        entry = quota = Diagnostic(DiagnosticCode.MISSING)
    elif not isinstance(state, CommunityLocalState):
        entry = quota = Diagnostic(DiagnosticCode.UNKNOWN)
    elif state.scope != scope:
        entry = quota = Diagnostic(DiagnosticCode.SCOPE_MISMATCH)
    else:
        entry, quota = _entry_diagnostic(scope, state), _quota_diagnostic(scope, state)
    return CommunityDiagnostics(
        entry, quota, _measurement_diagnostic(channel, measurement),
        _cost_diagnostic(scope, cost_scope, cost_attributes, cost_value),
    )
