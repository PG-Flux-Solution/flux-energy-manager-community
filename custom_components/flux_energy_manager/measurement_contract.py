"""Provider-neutral evidence and revision contracts for measurement consumers.

Evidence references and labels are claims. Source-specific verification is
external to these records, including the existing Precision and Authority gates.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from fractions import Fraction

from .precision_quarter import Amount, QUARTER, UTC, quarter_start


class Quantity(StrEnum):
    POWER = "power"
    COUNTER_ENERGY = "counter_energy"
    INTERVAL_ENERGY = "interval_energy"


class Direction(StrEnum):
    IMPORT = "import"
    EXPORT = "export"
    NET = "net"


class Origin(StrEnum):
    HA_STATE = "ha_state"
    HA_DERIVED = "ha_derived"
    PHYSICAL = "physical"
    INTERVAL_PROVIDER = "interval_provider"
    MQTT = "mqtt"
    MODBUS = "modbus"


class Trust(StrEnum):
    """Claim about a binding, not the result of verification by this module."""
    UNVERIFIED = "unverified"
    VERIFIED_BINDING = "verified_binding"


class Availability(StrEnum):
    AVAILABLE = "available"
    MISSING = "missing"
    INVALID = "invalid"


class Freshness(StrEnum):
    UNKNOWN = "unknown"
    FRESH = "fresh"
    STALE = "stale"


class Quality(StrEnum):
    """Claim about the value, not an authorization or proof."""
    UNKNOWN = "unknown"
    ESTIMATED = "estimated"
    VERIFIED = "verified"
    AUTHORITATIVE = "authoritative"


class BoundEvidence(StrEnum):
    """Claim about the basis of a bound. Its provenance is external."""
    HEURISTIC = "heuristic"
    DEMONSTRATED = "demonstrated"


class ReportSemantics(StrEnum):
    INDEPENDENT = "independent"
    PUBLISHES_MEASUREMENT = "publishes_measurement"


def _identifier(value: str) -> None:
    if type(value) is not str or not value.strip():
        raise ValueError("non-blank identifier or evidence reference required")


def _revision(value: int) -> None:
    if type(value) is not int or value < 1:
        raise ValueError("positive integer revision required")


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("timezone-aware timestamp required")
    return value.astimezone(UTC)


def _exact(value: Amount) -> Fraction:
    if type(value) not in (int, Fraction):
        raise ValueError("expected an integer or exact rational measurement")
    return Fraction(value)


def normalize_value(quantity: Quantity, value: Amount, unit: str) -> Fraction:
    """Convert supported units exactly to W or Wh, preserving input polarity."""
    if not isinstance(quantity, Quantity):
        raise ValueError("invalid quantity")
    base = "W" if quantity is Quantity.POWER else "Wh"
    if unit not in (base, "k" + base):
        raise ValueError("unit does not match quantity")
    return _exact(value) * (1 if unit == base else 1000)


@dataclass(frozen=True, slots=True)
class MeasurementChannel:
    """Stable scope and flow relative to a named measurement boundary."""

    site_id: str
    meter_id: str
    boundary_id: str
    quantity: Quantity
    direction: Direction

    def __post_init__(self):
        for identifier in (self.site_id, self.meter_id, self.boundary_id):
            _identifier(identifier)
        if not isinstance(self.quantity, Quantity) or not isinstance(self.direction, Direction):
            raise ValueError("typed quantity and direction required")
        if self.quantity is Quantity.COUNTER_ENERGY and self.direction is Direction.NET:
            raise ValueError("cumulative energy requires a directional counter")


@dataclass(frozen=True, slots=True)
class SourceBinding:
    channel: MeasurementChannel
    source_id: str
    binding_id: str
    revision: int
    origin: Origin
    trust: Trust
    provenance: str

    def __post_init__(self):
        if not isinstance(self.channel, MeasurementChannel):
            raise ValueError("measurement channel required")
        if not isinstance(self.origin, Origin) or not isinstance(self.trust, Trust):
            raise ValueError("typed origin and trust required")
        for identifier in (self.source_id, self.binding_id, self.provenance):
            _identifier(identifier)
        _revision(self.revision)


@dataclass(frozen=True, slots=True)
class TimeWindow:
    """A half-open UTC window [start, end)."""

    start: datetime
    end: datetime

    def __post_init__(self):
        object.__setattr__(self, "start", _utc(self.start))
        object.__setattr__(self, "end", _utc(self.end))
        if self.start >= self.end:
            raise ValueError("time window must be increasing")

    def contains(self, at: datetime) -> bool:
        return self.start <= _utc(at) < self.end


@dataclass(frozen=True, slots=True)
class MeasurementTimes:
    """Event times accepted on a comparable UTC timeline.

    Independent reports need not follow the physical event. A report that
    publishes that event must follow or coincide with it. Adapters diagnose
    suspect source clocks and retain their raw input outside this contract.
    """

    received_at: datetime
    processed_at: datetime
    reported_at: datetime | None = None
    measured_at: datetime | None = None
    measurement_evidence: str | None = None
    validity: TimeWindow | None = None
    report_semantics: ReportSemantics = ReportSemantics.INDEPENDENT

    def __post_init__(self):
        for field in ("received_at", "processed_at"):
            object.__setattr__(self, field, _utc(getattr(self, field)))
        for field in ("reported_at", "measured_at"):
            value = getattr(self, field)
            if value is not None:
                object.__setattr__(self, field, _utc(value))
        if self.received_at > self.processed_at or (
            self.measured_at is not None and self.measured_at > self.received_at
        ):
            raise ValueError("inconsistent measurement timestamps")
        if self.reported_at is not None and self.reported_at > self.received_at:
            raise ValueError("report timestamp is after receipt")
        if not isinstance(self.report_semantics, ReportSemantics):
            raise ValueError("typed report semantics required")
        if self.report_semantics is ReportSemantics.PUBLISHES_MEASUREMENT and (
            self.reported_at is None or self.measured_at is None or self.reported_at < self.measured_at
        ):
            raise ValueError("measurement publication requires ordered physical and report timestamps")
        if self.measurement_evidence is not None:
            _identifier(self.measurement_evidence)
            if self.measured_at is None:
                raise ValueError("physical time evidence requires a measured timestamp")
        if self.validity is not None and not isinstance(self.validity, TimeWindow):
            raise ValueError("typed validity window required")


@dataclass(frozen=True, slots=True)
class CounterEpoch:
    """Continuity claim with a reference to externally verified evidence."""

    identity: str
    evidence: str

    def __post_init__(self):
        _identifier(self.identity)
        _identifier(self.evidence)


@dataclass(frozen=True, slots=True)
class Uncertainty:
    """Absolute error in canonical units, with an explicit evidence class."""

    absolute_error: Amount
    evidence_class: BoundEvidence
    provenance: str

    def __post_init__(self):
        object.__setattr__(self, "absolute_error", _exact(self.absolute_error))
        if self.absolute_error < 0 or not isinstance(self.evidence_class, BoundEvidence):
            raise ValueError("invalid uncertainty bound")
        _identifier(self.provenance)


@dataclass(frozen=True, slots=True)
class Measurement:
    """Normalized W/Wh and structural evidence claims. Net import is positive.

    No constructor or accessor verifies the source of a claim. Consumers must
    use the verified adapter path and the applicable downstream gates.
    """

    binding: SourceBinding
    times: MeasurementTimes
    availability: Availability
    freshness: Freshness
    quality: Quality
    value: Amount | None = None
    epoch: CounterEpoch | None = None
    resolution: Amount | None = None
    accuracy: Uncertainty | None = None
    uncertainty: Uncertainty | None = None
    quality_evidence: str | None = None
    reason: str | None = None

    def __post_init__(self):
        if not isinstance(self.binding, SourceBinding) or not isinstance(self.times, MeasurementTimes):
            raise ValueError("source binding and measurement times required")
        if not (isinstance(self.availability, Availability) and isinstance(self.freshness, Freshness)
                and isinstance(self.quality, Quality)):
            raise ValueError("typed availability, freshness and quality required")
        quantity = self.binding.channel.quantity
        if self.epoch is not None and (
            quantity is not Quantity.COUNTER_ENERGY or not isinstance(self.epoch, CounterEpoch)
        ):
            raise ValueError("counter epoch is only valid for cumulative energy")
        if self.resolution is not None:
            object.__setattr__(self, "resolution", _exact(self.resolution))
            if self.resolution <= 0:
                raise ValueError("resolution must be positive")
        if self.uncertainty is not None and not isinstance(self.uncertainty, Uncertainty):
            raise ValueError("typed uncertainty required")
        if self.accuracy is not None and (
            not isinstance(self.accuracy, Uncertainty)
            or self.accuracy.evidence_class is not BoundEvidence.DEMONSTRATED
        ):
            raise ValueError("accuracy requires a demonstrated bound")
        if self.quality_evidence is not None:
            _identifier(self.quality_evidence)
        if self.availability is not Availability.AVAILABLE:
            _identifier(self.reason)
            if self.value is not None or self.quality is not Quality.UNKNOWN or self.quality_evidence is not None:
                raise ValueError("unavailable measurements cannot carry a value or quality claim")
            return
        if self.reason is not None:
            raise ValueError("available measurements cannot carry a rejection reason")
        object.__setattr__(self, "value", _exact(self.value))
        if self.binding.channel.direction is not Direction.NET and self.value < 0:
            raise ValueError("directional values must be nonnegative")
        if quantity is Quantity.INTERVAL_ENERGY and self.times.validity is None:
            raise ValueError("interval energy requires a validity window")
        if self.quality in (Quality.VERIFIED, Quality.AUTHORITATIVE):
            if self.binding.trust is not Trust.VERIFIED_BINDING or self.quality_evidence is None:
                raise ValueError("qualified quality requires verified binding and explicit evidence")
        if self.quality is Quality.VERIFIED and (
            self.times.measurement_evidence is None
            or (quantity is Quantity.COUNTER_ENERGY and self.epoch is None)
        ):
            raise ValueError("verified measurements require physical time and counter continuity evidence")
        if self.quality is Quality.AUTHORITATIVE:
            if quantity is not Quantity.INTERVAL_ENERGY or self.binding.origin is not Origin.INTERVAL_PROVIDER:
                raise ValueError("authority requires a qualified interval provider")
            if self.times.validity.end > self.times.received_at:
                raise ValueError("authoritative interval must have ended before receipt")


@dataclass(frozen=True, slots=True)
class SnapshotVersion:
    """Current binding plus source, data and relevant configuration revisions.

    Revisions must not be reused within their scope after restart or rollback.
    """

    binding: SourceBinding
    source_revision: int
    data_revision: int
    config_revision: int

    def __post_init__(self):
        if not isinstance(self.binding, SourceBinding):
            raise ValueError("snapshot scope requires a source binding")
        for revision in (self.source_revision, self.data_revision, self.config_revision):
            _revision(revision)


@dataclass(frozen=True, slots=True)
class MeasurementSnapshot:
    """Immutable view of one binding. Evaluate against current state on each use."""

    version: SnapshotVersion
    validity: TimeWindow
    measurements: tuple[Measurement, ...]

    def __post_init__(self):
        if not isinstance(self.version, SnapshotVersion) or not isinstance(self.validity, TimeWindow):
            raise ValueError("snapshot version and validity window required")
        if type(self.measurements) is not tuple or not all(
            isinstance(item, Measurement)
            and item.binding == self.version.binding
            and item.times.processed_at <= self.validity.start
            for item in self.measurements
        ):
            raise ValueError("snapshot requires a tuple of processed measurements from its binding")

    def matches_version(self, current: SnapshotVersion) -> bool:
        """Compare against the binding and revisions obtained for this read."""
        return self.version == current

    def is_valid_at(self, at: datetime) -> bool:
        """Evaluate the snapshot window without inspecting its measurements."""
        return self.validity.contains(at)

    def fresh_candidates(
        self, current: SnapshotVersion, *, at: datetime, effective_at: datetime,
    ) -> tuple[Measurement, ...]:
        """Filter structurally available, known-fresh values for a target instant.

        Use the same instant for both arguments on a live read. Historical
        interval data may target an earlier instant. Evidence qualification,
        coverage and suitability for a consumer must be checked separately.
        """
        at, effective_at = _utc(at), _utc(effective_at)
        if not self.matches_version(current) or not self.is_valid_at(at) or effective_at > at:
            return ()
        return tuple(
            item for item in self.measurements
            if item.availability is Availability.AVAILABLE and item.freshness is Freshness.FRESH
            and (item.times.validity is None or item.times.validity.contains(effective_at))
        )


@dataclass(frozen=True, slots=True)
class QuarterKey:
    """A directional interval series and UTC start, independent of source binding."""

    channel: MeasurementChannel
    start: datetime

    def __post_init__(self):
        if not isinstance(self.channel, MeasurementChannel) or (
            self.channel.quantity is not Quantity.INTERVAL_ENERGY or self.channel.direction is Direction.NET
        ):
            raise ValueError("quarter keys require directional interval energy")
        object.__setattr__(self, "start", _utc(self.start))
        if self.start != quarter_start(self.start):
            raise ValueError("UTC quarter alignment required")

    @property
    def window(self) -> TimeWindow:
        return TimeWindow(self.start, self.start + QUARTER)

    def has_ended_at(self, at: datetime) -> bool:
        """A running or future interval has no completed status revision."""
        return _utc(at) >= self.window.end


@dataclass(frozen=True, slots=True)
class QuarterRevision:
    """Assessment of a completed quarter, including a diagnosed gap if needed.

    Reusing a revision with different content is a conflict for the future commit
    implementation. A correction appends the next revision of the same key.
    The writer checks assessment order against the preceding stored revision.
    """

    key: QuarterKey
    revision: int
    availability: Availability
    assessed_at: datetime
    measurement: Measurement | None = None
    reason: str | None = None
    supersedes: int | None = None

    def __post_init__(self):
        if not isinstance(self.key, QuarterKey) or not isinstance(self.availability, Availability):
            raise ValueError("quarter key and typed status required")
        object.__setattr__(self, "assessed_at", _utc(self.assessed_at))
        if not self.key.has_ended_at(self.assessed_at):
            raise ValueError("quarter assessment requires a completed interval")
        _revision(self.revision)
        if self.supersedes is not None:
            _revision(self.supersedes)
        expected = self.revision - 1 if self.revision > 1 else None
        if self.supersedes != expected:
            raise ValueError("quarter revision must supersede its immediate predecessor")
        if self.availability is Availability.AVAILABLE:
            item = self.measurement
            if not isinstance(item, Measurement) or (
                item.availability is not Availability.AVAILABLE or item.binding.channel != self.key.channel
                or item.times.validity != self.key.window
                or not self.key.window.end <= item.times.processed_at <= self.assessed_at
                or self.reason is not None
            ):
                raise ValueError("available quarter requires matching interval energy")
        else:
            _identifier(self.reason)
            if self.measurement is not None:
                raise ValueError("missing or rejected quarters cannot carry measurements")


@dataclass(frozen=True, slots=True)
class CommitReceipt:
    """Payload for a reply from the trusted writer after durable confirmation.

    Only a reply received through that writer's commit interface may count.
    Constructing or matching this payload provides no evidence of durability.
    """

    record: QuarterRevision

    def __post_init__(self):
        if not isinstance(self.record, QuarterRevision):
            raise ValueError("durable confirmation requires a specific quarter revision")

    def matches_record(self, record: QuarterRevision) -> bool:
        """Compare the full payload to the expected, currently pending record."""
        return self.record == record
