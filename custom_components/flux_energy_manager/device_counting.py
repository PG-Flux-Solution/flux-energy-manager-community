"""Read-only Community quota preview for an explicitly supplied scope."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from .device_identity import (
    BindingAssessment,
    BindingEvidence,
    BindingStatus,
    DeviceBinding,
    assess_bindings,
)


COMMUNITY_LIMIT = 10


class DeviceKind(StrEnum):
    MANAGED_CONSUMER = "managed_consumer"
    BASE_INFRASTRUCTURE = "base_infrastructure"


@dataclass(frozen=True, slots=True)
class InventoryDevice:
    """Caller-supplied classification of an existing logical device."""

    scope: str
    device: str
    kind: DeviceKind | None

    def __post_init__(self):
        if any(not isinstance(value, str) or not value.strip() for value in (self.scope, self.device)):
            raise ValueError("scope and device must be non-empty strings")
        if self.kind is not None and not isinstance(self.kind, DeviceKind):
            raise ValueError("kind must be a DeviceKind or None")


class CountIssue(StrEnum):
    MISSING_CLASSIFICATION = "missing_classification"
    CONFLICTING_CLASSIFICATION = "conflicting_classification"
    MISSING_BINDING = "missing_binding"
    INSUFFICIENT_BINDING_EVIDENCE = "insufficient_binding_evidence"
    CONFLICTING_BINDING = "conflicting_binding"


class QuotaStatus(StrEnum):
    INDETERMINATE = "indeterminate"
    BELOW_LIMIT = "below_limit"
    AT_LIMIT = "at_limit"
    EXCEEDED = "exceeded"


def consumer_quota_status(confirmed, limit, *, complete):
    if confirmed > limit:
        return QuotaStatus.EXCEEDED
    if not complete:
        return QuotaStatus.INDETERMINATE
    return QuotaStatus.AT_LIMIT if confirmed == limit else QuotaStatus.BELOW_LIMIT


@dataclass(frozen=True, slots=True)
class UnresolvedDevice:
    device: str
    issues: tuple[CountIssue, ...]


@dataclass(frozen=True, slots=True)
class CommunityCountPreview:
    scope: str
    inventory_complete: bool
    confirmed_consumers: tuple[str, ...]
    infrastructure: tuple[str, ...]
    unresolved: tuple[UnresolvedDevice, ...]
    bindings: tuple[BindingAssessment, ...]

    @property
    def confirmed_count(self) -> int:
        return len(self.confirmed_consumers)

    @property
    def quota_status(self) -> QuotaStatus:
        return consumer_quota_status(
            self.confirmed_count, COMMUNITY_LIMIT, complete=self.inventory_complete and not self.unresolved,
        )


def preview_community_count(
    scope: str,
    inventory: Iterable[InventoryDevice],
    bindings: Iterable[DeviceBinding],
    evidence: Iterable[BindingEvidence],
    *,
    inventory_complete: bool = False,
) -> CommunityCountPreview:
    """Summarize confirmed consumers and unresolved evidence without admission.

    The caller supplies the namespace, inventory completeness and roles under
    consideration. To preview a proposed addition, include it in those inputs.
    Explicit infrastructure stays excluded even when its supplied bindings
    have issues. A device with contradictory classifications remains unresolved.
    """
    if not isinstance(scope, str) or not scope.strip():
        raise ValueError("scope must be a non-empty string")
    if not isinstance(inventory_complete, bool):
        raise ValueError("inventory_complete must be a bool")

    classifications = defaultdict(set)
    for entry in inventory:
        if entry.scope == scope:
            classifications[entry.device].add(entry.kind)

    assessments = assess_bindings(
        (binding for binding in bindings if binding.scope == scope),
        (item for item in evidence if item.binding.scope == scope),
    )
    statuses = defaultdict(set)
    for row in assessments:
        statuses[row.binding.device].add(row.status)

    consumers = []
    infrastructure = []
    unresolved = []
    for device in sorted(classifications.keys() | statuses.keys()):
        kinds = classifications.get(device, set())
        known_kinds = kinds - {None}
        binding_statuses = statuses.get(device, set())
        issues = []
        if len(known_kinds) > 1:
            issues.append(CountIssue.CONFLICTING_CLASSIFICATION)
        if not known_kinds or None in kinds:
            issues.append(CountIssue.MISSING_CLASSIFICATION)
        if known_kinds == {DeviceKind.BASE_INFRASTRUCTURE}:
            infrastructure.append(device)
        if DeviceKind.MANAGED_CONSUMER in known_kinds and not binding_statuses:
            issues.append(CountIssue.MISSING_BINDING)
        if BindingStatus.INSUFFICIENT_EVIDENCE in binding_statuses:
            issues.append(CountIssue.INSUFFICIENT_BINDING_EVIDENCE)
        if BindingStatus.CONFLICTING in binding_statuses:
            issues.append(CountIssue.CONFLICTING_BINDING)
        if issues:
            unresolved.append(UnresolvedDevice(device, tuple(issues)))
        elif known_kinds == {DeviceKind.MANAGED_CONSUMER}:
            consumers.append(device)

    return CommunityCountPreview(
        scope, inventory_complete, tuple(consumers), tuple(infrastructure), tuple(unresolved), assessments,
    )
