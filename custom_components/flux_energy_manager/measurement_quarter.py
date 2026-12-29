"""Bounded, isolated UTC quarter assessment and writer handoff."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from fractions import Fraction
from itertools import islice
from threading import Lock
from uuid import UUID, uuid4

from .measurement_adapters import AdapterResult
from .measurement_contract import (
    Availability, CommitReceipt, Direction, Freshness, Measurement, MeasurementChannel,
    MeasurementTimes, Quality, Quantity, QuarterKey, QuarterRevision, SourceBinding, Trust,
)
from .measurement_coordinator import MAX_EVENTS, CoordinatorEvent, CoordinatorView, EventBatch, EventCursor
from .precision_quarter import QUARTER, quarter_start


MAX_INTERVALS = 1024  # Total keys, across all series.
DEFAULT_POWER_GAP = timedelta(seconds=60)
_MICROSECOND = timedelta(microseconds=1)
_HOUR_US = timedelta(hours=1) // _MICROSECOND
_QUARTER_US = QUARTER // _MICROSECOND


class WriteFailure(StrEnum):
    FAILED = "failed"  # Writer knows it did not persist the record.
    CONFLICT = "conflict"


Writer = Callable[[UUID, QuarterRevision], CommitReceipt | WriteFailure]


def _utc(at: datetime) -> datetime:
    if not isinstance(at, datetime) or at.utcoffset() is None:
        raise ValueError("timezone-aware timestamp required")
    return at.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True)
class QuarterSeries:
    """Explicit scope and direction to assess from one coordinator channel."""

    channel: MeasurementChannel
    direction: Direction

    def __post_init__(self):
        if (self.channel.quantity not in (Quantity.POWER, Quantity.COUNTER_ENERGY)
                or self.direction not in (Direction.IMPORT, Direction.EXPORT)
                or not isinstance(self.direction, Direction)
                or self.channel.direction not in (self.direction, Direction.NET)):
            raise ValueError("incompatible quarter series")

    @property
    def output(self) -> MeasurementChannel:
        return replace(self.channel, quantity=Quantity.INTERVAL_ENERGY, direction=self.direction)


@dataclass(frozen=True, slots=True)
class IntervalAssessment:
    status: str
    availability: Availability
    observed_microseconds: int
    energy_wh: Fraction | None
    reason: str | None = None

    def matches(self, record: QuarterRevision) -> bool:
        value = record.measurement.value if record.measurement is not None else None
        return (self.availability, self.reason, self.energy_wh) == (record.availability, record.reason, value)


@dataclass(frozen=True, slots=True)
class IntervalView:
    key: QuarterKey
    assessment: IntervalAssessment
    latest: QuarterRevision
    pending: QuarterRevision | None
    last_confirmed: QuarterRevision | None
    current_confirmed: QuarterRevision | None
    commit_status: str

    @property
    def status(self) -> str:
        return self.assessment.status

    @property
    def observed_microseconds(self) -> int:
        return self.assessment.observed_microseconds

    @property
    def energy_wh(self) -> Fraction | None:
        return self.assessment.energy_wh

    @property
    def average_kw(self) -> Fraction | None:
        return None if self.energy_wh is None else self.energy_wh / 250


@dataclass(frozen=True, slots=True)
class Coverage:
    expected: int
    with_status: int
    with_value: int
    estimated: int
    confirmed: int


@dataclass(frozen=True, slots=True)
class QuarterView:
    instance: UUID
    processed_cursor: EventCursor
    observed_from: datetime
    observation_end: datetime
    closed_through: datetime
    confirmed_through: datetime
    intervals: tuple[IntervalView, ...]
    stream_issue: str | None
    observation_sequence: int

    @property
    def coverage(self) -> Coverage:
        count = len(self.intervals)
        return Coverage(
            count, count, sum(row.energy_wh is not None for row in self.intervals),
            sum(row.status == "estimated" and row.energy_wh is not None for row in self.intervals),
            sum(row.current_confirmed is not None for row in self.intervals),
        )


@dataclass(frozen=True, slots=True)
class CommitAttempt:
    status: str
    record: QuarterRevision | None = None


@dataclass(slots=True)
class _Interval:
    observed_us: int = 0
    energy_wh: Fraction = Fraction(0)
    last_end: datetime | None = None
    binding: SourceBinding | None = None
    issue: str | None = None
    unassigned_counter: bool = False
    latest: QuarterRevision | None = None
    confirmed: QuarterRevision | None = None
    pending: QuarterRevision | None = None
    retry_status: str = "pending"

    def evidence(self) -> IntervalAssessment:
        if self.issue:
            return IntervalAssessment("invalid", Availability.INVALID, self.observed_us, None, self.issue)
        if self.observed_us == _QUARTER_US:
            return IntervalAssessment("estimated", Availability.AVAILABLE, self.observed_us, self.energy_wh)
        if self.observed_us:
            reason = "partial"
        else:
            reason = "counter_not_attributable" if self.unassigned_counter else "missing"
        return IntervalAssessment(reason, Availability.MISSING, self.observed_us, None, reason)


class QuarterEngine:
    """One observation window and writer namespace. The caller owns scheduling."""

    def __init__(self, checkpoint: CoordinatorView, series: Iterable[QuarterSeries], *,
                 end: datetime, writer: Writer, max_gap: timedelta = DEFAULT_POWER_GAP,
                 output_start: datetime | None = None, replay_start: datetime | None = None):
        checkpoint_at = _utc(checkpoint.as_of)
        self._replay_start = checkpoint_at if replay_start is None else _utc(replay_start)
        if self._replay_start > checkpoint_at:
            raise ValueError("replay start is after the checkpoint")
        self._start = self._replay_start if output_start is None else _utc(output_start)
        self._end = _utc(end)
        self._first = quarter_start(self._start)
        scope = tuple(islice(series, MAX_INTERVALS + 1))
        if (not scope or not self._start < self._end or self._end != quarter_start(self._end)
                or (output_start is not None and self._start != self._first)
                or (self._end - self._first) // QUARTER * len(scope) > MAX_INTERVALS):
            raise ValueError("invalid or oversized observation window")
        if not timedelta(0) < max_gap <= QUARTER:
            raise ValueError("invalid maximum sample gap")
        if not self._valid_cursor(checkpoint.cursor):
            raise ValueError("invalid initial cursor")
        if len({spec.output for spec in scope}) != len(scope):
            raise ValueError("only one input is allowed per output channel")
        self._feeds = {}
        for spec in scope:
            self._feeds.setdefault(spec.channel, []).append(spec)
        self._intervals = {}
        for offset in range((self._end - self._first) // QUARTER):
            for spec in scope:
                self._intervals[QuarterKey(spec.output, self._first + offset * QUARTER)] = _Interval()
        self._cursor = checkpoint.cursor
        self._event_at = checkpoint_at
        self._clock = checkpoint_at
        self._closed_through = self._first
        self._anchors: dict[MeasurementChannel, Measurement] = {}
        self._barriers: dict[MeasurementChannel, datetime] = {}
        self._max_gap = max_gap
        self._writer = writer
        self._instance = uuid4()
        self._lock = Lock()
        self._stream_issue: str | None = None
        self._closed = False
        self._writing = False
        self._observation_sequence = 0

    def consume(self, batch: EventBatch) -> str:
        """Preflight order before applying; acknowledge only the in-memory cursor."""
        with self._lock:
            if self._closed:
                return "closed"
            if not isinstance(batch, EventBatch):
                return "unsupported_input"
            if self._stream_issue is not None:
                return self._stream_issue
            issue = self._check_batch(batch)
            if issue:
                self._stream_issue = issue
                self._anchors.clear()
                self._mark_gap(self._clock)
                self._reconcile_closed()
                return issue
            for event in batch.events:
                if event.cursor.sequence <= self._cursor.sequence:
                    continue
                self._apply(event)
                self._event_at = event.at.astimezone(timezone.utc)
                self._cursor = event.cursor
            self._reconcile_closed()
            return "processed"

    def _check_batch(self, batch: EventBatch) -> str | None:
        if (not self._valid_cursor(batch.cursor) or type(batch.events) is not tuple
                or len(batch.events) > MAX_EVENTS or (batch.gap is not None and type(batch.gap) is not str)):
            return "invalid_sequence"
        if batch.gap:
            return batch.gap
        if batch.cursor.instance != self._cursor.instance:
            return "instance_changed"
        if any(not isinstance(event, CoordinatorEvent) or not self._valid_cursor(event.cursor)
               for event in batch.events):
            return "invalid_sequence"
        # Full batch order is checked even when its prefix is a harmless replay.
        first = batch.events[0].cursor.sequence if batch.events else batch.cursor.sequence + 1
        if type(first) is not int or not 1 <= first <= self._cursor.sequence + 1:
            return "event_gap"
        last_at = self._event_at
        for expected, event in enumerate(batch.events, first):
            if event.cursor.instance != self._cursor.instance or event.cursor.sequence != expected:
                return "invalid_sequence"
            try:
                at = _utc(event.at)
            except (ValueError, OverflowError):
                return "invalid_event_time"
            if not self._valid_payload(event, at):
                return "invalid_event_payload"
            if event.cursor.sequence > self._cursor.sequence:
                if at < last_at:
                    return "invalid_event_time"
                last_at = at
        if first + len(batch.events) - 1 != batch.cursor.sequence:
            return "event_gap"
        return None

    @staticmethod
    def _valid_cursor(cursor: EventCursor) -> bool:
        return (isinstance(cursor, EventCursor) and isinstance(cursor.instance, UUID)
                and type(cursor.sequence) is int and cursor.sequence >= 0)

    @staticmethod
    def _valid_payload(event: CoordinatorEvent, at: datetime) -> bool:
        binding, selected, accepted = event.binding, event.selected, event.accepted
        if type(event.status) is not str or not event.status:
            return False
        if binding is None:
            return (event.status in ("configuration_changed", "clock_rollback", "closed")
                    and selected is None and accepted is None)
        if not isinstance(binding, SourceBinding) or (
            selected is not None and (not isinstance(selected, SourceBinding) or selected.channel != binding.channel)
        ):
            return False
        if event.status != "accepted":
            return accepted is None
        if not isinstance(accepted, AdapterResult) or not isinstance(accepted.measurement, Measurement):
            return False
        item = accepted.measurement
        report = item.times.reported_at
        return (item.binding == binding and item.availability is Availability.AVAILABLE
                and report is not None and report <= at and item.times.processed_at <= at)

    def _break_continuity(self, at: datetime, channel: MeasurementChannel | None = None) -> None:
        feeds = self._feeds if channel is None else (channel,)
        for feed in feeds:
            self._anchors.pop(feed, None)
            self._barriers[feed] = max(at, self._barriers.get(feed, self._replay_start))

    def _apply(self, event: CoordinatorEvent) -> None:
        at = event.at.astimezone(timezone.utc)
        if event.binding is None:
            self._break_continuity(at)
            return
        channel = event.binding.channel
        if channel not in self._feeds:
            return
        previous = self._anchors.get(channel)
        if previous is not None and (event.selected != previous.binding
                                     or (event.status != "accepted" and event.binding == previous.binding)):
            self._break_continuity(at, channel)
            previous = None
        if event.status != "accepted" or event.selected != event.binding or event.accepted is None:
            return
        item = event.accepted.measurement
        report = item.times.reported_at
        if (item.binding != event.binding or item.binding.trust is not Trust.UNVERIFIED
                or item.quality is not Quality.ESTIMATED or item.availability is not Availability.AVAILABLE
                or item.freshness is not Freshness.FRESH or report is None or report > at
                or item.times.processed_at > at or item.times.validity is None
                or not item.times.validity.contains(at) or not item.times.validity.contains(report)
                or item.times.measured_at is not None
                or item.epoch is not None):
            self._break_continuity(at, channel)
            return
        if report < self._barriers.get(channel, self._replay_start):
            return
        if previous is not None and report <= previous.times.reported_at:
            return
        self._anchors[channel] = item
        if channel.quantity is Quantity.COUNTER_ENERGY:
            for spec in self._feeds[channel]:
                slot = self._intervals.get(QuarterKey(spec.output, quarter_start(report)))
                if slot is not None:
                    slot.unassigned_counter = True
            return
        if previous is None or previous.binding != item.binding:
            return
        left = previous.times.reported_at
        if not timedelta(0) < report - left <= self._max_gap or report > previous.times.validity.end:
            return
        self._integrate(previous, left, report)

    def _integrate(self, item: Measurement, left: datetime, right: datetime) -> None:
        left, right = max(left, self._start), min(right, self._end)
        if left >= right:
            return
        begin = quarter_start(left)
        while begin < right:
            for spec in self._feeds[item.binding.channel]:
                slot = self._intervals[QuarterKey(spec.output, begin)]
                start = max(left, begin, slot.last_end or begin)
                end = min(right, begin + QUARTER)
                if start >= end:
                    continue
                slot.last_end = end
                duration = (end - start) // _MICROSECOND
                watts = item.value
                if item.binding.channel.direction is Direction.NET:
                    watts = max(Fraction(0), watts if spec.direction is Direction.IMPORT else -watts)
                slot.observed_us += duration
                slot.energy_wh += watts * Fraction(duration, _HOUR_US)
                if slot.binding is None:
                    slot.binding = item.binding
                elif slot.binding != item.binding:
                    slot.issue = slot.issue or "mixed_bindings"
            begin += QUARTER

    def recover(self, checkpoint: CoordinatorView) -> None:
        """Discard continuity and explicitly taint the unobserved UTC range."""
        with self._lock:
            if self._closed or self._stream_issue is None:
                raise RuntimeError("no recoverable stream gap")
            at = _utc(checkpoint.as_of)
            cursor = checkpoint.cursor
            if (at < self._event_at or not self._valid_cursor(cursor)
                    or (cursor.instance == self._cursor.instance and cursor.sequence < self._cursor.sequence)):
                raise ValueError("recovery checkpoint cannot move backwards")
            self._mark_gap(at)
            self._cursor, self._event_at = cursor, at
            self._break_continuity(at)
            self._stream_issue = None
            self._reconcile_closed()

    def _mark_gap(self, through: datetime) -> None:
        if through >= self._event_at:
            for key, slot in self._intervals.items():
                if key.window.end > self._event_at and (
                    key.start < through or through == self._event_at and key.start <= through
                ):
                    slot.issue = "coordinator_gap"

    def mark_input_loss(self, start: datetime, end: datetime) -> None:
        """Invalidate affected assessments, including already closed keys."""
        start, end = _utc(start), _utc(end)
        if end < start:
            raise ValueError("invalid input loss range")
        with self._lock:
            for key, slot in self._intervals.items():
                if key.start <= end and key.start + QUARTER > start:
                    slot.issue = "input_loss"
            self._reconcile_closed()

    def advance(self, at: datetime) -> str:
        """Close due intervals explicitly, with no sample or consumer required."""
        at = _utc(at)
        with self._lock:
            if self._closed:
                return "closed"
            if at < self._clock:
                self._break_continuity(self._clock)
                return "clock_rollback"
            self._clock = at
            self._closed_through = max(self._first, min(quarter_start(at), self._end))
            if self._stream_issue is not None:
                self._mark_gap(at)
            self._reconcile_closed()
            return "stream_gap" if self._stream_issue is not None else "advanced"

    def invalidate(self, expected: QuarterRevision, reason: str) -> bool:
        """Explicit conservative correction in this observation window."""
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 128:
            raise ValueError("invalid diagnosis")
        with self._lock:
            slot = self._intervals.get(expected.key)
            if self._closed or slot is None or slot.latest != expected:
                return False
            slot.issue = reason
            self._assess(expected.key, slot)
            return True

    def _reconcile_closed(self) -> None:
        for key, slot in self._intervals.items():
            if key.start < self._closed_through:
                self._assess(key, slot)

    def _assess(self, key: QuarterKey, slot: _Interval) -> None:
        assessment = slot.evidence()
        value = assessment.energy_wh
        previous = slot.latest
        if previous is not None and assessment.matches(previous):
            return
        # An outstanding revision is frozen until its exact receipt arrives.
        if slot.pending is not None:
            return
        assessed = max(self._clock, self._event_at, key.window.end)
        item = None
        if value is not None:
            item = Measurement(
                replace(slot.binding, channel=key.channel),
                MeasurementTimes(assessed, assessed, validity=key.window),
                assessment.availability, Freshness.UNKNOWN, Quality.ESTIMATED, value,
            )
        slot.latest = slot.pending = QuarterRevision(
            key, 1 if previous is None else previous.revision + 1, assessment.availability, assessed, item,
            reason=assessment.reason, supersedes=previous.revision if previous else None,
        )
        slot.retry_status = "pending"

    def flush_one(self, *, key: QuarterKey | None = None) -> CommitAttempt:
        """Invoke the configured writer once; the caller owns timing and retries."""
        with self._lock:
            if self._writing:
                return CommitAttempt("busy")
            slots = self._intervals.values() if key is None else (self._intervals[key],)
            for slot in slots:
                if slot.pending is not None and slot.retry_status != WriteFailure.CONFLICT:
                    break
            else:
                return CommitAttempt("conflict" if any(row.pending for row in slots) else "idle")
            record = slot.pending
            self._writing = True
        status = "unknown_outcome"
        try:
            response = self._writer(self._instance, record)
            if isinstance(response, CommitReceipt) and response.matches_record(record):
                status = "confirmed"
            elif isinstance(response, WriteFailure):
                status = response.value
            else:
                status = "unknown_outcome"
        except Exception:
            status = "unknown_outcome"
        finally:
            with self._lock:
                self._writing = False
                slot.retry_status = status
                if status == "confirmed":
                    slot.confirmed, slot.pending = record, None
                    self._assess(record.key, slot)
        return CommitAttempt(status, record)

    def read(self) -> QuarterView:
        """Immutable status and latest simulated-writer confirmations for Phase 1E."""
        with self._lock:
            intervals = []
            confirmed_through = self._closed_through
            for key, slot in self._intervals.items():
                if slot.latest is None:
                    continue
                assessment = slot.evidence()
                confirmed = slot.confirmed
                current = (confirmed if confirmed is slot.latest and slot.pending is None
                           and assessment.matches(confirmed) else None)
                if current is None:
                    confirmed_through = min(confirmed_through, key.start)
                intervals.append(IntervalView(
                    key, assessment, slot.latest, slot.pending, confirmed, current,
                    "confirmed" if current is not None else slot.retry_status,
                ))
            # Order immutable reads in this instance, including assessment and
            # receipt changes which do not advance the coordinator cursor.
            self._observation_sequence += 1
            return QuarterView(self._instance, self._cursor, self._start, self._end, self._closed_through,
                               confirmed_through, tuple(intervals), self._stream_issue,
                               self._observation_sequence)

    def close(self) -> None:
        """Stop ingest and advancement. Retain outstanding commits for explicit draining."""
        with self._lock:
            self._closed = True
            self._anchors.clear()
