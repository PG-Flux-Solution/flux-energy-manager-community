"""Assess supplied device bindings without assigning or changing identity."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum


class BindingStatus(StrEnum):
    CONSISTENT = "consistent"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"
    CONFLICTING = "conflicting"


class BindingIssue(StrEnum):
    PROFILE_DEVICE_CONFLICT = "profile_device_conflict"
    ROLE_REFERENCE_CONFLICT = "role_reference_conflict"
    EVIDENCE_DEVICE_CONFLICT = "evidence_device_conflict"
    MISSING_EVIDENCE = "missing_evidence"
    SHARED_REFERENCE = "shared_reference"


@dataclass(frozen=True, order=True, slots=True)
class DeviceBinding:
    """One role of an existing profile within a caller-defined namespace.

    Identifiers are opaque and compared exactly. The caller supplies
    unambiguous profile and reference keys within the declared scope/source.
    """

    scope: str
    profile: str
    role: str
    source: str
    reference: str
    device: str

    def __post_init__(self):
        fields = (self.scope, self.profile, self.role, self.source, self.reference, self.device)
        if any(not isinstance(value, str) or not value.strip() for value in fields):
            raise ValueError("binding identifiers must be non-empty strings")


@dataclass(frozen=True, order=True, slots=True)
class BindingEvidence:
    """A supplied observation and its registry or adapter evidence reference."""

    binding: DeviceBinding
    evidence_id: str

    def __post_init__(self):
        if not isinstance(self.evidence_id, str) or not self.evidence_id.strip():
            raise ValueError("evidence_id must be a non-empty string")


@dataclass(frozen=True, slots=True)
class BindingAssessment:
    binding: DeviceBinding
    status: BindingStatus
    issues: tuple[BindingIssue, ...]
    evidence: tuple[BindingEvidence, ...]


def assess_bindings(
    bindings: Iterable[DeviceBinding], evidence: Iterable[BindingEvidence],
) -> tuple[BindingAssessment, ...]:
    """Check exact role bindings in stable order, without inferring identity.

    Evidence for an old role reference cannot establish a changed binding.
    A shared reference is diagnostic even when each use is independently
    evidenced. The result gives no authority to count, merge or control devices.
    """
    requested = sorted(set(bindings))
    profile_devices = defaultdict(set)
    role_references = defaultdict(set)
    reference_devices = defaultdict(set)
    observations = defaultdict(set)

    for binding in requested:
        scope, profile, role = binding.scope, binding.profile, binding.role
        endpoint = binding.source, binding.reference
        profile_devices[scope, profile].add(binding.device)
        role_references[scope, profile, role].add(endpoint)
        reference_devices[scope, *endpoint].add(binding.device)

    for item in evidence:
        binding = item.binding
        key = binding.scope, binding.profile, binding.role, binding.source, binding.reference
        observations[key].add(item)

    results = []
    for binding in requested:
        scope, profile, role = binding.scope, binding.profile, binding.role
        endpoint = binding.source, binding.reference
        matching = tuple(sorted(observations.get((scope, profile, role, *endpoint), ())))
        issues = []
        if len(profile_devices[scope, profile]) > 1:
            issues.append(BindingIssue.PROFILE_DEVICE_CONFLICT)
        if len(role_references[scope, profile, role]) > 1:
            issues.append(BindingIssue.ROLE_REFERENCE_CONFLICT)
        if any(item.binding.device != binding.device for item in matching):
            issues.append(BindingIssue.EVIDENCE_DEVICE_CONFLICT)

        if issues:
            status = BindingStatus.CONFLICTING
        elif matching:
            status = BindingStatus.CONSISTENT
        else:
            status = BindingStatus.INSUFFICIENT_EVIDENCE

        if not matching:
            issues.append(BindingIssue.MISSING_EVIDENCE)
        if len(reference_devices[scope, *endpoint]) > 1:
            issues.append(BindingIssue.SHARED_REFERENCE)
        results.append(BindingAssessment(binding, status, tuple(issues), matching))

    return tuple(results)
