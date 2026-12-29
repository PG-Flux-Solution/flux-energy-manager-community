"""Isolated adapters for the universal measurement contract."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from fractions import Fraction
import re

from .measurement_contract import (
    Availability, Direction, Freshness, Measurement, MeasurementChannel, MeasurementTimes,
    Origin, Quality, Quantity, SourceBinding, TimeWindow, Trust, normalize_value,
)
from .precision_authority import ProviderInterval, TrustedProvider, normalize as normalize_authority


_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?")


class Polarity(StrEnum):
    AS_REPORTED = "as_reported"
    INVERTED = "inverted"


class Relationship(StrEnum):
    UNKNOWN = "unknown"
    DECLARED = "declared"
    VERIFIED = "verified"


@dataclass(frozen=True, slots=True)
class HAReading:
    """State-machine input. None passed to adapt_ha means no entity was found."""

    state: str
    unit: str | None
    last_reported: datetime | None = None
    last_updated: datetime | None = None
    last_changed: datetime | None = None
    device_class: str | None = None
    state_class: str | None = None
    restored: bool = False
    assumed: bool = False


@dataclass(frozen=True, slots=True)
class AdapterResult:
    measurement: Measurement
    diagnostics: tuple[str, ...] = ()
    relationship: Relationship = Relationship.UNKNOWN
    upstream_binding: SourceBinding | None = None
    polarity: Polarity = Polarity.AS_REPORTED

    @property
    def upstream_source_id(self) -> str | None:
        return self.upstream_binding.source_id if self.upstream_binding is not None else None


def compare_ha_reports(previous: AdapterResult, current: AdapterResult) -> str:
    """Compare with the caller's last accepted report without changing state.

    Only a new timestamp in the same configuration advances the report.
    A configuration change requires a new binding/revision before acceptance.
    """
    left, right = previous.measurement, current.measurement
    if (left.binding, previous.upstream_binding, previous.relationship, previous.polarity) != (
        right.binding, current.upstream_binding, current.relationship, current.polarity,
    ):
        return "report_configuration_changed"
    before, after = left.times.reported_at, right.times.reported_at
    if before is None or after is None:
        return "report_time_unknown"
    if after < before:
        return "out_of_order_report"
    if after > before:
        return "new_report"
    if (left.availability, left.value, left.reason) == (right.availability, right.value, right.reason):
        return "repeated_report"
    return "conflicting_report"


def _number(state: str) -> Fraction:
    # Bound text, exponent and magnitude before constructing a rational.
    if not isinstance(state, str) or len(state) > 48 or not _DECIMAL.fullmatch(state):
        raise ValueError("invalid_numeric_state")
    try:
        number = Decimal(state)
    except InvalidOperation as exc:
        raise ValueError("invalid_numeric_state") from exc
    if abs(number.as_tuple().exponent) > 12 or number.copy_abs() > 10**15:
        raise ValueError("invalid_numeric_state")
    return Fraction(number)


def _report_time(reading: HAReading, times: MeasurementTimes) -> MeasurementTimes:
    # Compare only provided HA timestamps. Missing metadata is not a substitute
    # for last_reported; the phases of a state write have distinct semantics.
    present = [stamp for stamp in (reading.last_changed, reading.last_updated, reading.last_reported)
               if stamp is not None]
    normalized = [MeasurementTimes(times.received_at, times.processed_at, reported_at=stamp).reported_at
                  for stamp in present]
    if normalized != sorted(normalized):
        raise ValueError("invalid_ha_report_time")
    return replace(times, reported_at=reading.last_reported)


def adapt_ha(
    binding: SourceBinding, reading: HAReading | None, *, received_at: datetime, processed_at: datetime,
    max_report_age: timedelta, polarity: Polarity = Polarity.AS_REPORTED,
    upstream: SourceBinding | None = None,
    verify_relationship: Callable[[SourceBinding, SourceBinding], bool] | None = None,
    latest_report_at: datetime | None = None, reconnected_at: datetime | None = None,
) -> AdapterResult:
    """Normalize an HA state, without qualifying it for Precision.

    Optional ordering and reconnect fences are supplied by the caller. A
    relationship verifier is injected by the owning integration, and its
    result describes aliasing only. It cannot authorize either binding.
    """
    if binding.origin not in (Origin.HA_STATE, Origin.HA_DERIVED):
        raise ValueError("expected_ha_source")
    if not isinstance(polarity, Polarity) or not isinstance(max_report_age, timedelta) or max_report_age <= timedelta(0):
        raise ValueError("invalid_adapter_policy")
    times = MeasurementTimes(received_at, processed_at)
    latest = MeasurementTimes(received_at, processed_at, reported_at=latest_report_at).reported_at
    reconnect = MeasurementTimes(received_at, processed_at, reported_at=reconnected_at).reported_at
    diagnostics = ["unverified_precision_source", "missing_physical_timestamp"]
    quantity = binding.channel.quantity
    if quantity is Quantity.COUNTER_ENERGY:
        diagnostics.append("missing_counter_epoch")

    relationship = Relationship.UNKNOWN
    if upstream is not None:
        if (binding.origin is not Origin.HA_DERIVED or upstream.source_id == binding.source_id
                or upstream.channel != binding.channel):
            raise ValueError("incompatible_upstream_binding")
        relationship = Relationship.DECLARED
        if verify_relationship is not None and verify_relationship(binding, upstream) is True:
            relationship = Relationship.VERIFIED
    if binding.origin is Origin.HA_DERIVED and relationship is not Relationship.VERIFIED:
        diagnostics.append("unverified_source_relationship")
    binding = replace(binding, trust=Trust.UNVERIFIED)

    def unavailable(reason: str, availability: Availability) -> AdapterResult:
        item = Measurement(binding, times, availability, Freshness.UNKNOWN, Quality.UNKNOWN, reason=reason)
        return AdapterResult(item, (*diagnostics, reason), relationship, upstream, polarity)

    if reading is None:
        return unavailable("missing_source", Availability.MISSING)
    try:
        times = _report_time(reading, times)
    except (ValueError, TypeError, OverflowError):
        return unavailable("invalid_ha_report_time", Availability.INVALID)
    if reading.restored or reading.assumed:
        return unavailable("unqualified_state", Availability.INVALID)
    if reconnect is not None and (times.reported_at is None or times.reported_at <= reconnect):
        return unavailable("awaiting_report_after_reconnect", Availability.MISSING)
    if latest is not None and times.reported_at is not None and times.reported_at < latest:
        return unavailable("out_of_order_report", Availability.INVALID)
    if reading.state in ("unknown", "unavailable"):
        return unavailable(reading.state, Availability.MISSING)

    if quantity is Quantity.INTERVAL_ENERGY:
        return unavailable("unsupported_ha_quantity", Availability.INVALID)
    power = quantity is Quantity.POWER
    if reading.device_class not in (None, "power" if power else "energy") or reading.state_class not in (
        (None, "measurement") if power else (None, "total", "total_increasing")
    ):
        return unavailable("incompatible_ha_metadata", Availability.INVALID)
    try:
        number = _number(reading.state)
        value = normalize_value(quantity, number, reading.unit)
    except ValueError as exc:
        reason = "invalid_numeric_state" if str(exc) == "invalid_numeric_state" else "unsupported_unit"
        return unavailable(reason, Availability.INVALID)
    if polarity is Polarity.INVERTED:
        value = -value
    if value < 0 and binding.channel.direction is not Direction.NET:
        return unavailable("invalid_directional_sign", Availability.INVALID)

    freshness = Freshness.UNKNOWN
    if times.reported_at is None:
        diagnostics.append("unknown_report_freshness")
    else:
        try:
            deadline = times.reported_at + max_report_age
        except OverflowError as exc:
            raise ValueError("invalid_adapter_policy") from exc
        times = replace(times, validity=TimeWindow(times.reported_at, deadline))
        freshness = Freshness.FRESH if times.processed_at < deadline else Freshness.STALE
        if freshness is Freshness.STALE:
            diagnostics.append("stale_report")
    item = Measurement(binding, times, Availability.AVAILABLE, freshness, Quality.ESTIMATED, value=value)
    return AdapterResult(item, tuple(diagnostics), relationship, upstream, polarity)


@dataclass(frozen=True, slots=True)
class AuthorityResult:
    """A historical candidate and its exact authenticated input, or a rejection.

    A provider record here is a candidate for the existing importer.
    Revision acceptance and durable identity qualification are external.
    """

    measurement: Measurement
    diagnostics: tuple[str, ...] = ()
    provider_record: ProviderInterval | None = None


@dataclass(frozen=True, slots=True)
class AuthorityAdapter:
    """Uses an integration-supplied trusted provider and explicit channel scope."""

    provider: TrustedProvider
    binding: SourceBinding
    configured_channel: MeasurementChannel

    def __post_init__(self):
        binding = self.binding
        if (binding.channel != self.configured_channel or binding.origin is not Origin.INTERVAL_PROVIDER
                or binding.channel.quantity is not Quantity.INTERVAL_ENERGY
                or binding.channel.direction is Direction.NET
                or (binding.channel.meter_id, binding.source_id) != (
                    self.provider.binding.meter_id, self.provider.binding.source_id,
                )):
            raise ValueError("authority_binding_mismatch")

    def adapt(self, channel: MeasurementChannel, record: ProviderInterval, *,
              received_at: datetime, processed_at: datetime) -> AuthorityResult:
        """Return an isolated candidate; the existing importer owns revision acceptance."""
        times = MeasurementTimes(received_at, processed_at)
        error = "authority_binding_mismatch"
        if channel == self.binding.channel:
            try:
                row = normalize_authority(self.provider, record, times.received_at)
            except (ValueError, TypeError, OverflowError, KeyError) as exc:
                code = str(exc)
                error = code if code in _AUTHORITY_DIAGNOSTICS else "authority_rejected"
            else:
                if row["finality"] == "final":
                    window = TimeWindow(row["start"], row["end"])
                    field = "import_wh" if channel.direction is Direction.IMPORT else "export_wh"
                    measurement = Measurement(
                        replace(self.binding, trust=Trust.UNVERIFIED),
                        replace(times, validity=window), Availability.AVAILABLE,
                        Freshness.UNKNOWN, Quality.UNKNOWN, value=row[field],
                    )
                    return AuthorityResult(measurement, provider_record=record)
                error = "authority_provisional"
        return AuthorityResult(Measurement(
            replace(self.binding, trust=Trust.UNVERIFIED), times, Availability.INVALID,
            Freshness.UNKNOWN, Quality.UNKNOWN, reason=error,
        ), (error,))


_AUTHORITY_DIAGNOSTICS = frozenset({
    "authority_binding_mismatch", "authority_provenance_unverified", "invalid_authority_energy",
    "invalid_authority_identity", "invalid_authority_interval", "invalid_authority_revision",
    "invalid_authority_unit", "invalid_authority_measurement_quality",
})


@dataclass(frozen=True, slots=True)
class CounterDiagnostic:
    """Historical comparison only. Epoch and clock references are input claims."""

    code: str
    numeric_change: str | None = None
    epoch_claim: str | None = None


def counter_transition(previous: Measurement, current: Measurement) -> CounterDiagnostic:
    """Describe a pair without qualifying continuity, freshness or a delta."""
    if (previous.binding.channel.quantity is not Quantity.COUNTER_ENERGY
            or current.binding.channel.quantity is not Quantity.COUNTER_ENERGY):
        raise ValueError("counter_measurements_required")
    if previous.binding.channel != current.binding.channel:
        return CounterDiagnostic("counter_scope_changed")
    if previous.binding.source_id != current.binding.source_id:
        return CounterDiagnostic("counter_source_changed")
    if previous.binding != current.binding:
        return CounterDiagnostic("counter_binding_changed")
    if Availability.INVALID in (previous.availability, current.availability):
        return CounterDiagnostic("counter_value_invalid")
    if previous.value is None or current.value is None:
        return CounterDiagnostic("counter_value_missing")
    left, right = previous.times, current.times
    if left.measurement_evidence is not None and right.measurement_evidence is not None:
        before, after = left.measured_at, right.measured_at
    else:
        before, after = left.reported_at, right.reported_at
    if before is None or after is None:
        return CounterDiagnostic("counter_time_unknown")
    if after < before:
        return CounterDiagnostic("counter_out_of_order")
    if after == before:
        same = previous.value == current.value and previous.epoch == current.epoch
        return CounterDiagnostic("counter_duplicate" if same else "counter_conflict")
    if previous.epoch is None or current.epoch is None:
        epoch_claim = "unknown"
    elif previous.epoch == current.epoch:
        epoch_claim = "matching_claim"
    else:
        epoch_claim = "changed_claim"
    if current.value < previous.value:
        return CounterDiagnostic("counter_decrease_unresolved", "decreased", epoch_claim)
    change = "unchanged" if current.value == previous.value else "increased"
    return CounterDiagnostic("counter_numeric_comparison", change, epoch_claim)
