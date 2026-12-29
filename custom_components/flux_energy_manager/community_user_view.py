"""Local presentation keys for the isolated Community diagnostics view."""

from dataclasses import dataclass
from enum import StrEnum
from typing import ClassVar

from .community_diagnostics import CommunityDiagnostics, Diagnostic, DiagnosticCode, ValueState


class SectionId(StrEnum):
    ENTRY = "entry"
    QUOTA = "quota"
    MEASUREMENT = "measurement"
    COST = "cost"


@dataclass(frozen=True, slots=True)
class SectionView:
    section: SectionId
    title_key: str
    status_key: str
    value_key: str | None = None
    detail_keys: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CommunityUserView:
    sections: tuple[SectionView, ...]
    test_only: ClassVar[bool] = True
    production_entitlement_confirmed: ClassVar[bool] = False


_COMMON = (DiagnosticCode.MISSING, DiagnosticCode.UNKNOWN, DiagnosticCode.SCOPE_MISMATCH)
_CODES = {
    SectionId.ENTRY: (*_COMMON, DiagnosticCode.VALID, DiagnosticCode.INSUFFICIENT, DiagnosticCode.CONFLICTING),
    SectionId.QUOTA: (*_COMMON, DiagnosticCode.NO_PREVIEW, DiagnosticCode.BELOW_LIMIT, DiagnosticCode.AT_LIMIT,
                      DiagnosticCode.EXCEEDED, DiagnosticCode.INDETERMINATE),
    SectionId.MEASUREMENT: (*_COMMON, DiagnosticCode.AVAILABLE, DiagnosticCode.INVALID, DiagnosticCode.STALE),
    SectionId.COST: (*_COMMON, DiagnosticCode.AVAILABLE, DiagnosticCode.INVALID, DiagnosticCode.INSUFFICIENT),
}
# The WP-10 output catalog bounds these presentation keys. Iterate over the
# catalog rather than echoing incoming values, even for hand-built diagnostics.
_DETAILS = {
    SectionId.ENTRY: ("missing_loaded_flag", "lifecycle_in_progress", "phase_flag_conflict"),
    SectionId.QUOTA: (),
    SectionId.MEASUREMENT: ("unknown", "estimated", "verified", "authoritative"),
    SectionId.COST: (
        "baseline_initialized", "estimated", "unchanged", "unallocated_energy", "counter_reset",
        "out_of_order_counter", "loading_storage", "export_counter_not_configured", "storage_load_failed",
        "invalid_data", "existing_cost_ledger_missing",
    ),
}


def _section_view(section: SectionId, diagnostic: Diagnostic | None) -> SectionView:
    prefix = f"community.{section.value}"
    if diagnostic is None:
        return SectionView(section, f"{prefix}.title", f"{prefix}.status.missing")
    if (type(diagnostic) is not Diagnostic or type(diagnostic.code) is not DiagnosticCode
            or diagnostic.code not in _CODES[section]):
        return SectionView(section, f"{prefix}.title", f"{prefix}.status.unknown")

    code = diagnostic.code
    value_key = None
    if code is DiagnosticCode.AVAILABLE and type(diagnostic.value_state) is ValueState:
        value_key = f"community.value.{diagnostic.value_state.value}"

    details = ()
    if code not in (DiagnosticCode.SCOPE_MISMATCH, DiagnosticCode.UNKNOWN) and type(diagnostic.detail_codes) is tuple:
        supplied = {item for item in diagnostic.detail_codes if type(item) is str}
        details = tuple(f"{prefix}.detail.{item}" for item in _DETAILS[section] if item in supplied)
    return SectionView(section, f"{prefix}.title", f"{prefix}.status.{code.value}", value_key, details)


def build_community_user_view(diagnostics: CommunityDiagnostics | None = None) -> CommunityUserView:
    """Keep WP-10's independent sections and expose only local text keys."""
    if diagnostics is None:
        inputs = (None, None, None, None)
    elif type(diagnostics) is CommunityDiagnostics:
        inputs = (diagnostics.entry, diagnostics.quota, diagnostics.measurement, diagnostics.cost)
    else:
        unsupported = Diagnostic(DiagnosticCode.UNKNOWN)
        inputs = (unsupported, unsupported, unsupported, unsupported)
    return CommunityUserView(tuple(
        _section_view(section, item) for section, item in zip(SectionId, inputs, strict=True)
    ))
