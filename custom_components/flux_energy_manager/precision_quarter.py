"""In-memory, deterministic quarter accounting from timestamped observations."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from hashlib import sha256
from itertools import groupby, pairwise
from typing import Literal


UTC = timezone.utc
QUARTER = timedelta(seconds=900)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECONDS_PER_HOUR = 3_600_000_000
Channel = Literal["import", "export", "power"]
Amount = int | Fraction


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("timezone-aware timestamp required")
    return value.astimezone(UTC)


def _us(delta: timedelta) -> int:
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def quarter_start(at: datetime) -> datetime:
    return _EPOCH + ((_utc(at) - _EPOCH) // QUARTER) * QUARTER


def _amount(value: Amount) -> Fraction:
    if type(value) not in (int, Fraction):
        raise ValueError("use integer or rational measurements")
    return Fraction(value)


@dataclass(frozen=True, slots=True)
class Observation:
    meter_id: str
    source_id: str
    epoch: str
    channel: Channel
    measured_at: datetime | None
    reported_at: datetime | None
    received_at: datetime
    value: Amount | None  # signed W for power, cumulative Wh for counters
    error_wh: Amount | None = None  # certified absolute error of each counter reading
    wrap_count: int | None = None  # authoritative cumulative number of register wraps

    def __post_init__(self):
        if not all(isinstance(item, str) and item for item in (self.meter_id, self.source_id, self.epoch)):
            raise ValueError("meter, source and epoch identities required")
        if self.channel not in ("import", "export", "power"):
            raise ValueError("invalid channel")
        for name in ("measured_at", "reported_at", "received_at"):
            stamp = getattr(self, name)
            if stamp is not None:
                object.__setattr__(self, name, _utc(stamp))
        times = tuple(stamp for stamp in (self.measured_at, self.reported_at, self.received_at) if stamp is not None)
        if self.received_at is None or times != tuple(sorted(times)):
            raise ValueError("inconsistent observation timestamps")
        if self.value is not None:
            object.__setattr__(self, "value", _amount(self.value))
            if self.channel != "power" and self.value < 0:
                raise ValueError("negative cumulative reading")
        if self.error_wh is not None:
            object.__setattr__(self, "error_wh", _amount(self.error_wh))
            if self.channel == "power" or self.error_wh < 0:
                raise ValueError("invalid counter error")
        if self.wrap_count is not None and (
            self.channel == "power" or type(self.wrap_count) is not int or self.wrap_count < 0
        ):
            raise ValueError("invalid wrap count")

    @property
    def identity(self):
        return self.source_id, self.epoch

    @property
    def evidence(self):
        return self.measured_at, self.identity, self.value, self.error_wh, self.wrap_count


@dataclass(frozen=True, slots=True)
class OpenDelta:
    channel: Channel
    source_id: str
    epoch: str
    start: datetime
    end: datetime
    wh: Fraction
    error_wh: Fraction | None


@dataclass(frozen=True, slots=True)
class Direction:
    measured_wh: Fraction | None
    assigned_counter_wh: Fraction | None
    counter_seconds: Fraction
    estimated_wh: Fraction | None
    sampled_power_wh: Fraction | None
    power_seconds: Fraction
    lower_wh: Fraction
    upper_wh: Fraction | None
    quality: str

    @property
    def planning_upper_wh(self):
        """Only a supported accounting bound for elapsed energy."""
        return self.upper_wh


@dataclass(frozen=True, slots=True)
class Quarter:
    meter_id: str
    start: datetime
    end: datetime
    observed_until: datetime
    imported: Direction
    exported: Direction
    open_deltas: tuple[OpenDelta, ...]
    issues: tuple[str, ...]
    revision: str


@dataclass(frozen=True, slots=True)
class Snapshot:
    as_of: datetime
    quarters: tuple[Quarter, ...]
    open_deltas: tuple[OpenDelta, ...]
    diagnostics: tuple[tuple[str, int], ...]


@dataclass(slots=True)
class _Bucket:
    counter: list["_CounterPart"] = field(default_factory=list)
    power: list["_PowerPart"] = field(default_factory=list)
    issues: set[str] = field(default_factory=set)
    open_deltas: list[tuple[OpenDelta, int]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _CounterPart:
    channel: Channel
    duration: int
    wh: Fraction
    error_wh: Fraction | None
    endpoints: tuple


@dataclass(frozen=True, slots=True)
class _PowerPart:
    duration: int
    watts: Fraction
    endpoints: tuple


class PrecisionQuarterEngine:
    """Single-meter observation book. Reads are pure, including historical as-of reads.

    A counter epoch asserts continuity between usable endpoints. A provider
    must explicitly mark changes of epoch and supply wrap counts for wrapping
    registers. Power estimates use bounded left-hand hold.
    """

    def __init__(self, meter_id: str, *, max_power_gap=timedelta(seconds=60), counter_moduli=None):
        if not isinstance(meter_id, str) or not meter_id or not timedelta(0) < max_power_gap <= QUARTER:
            raise ValueError("invalid meter or power gap")
        self._meter_id = meter_id
        self._max_power_gap = max_power_gap
        self._moduli = {key: _amount(value) for key, value in (counter_moduli or {}).items()}
        if any(value <= 0 for value in self._moduli.values()):
            raise ValueError("invalid counter modulus")
        self._observations: Counter[Observation] = Counter()

    def ingest(self, observation: Observation) -> None:
        if observation.meter_id != self._meter_id:
            raise ValueError("observation belongs to another meter")
        self._observations[observation] += 1

    def snapshot(self, start: datetime, end: datetime, *, as_of: datetime) -> Snapshot:
        start, end, as_of = _utc(start), _utc(end), _utc(as_of)
        if start != quarter_start(start) or end != quarter_start(end) or not start < end:
            raise ValueError("quarter-aligned, increasing range required")
        buckets = {}
        at = start
        while at < min(end, as_of):
            buckets[at] = _Bucket()
            at += QUARTER

        def overlaps(left, right):
            at = max(start, quarter_start(left))
            while at < right and at in buckets:
                yield buckets[at], _us(min(right, at + QUARTER) - max(left, at))
                at += QUARTER

        diagnostics = Counter()
        channels = defaultdict(list)
        for item, count in self._observations.items():
            if item.received_at > as_of:
                continue
            if count > 1:
                diagnostics["duplicate"] += count - 1
            if item.measured_at is None:
                diagnostics["unknown_measurement_time"] += 1
            else:
                channels[item.channel].append(item)

        opened = []
        for channel in ("import", "export", "power"):
            timeline = self._timeline(channels[channel], diagnostics, overlaps)
            if channel == "power":
                self._power(timeline, diagnostics, overlaps)
            else:
                self._counter(channel, timeline, diagnostics, overlaps, opened)

        quarters = []
        for at, bucket in buckets.items():
            until = min(at + QUARTER, as_of)
            imported = self._direction(bucket, "import", _us(until - at))
            exported = self._direction(bucket, "export", _us(until - at))
            issues = tuple(sorted(bucket.issues))
            deltas = tuple(delta for delta, _ in bucket.open_deltas)
            facts = (self._meter_id, at, until, imported, exported, deltas, issues,
                     tuple(bucket.counter), tuple(bucket.power))
            revision = sha256(repr(facts).encode()).hexdigest()
            quarters.append(Quarter(
                self._meter_id, at, at + QUARTER, until, imported, exported, deltas, issues, revision,
            ))
        return Snapshot(as_of, tuple(quarters), tuple(opened), tuple(sorted(diagnostics.items())))

    @staticmethod
    def _timeline(observations, diagnostics, overlaps):
        # A re-report of identical physical evidence never changes the ledger.
        by_evidence = {}
        for item in sorted(observations, key=lambda row: row.received_at):
            if item.evidence in by_evidence:
                diagnostics["duplicate"] += 1
            else:
                by_evidence[item.evidence] = item
        ordered = sorted(by_evidence.values(), key=lambda row: (row.received_at, row.measured_at))
        newest = None
        for item in ordered:
            if newest is not None and item.measured_at < newest:
                diagnostics["out_of_order"] += 1
            newest = item.measured_at if newest is None else max(newest, item.measured_at)

        result = []
        for at, group in groupby(sorted(ordered, key=lambda row: row.measured_at), key=lambda row: row.measured_at):
            rows = tuple(group)
            if len(rows) == 1:
                result.append((at, rows[0]))
                if rows[0].value is None:
                    diagnostics["unavailable"] += 1
            else:
                diagnostics["conflicting_observation"] += 1
                for bucket, _ in overlaps(at, at + timedelta(microseconds=1)):
                    bucket.issues.add("conflicting_observation")
                result.append((at, None))
        return result

    def _counter(self, channel, timeline, diagnostics, overlaps, opened):
        previous = None
        for _, current in timeline:
            if current is None:
                previous = None
                continue
            if previous is not None and previous.identity != current.identity:
                issue = "counter_source_changed" if previous.source_id != current.source_id else "counter_epoch_changed"
                self._mark(issue, previous.measured_at, current.measured_at, diagnostics, overlaps)
                previous = None
            if current.value is None:
                continue
            if previous is not None:
                self._delta(channel, previous, current, diagnostics, overlaps, opened)
            previous = current

    @staticmethod
    def _mark(issue, left, right, diagnostics, overlaps):
        diagnostics[issue] += 1
        for bucket, _ in overlaps(left, right):
            bucket.issues.add(issue)

    def _delta(self, channel, left, right, diagnostics, overlaps, opened):
        start, end = left.measured_at, right.measured_at
        delta = right.value - left.value
        modulus = self._moduli.get((channel, left.source_id))
        if modulus is not None or left.wrap_count is not None or right.wrap_count is not None:
            if (modulus is None or left.wrap_count is None or right.wrap_count is None
                    or right.wrap_count < left.wrap_count or max(left.value, right.value) >= modulus):
                self._mark("unverified_wrap", start, end, diagnostics, overlaps)
                return
            delta += (right.wrap_count - left.wrap_count) * modulus
        if delta < 0:
            self._mark("counter_decrease", start, end, diagnostics, overlaps)
            return
        error = None if left.error_wh is None or right.error_wh is None else left.error_wh + right.error_wh
        pieces = tuple(overlaps(start, end))
        if quarter_start(start) != quarter_start(end - timedelta(microseconds=1)) and (delta or error != 0):
            if pieces:
                item = OpenDelta(channel, left.source_id, left.epoch, start, end, delta, error)
                opened.append(item)
                for bucket, duration in pieces:
                    bucket.open_deltas.append((item, duration))
            return
        for bucket, duration in pieces:
            bucket.counter.append(_CounterPart(channel, duration, delta, error, (left.evidence, right.evidence)))

    def _power(self, timeline, diagnostics, overlaps):
        for (start, left), (end, right) in pairwise(timeline):
            if (left is None or right is None or left.value is None or right.value is None
                    or left.identity != right.identity or end - start > self._max_power_gap):
                self._mark("power_gap", start, end, diagnostics, overlaps)
                continue
            for bucket, duration in overlaps(start, end):
                bucket.power.append(_PowerPart(duration, left.value, (left.evidence, right.evidence)))

    @staticmethod
    def _direction(bucket, channel, elapsed):
        counters = [part for part in bucket.counter if part.channel == channel]
        covered = sum(part.duration for part in counters)
        counter_wh = sum((part.wh for part in counters), Fraction()) if counters else None
        fully_measured = covered == elapsed
        error_known = all(part.error_wh is not None for part in counters)
        assigned = counter_wh if counter_wh is not None else Fraction()
        error = sum((part.error_wh for part in counters), Fraction()) if error_known else None
        lower = max(Fraction(), assigned - error) if error is not None else Fraction()
        unresolved = [(delta, duration) for delta, duration in bucket.open_deltas if delta.channel == channel]
        upper = None
        if (error is not None and covered + sum(duration for _, duration in unresolved) == elapsed
                and all(delta.error_wh is not None for delta, _ in unresolved)):
            # Without further evidence a quarter may contain the whole
            # unresolved delta. Bounds for neighboring quarters are correlated.
            upper = assigned + error + sum((delta.wh + delta.error_wh for delta, _ in unresolved), Fraction())
        power_time = sum(part.duration for part in bucket.power)
        sign = 1 if channel == "import" else -1
        power_wh = sum(
            (max(Fraction(), sign * part.watts) * part.duration / _MICROSECONDS_PER_HOUR for part in bucket.power),
            Fraction(),
        ) if bucket.power else None
        full_estimate = power_time == elapsed
        if fully_measured:
            quality = "counter_complete"
        elif full_estimate:
            quality = "power_estimated"
        elif unresolved:
            quality = "unallocated"
        elif covered or power_time:
            quality = "partial"
        else:
            quality = "unknown"
        return Direction(
            counter_wh if fully_measured else None, counter_wh, Fraction(covered, 1_000_000),
            power_wh if full_estimate else None, power_wh, Fraction(power_time, 1_000_000),
            lower, upper, quality,
        )
