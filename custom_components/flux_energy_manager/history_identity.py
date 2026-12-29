"""Canonical evidence for prospective metering identities."""

from dataclasses import dataclass
from math import isfinite

from .history_storage import encode
from .identity_models import CatalogError, digest


@dataclass(frozen=True, order=True)
class MeterSource:
    role: str
    integration: str
    unique_id: str
    device_identifiers: tuple[tuple[str, str], ...]
    unit: str
    direction: str

    def as_record(self):
        fields = (self.role, self.integration, self.unique_id, self.unit, self.direction)
        if not all(isinstance(value, str) and value.strip() for value in fields):
            raise CatalogError("incomplete metering identity")
        if not self.device_identifiers or any(
            len(pair) != 2 or not all(isinstance(value, str) and value.strip() for value in pair)
            for pair in self.device_identifiers
        ):
            raise CatalogError("missing physical device identification")
        return (*fields, sorted(set(self.device_identifiers)))


def canonical_binding(sources):
    """Entry IDs and mutable entity IDs are excluded from physical identity."""
    records = sorted(source.as_record() for source in sources)
    if not records or len({record[0] for record in records}) != len(records):
        raise CatalogError("missing or ambiguous metering roles")
    return encode(records)


def require_binding(proof, expected_digest):
    if not isinstance(proof, bytes) or digest(proof) != expected_digest:
        raise CatalogError("historical physical binding differs")
