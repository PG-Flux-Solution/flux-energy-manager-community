"""Read-only local state for a synthetic Community test scope."""

from dataclasses import dataclass
from enum import StrEnum
from typing import ClassVar

from .community_entitlement import CommunityQuotaDiagnostic, CommunityTestContext, QuotaDiagnosticStatus


class EntryPhase(StrEnum):
    SETTING_UP = "setting_up"
    LOADED = "loaded"
    UNLOADING = "unloading"
    NOT_LOADED = "not_loaded"


class ObservationValidity(StrEnum):
    VALID = "valid"
    INSUFFICIENT = "insufficient"
    CONFLICTING = "conflicting"


class EntryIssue(StrEnum):
    MISSING_OBSERVATION = "missing_observation"
    SCOPE_MISMATCH = "scope_mismatch"
    MISSING_LOADED_FLAG = "missing_loaded_flag"
    LIFECYCLE_IN_PROGRESS = "lifecycle_in_progress"
    PHASE_FLAG_CONFLICT = "phase_flag_conflict"


@dataclass(frozen=True, slots=True)
class EntryObservation:
    """Caller-supplied lifecycle phase and independently observed loaded flag."""

    scope: str
    phase: EntryPhase
    loaded: bool | None

    def __post_init__(self):
        if not isinstance(self.scope, str) or not self.scope.strip():
            raise ValueError("scope must be a non-empty string")
        if not isinstance(self.phase, EntryPhase):
            raise ValueError("phase must be an EntryPhase")
        if self.loaded is not None and not isinstance(self.loaded, bool):
            raise ValueError("loaded must be a bool or None")


@dataclass(frozen=True, slots=True)
class CommunityLocalState:
    """A local observation view with separate, non-authoritative quota evidence."""

    scope: str
    observation: EntryObservation | None
    validity: ObservationValidity
    entry_issues: tuple[EntryIssue, ...]
    quota: CommunityQuotaDiagnostic
    test_only: ClassVar[bool] = True
    production_entitlement_confirmed: ClassVar[bool] = False


def build_community_local_state(
    scope: str,
    observation: EntryObservation | None = None,
    context: CommunityTestContext | None = None,
) -> CommunityLocalState:
    """Assess one snapshot. In-progress lifecycle phases do not imply an outcome."""
    if not isinstance(scope, str) or not scope.strip():
        raise ValueError("scope must be a non-empty string")

    quota = CommunityQuotaDiagnostic(QuotaDiagnosticStatus.NO_PREVIEW)
    if context is not None:
        preview = context.quota.preview
        if context.scope != scope or (preview is not None and preview.scope != scope):
            quota = CommunityQuotaDiagnostic(QuotaDiagnosticStatus.SCOPE_MISMATCH)
        else:
            quota = context.quota

    if observation is None:
        return CommunityLocalState(
            scope, None, ObservationValidity.INSUFFICIENT, (EntryIssue.MISSING_OBSERVATION,), quota,
        )
    if observation.scope != scope:
        return CommunityLocalState(
            scope, None, ObservationValidity.INSUFFICIENT, (EntryIssue.SCOPE_MISMATCH,), quota,
        )

    issues = []
    if observation.phase in (EntryPhase.SETTING_UP, EntryPhase.UNLOADING):
        issues.append(EntryIssue.LIFECYCLE_IN_PROGRESS)
    if observation.loaded is None:
        issues.append(EntryIssue.MISSING_LOADED_FLAG)
    if issues:
        validity = ObservationValidity.INSUFFICIENT
    elif observation.loaded != (observation.phase is EntryPhase.LOADED):
        validity = ObservationValidity.CONFLICTING
        issues.append(EntryIssue.PHASE_FLAG_CONFLICT)
    else:
        validity = ObservationValidity.VALID
    return CommunityLocalState(scope, observation, validity, tuple(issues), quota)
