"""Local product-edition policy for Flux Energy Manager.

The Community distribution has a fixed edition identity.
This module does not grant legal license rights, perform
device admission, or replace technical safety qualification.

Feature enforcement is performed by the consuming runtime
and configuration boundaries.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Final


class Edition(StrEnum):
    """Product edition identity."""

    COMMUNITY = "community"


@dataclass(frozen=True, slots=True)
class EditionPolicy:
    """Immutable local product capability declaration."""

    edition: Edition
    heuristic_planning_allowed: bool
    local_recommendations_allowed: bool
    milp_allowed: bool
    mobile_notifications_allowed: bool
    automatic_control_allowed: bool
    online_license_required: bool
    registration_required: bool
    mandatory_telemetry: bool


COMMUNITY_POLICY: Final[EditionPolicy] = EditionPolicy(
    edition=Edition.COMMUNITY,
    heuristic_planning_allowed=True,
    local_recommendations_allowed=True,
    milp_allowed=True,
    mobile_notifications_allowed=True,
    automatic_control_allowed=True,
    online_license_required=False,
    registration_required=False,
    mandatory_telemetry=False,
)


def get_edition_policy() -> EditionPolicy:
    """Return the fixed policy of this Community build."""
    return COMMUNITY_POLICY
