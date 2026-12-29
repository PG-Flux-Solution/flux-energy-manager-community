"""Serialized, RAM-only orchestration of the isolated measurement components."""

from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from threading import Lock
from time import monotonic_ns
from uuid import UUID
from zoneinfo import ZoneInfo

from .measurement_adapters import AdapterResult, HAReading, Relationship, adapt_ha
from .measurement_contract import CommitReceipt, QuarterKey, QuarterRevision, SourceBinding
from .measurement_coordinator import CoordinatorView, EventBatch, EventCursor, MeasurementCoordinator, SourceConfig
from .measurement_month import DEFAULT_HISTORY_KEYS, MAX_HISTORY_KEYS, MonthHistory, MonthlyView, TRAINING_DAYS
from .measurement_quarter import (
    DEFAULT_POWER_GAP, MAX_INTERVALS, IntervalView, QuarterEngine, QuarterSeries, WriteFailure, Writer,
)
from .precision_quarter import QUARTER, quarter_start


_MIN_GRACE = timedelta(hours=1)
_MAX_WINDOWS = 3
_DIAGNOSTIC_LIMIT = 64


@dataclass(frozen=True, slots=True)
class PipelineIssue:
    code: str
    start: datetime
    end: datetime
    count: int = 1


@dataclass(frozen=True, slots=True)
class WindowProgress:
    start: datetime
    end: datetime
    processed_cursor: EventCursor
    closed_through: datetime
    confirmed_through: datetime
    awaiting_history: bool
    pending_commits: int


@dataclass(frozen=True, slots=True)
class PipelineView:
    session: UUID
    started_at: datetime
    as_of: datetime
    months: tuple[MonthlyView, ...]
    windows: tuple[WindowProgress, ...]
    issues: tuple[PipelineIssue, ...]
    loss_span: tuple[datetime, datetime] | None
    issue_overflow: int


@dataclass(frozen=True, slots=True)
class SourceReport:
    source: SourceConfig
    reading: HAReading | None
    received_at: datetime


class TestMemoryWriter:
    """Window-scoped test double. No receipt is evidence of durability."""

    __test__ = False

    def __init__(self):
        self._rows: dict[tuple[UUID, QuarterKey], QuarterRevision] = {}

    def __call__(self, instance: UUID, record: QuarterRevision) -> CommitReceipt | WriteFailure:
        key = (instance, record.key)
        previous = self._rows.get(key)
        if previous == record:
            return CommitReceipt(record)
        if record.supersedes != (previous.revision if previous else None):
            return WriteFailure.CONFLICT
        if previous is None and len(self._rows) >= MAX_INTERVALS:
            return WriteFailure.FAILED
        self._rows[key] = record
        return CommitReceipt(record)


@dataclass(slots=True)
class _Window:
    start: datetime
    end: datetime
    engine: QuarterEngine
    cursor: EventCursor
    delivered: tuple[IntervalView, ...] | None = None
    attempts: dict[QuarterKey, tuple[int, int]] = field(default_factory=dict)
    awaiting_history: bool = False
    sealed: bool = False


def required_history_keys(series_count: int, correction_window: timedelta) -> int:
    """Budget calendar and training ranges on the UTC grid, with edge slack."""
    # Two 31-day months or the last 56 days (the ranges share their endpoint),
    # plus two days for opposite UTC offsets at the calendar boundaries.
    days = max(62, TRAINING_DAYS) + 2
    return series_count * (days * 96 + correction_window // QUARTER + 2)


class MeasurementPipeline:
    """Synchronous state owner intended to run behind one bounded async pump.

    Writer injection is for finite, isolated test doubles. A timeout is an
    exception reported by the test double, not cancellation of a side effect.
    """

    def __init__(self, sources: Iterable[SourceConfig], series: Iterable[QuarterSeries], *, zone: ZoneInfo,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 monotonic: Callable[[], int] = monotonic_ns, correction_window: timedelta = _MIN_GRACE,
                 window_slots: int = 96, history_capacity: int | None = None,
                 writer_factory: Callable[[], Writer] = TestMemoryWriter,
                 writer_attempts: int = 3, writer_budget: int = 32,
                 verify_relationship: Callable[[SourceBinding, SourceBinding], bool] | None = None,
                 coordinator: MeasurementCoordinator | None = None, capture_start: datetime | None = None):
        self._sources = tuple(sources)
        self._series = tuple(series)
        if not isinstance(zone, ZoneInfo) or not self._series or not self._sources:
            raise ValueError("explicit sources, output series and timezone required")
        bindings = {source.binding.channel for source in self._sources}
        if any(spec.channel not in bindings for spec in self._series):
            raise ValueError("series has no configured source channel")
        if len({spec.output for spec in self._series}) != len(self._series):
            raise ValueError("output series must be unique")
        if type(window_slots) is not int or not 1 <= window_slots <= MAX_INTERVALS:
            raise ValueError("invalid window length")
        slots = min(window_slots, MAX_INTERVALS // len(self._series))
        self._span = slots * QUARTER
        if not slots or not timedelta(0) <= correction_window <= self._span:
            raise ValueError("quarter capacity cannot accommodate the correction window")
        if (type(writer_attempts) is not int or not 1 <= writer_attempts <= MAX_INTERVALS
                or type(writer_budget) is not int or not 1 <= writer_budget <= MAX_INTERVALS):
            raise ValueError("invalid test writer budget")
        if any(source.relationship is Relationship.VERIFIED for source in self._sources) and verify_relationship is None:
            raise ValueError("verified alias requires an explicit relationship verifier")
        capacity = (max(DEFAULT_HISTORY_KEYS, required_history_keys(len(self._series), correction_window))
                    if history_capacity is None else history_capacity)
        if capacity > MAX_HISTORY_KEYS:
            raise ValueError("history scope exceeds the bounded isolated capacity")
        self._history = MonthHistory(capacity=capacity)
        self._writer_factory = writer_factory
        self._attempt_limit, self._writer_budget = writer_attempts, writer_budget
        self._zone, self._clock, self._grace = zone, clock, correction_window
        self._verify_relationship = verify_relationship
        self._coordinator = coordinator or MeasurementCoordinator(self._sources, clock=clock, monotonic=monotonic)
        self._checkpoint = self._coordinator.read()
        if capture_start is not None and (capture_start.utcoffset() is None or capture_start > self._checkpoint.as_of):
            raise ValueError("invalid capture start")
        self._started = self._checkpoint.as_of if capture_start is None else capture_start.astimezone(timezone.utc)
        self._next_start = quarter_start(self._started)
        self._retired_through = self._next_start
        self._loss_lookback = max(source.max_report_age for source in self._sources) + DEFAULT_POWER_GAP
        self._windows: list[_Window] = []
        self._issues: deque[PipelineIssue] = deque(maxlen=_DIAGNOSTIC_LIMIT)
        self._issue_overflow = 0
        self._loss_span: tuple[datetime, datetime] | None = None
        self._unallocated_loss: tuple[datetime, datetime] | None = None
        self._lock = Lock()
        self._closed = False
        self._prepare(self._checkpoint, replay_start=self._started)
        if self._started > quarter_start(self._started):
            self._issue("session_started_mid_quarter", quarter_start(self._started), self._started)

    def _issue(self, code: str, start: datetime, end: datetime, count: int = 1, *,
               loss: bool = True, distinct: bool = False) -> None:
        entry = PipelineIssue(code, start, max(start, end), count)
        if not distinct and self._issues and self._issues[-1] == entry:
            return
        if len(self._issues) == self._issues.maxlen:
            self._issue_overflow += 1
        self._issues.append(entry)
        if loss:
            prior = self._loss_span
            self._loss_span = (min(prior[0], start), max(prior[1], entry.end)) if prior else (start, entry.end)

    def _prepare(self, checkpoint: CoordinatorView, *, replay_start: datetime | None = None) -> None:
        at = checkpoint.as_of
        if self._next_start + self._span <= at:
            count = (at - self._next_start) // self._span
            end = self._next_start + count * self._span
            self._issue("windows_skipped", self._next_start, end, count)
            self._next_start = end
            self._trim_unallocated_loss()
        # Prepare the current and next output windows while retaining at most
        # one previous window for late corrections.
        while self._next_start <= at + self._span:
            start = self._next_start
            if len(self._windows) == _MAX_WINDOWS:
                if at >= start:
                    self._issue("window_backpressure", start, at)
                return
            end = start + self._span
            if start < at and start != quarter_start(self._started):
                self._issue("window_opened_after_start", start, at)
            engine = QuarterEngine(checkpoint, self._series, end=end, output_start=start,
                                   writer=self._test_writer(), replay_start=replay_start)
            if self._unallocated_loss is not None:
                engine.mark_input_loss(*self._unallocated_loss)
            window = _Window(start, end, engine, checkpoint.cursor)
            self._windows.append(window)
            engine.advance(at)
            self._deliver(window)
            self._next_start = end
            self._trim_unallocated_loss()

    def _trim_unallocated_loss(self) -> None:
        if self._unallocated_loss is not None:
            left, right = self._unallocated_loss
            self._unallocated_loss = (max(left, self._next_start), right) if right >= self._next_start else None

    def _test_writer(self) -> Writer:
        writer = self._writer_factory()

        def attempt(instance: UUID, record: QuarterRevision):
            try:
                return writer(instance, record)
            except TimeoutError:
                self._issue("writer_timeout", record.key.start, record.key.window.end, loss=False)
                raise

        return attempt

    def ingest(self, result: AdapterResult) -> str:
        with self._lock:
            if self._closed:
                return "closed"
            return self._ingest(result)

    def _ingest(self, result: AdapterResult) -> str:
        outcome = self._coordinator.ingest(result)
        stamp = result.measurement.times.reported_at or result.measurement.times.received_at
        if (outcome.status == "accepted" and self._windows
                and quarter_start(self._started) <= stamp < self._windows[0].start):
            self._issue("late_beyond_correction", stamp, self._windows[0].start, loss=False)
        self._sync()
        if outcome.status not in ("accepted", "repeated_report"):
            self._issue(outcome.status, stamp, self._checkpoint.as_of, loss=False)
        return outcome.status

    def ingest_ha(self, report: SourceReport) -> str:
        with self._lock:
            if self._closed:
                return "closed"
            source = report.source
            at = self._clock()
            if at < report.received_at:
                self._note_loss("receipt_clock_rollback", at, report.received_at)
                return "receipt_clock_rollback"
            result = adapt_ha(source.binding, report.reading, received_at=report.received_at,
                              processed_at=at, max_report_age=source.max_report_age,
                              polarity=source.polarity, upstream=source.upstream,
                              verify_relationship=self._verify_relationship)
            return self._ingest(result)

    def advance(self) -> None:
        with self._lock:
            if not self._closed:
                self._sync()

    def note_loss(self, start: datetime, end: datetime, count: int, *,
                  code: str = "input_overflow", record: bool = True) -> None:
        """Apply the safety effect; an uncertain retry can omit a second event count."""
        with self._lock:
            if not self._closed:
                self._note_loss(code, start, end, count, record=record)

    def _note_loss(self, code: str, start: datetime, end: datetime, count: int = 1, *, record: bool = True) -> None:
        if record:
            self._issue(code, start, end, count, distinct=True)
        # A lost report may have carried an older valid report time or the
        # right endpoint of a left-hold segment. Retain the actual receipt
        # span in the diagnostic and invalidate the plausible evidence span.
        left, right = min(start, end) - self._loss_lookback, max(start, end)
        if right >= self._next_start:
            # At most one envelope for output windows not yet allocated.
            # A union may conservatively include gaps between loss episodes.
            first = max(left, self._next_start)
            pending = self._unallocated_loss
            self._unallocated_loss = (first, right) if pending is None else (
                min(first, pending[0]), max(right, pending[1]),
            )
        if left < self._retired_through:
            affected = self._history.quarantine_range(left, right, retired_before=self._retired_through)
            if affected:
                self._issue("retired_intervals_quarantined", left, min(right, self._retired_through), affected)
        for source in self._sources:
            self._coordinator.set_connected(source.binding, False)
            self._coordinator.set_connected(source.binding, True)
        checkpoint = self._coordinator.read()
        for window in self._windows:
            window.engine.mark_input_loss(left, right)
            if window.sealed:
                continue
            self._recover(window, checkpoint, code)
        self._sync()

    def _recover(self, window: _Window, checkpoint: CoordinatorView, code: str) -> None:
        window.engine.consume(EventBatch(window.cursor, (), code))
        window.engine.recover(checkpoint)
        window.cursor = checkpoint.cursor

    def _sync(self) -> None:
        checkpoint = self._coordinator.read()
        at = checkpoint.as_of
        budget = self._writer_budget
        retained = []
        for window in self._windows:
            deadline = window.end + self._grace
            if not window.sealed:
                self._drain_events(window, checkpoint, deadline)
                window.engine.advance(at)
                window.sealed = at >= deadline
            budget = self._drain_writer(window, budget)
            view = self._deliver(window)
            if not window.sealed or window.awaiting_history:
                retained.append(window)
                continue
            self._report_pending(view.intervals)
            window.engine.close()
            self._retired_through = max(self._retired_through, window.end)
        self._windows = retained
        self._checkpoint = checkpoint
        self._prepare(checkpoint)

    def _drain_events(self, window: _Window, checkpoint: CoordinatorView, deadline: datetime) -> None:
        batch = self._coordinator.events_after(window.cursor)
        if batch.gap is None:
            ordered = tuple(event for event in batch.events if event.cursor.sequence <= checkpoint.cursor.sequence)
            eligible = tuple(event for event in ordered if event.at <= deadline)
            batch = EventBatch(eligible[-1].cursor if eligible else window.cursor, eligible)
            for event in eligible:
                if event.status == "clock_rollback":
                    self._issue("clock_rollback", event.at, checkpoint.as_of)
            for event in ordered[len(eligible):]:
                if event.accepted is not None:
                    stamp = event.accepted.measurement.times.reported_at
                    if stamp is not None and window.start <= stamp <= window.end:
                        self._issue("late_beyond_correction", stamp, window.end, loss=False)
        status = window.engine.consume(batch)
        if status == "processed":
            window.cursor = batch.cursor
        else:
            recovery = self._coordinator.read()
            self._issue(status, window.engine.read().closed_through, recovery.as_of)
            self._recover(window, recovery, status)

    def _drain_writer(self, window: _Window, budget: int) -> int:
        for row in window.engine.read().intervals:
            if not budget:
                break
            record = row.pending
            if record is None or row.commit_status == WriteFailure.CONFLICT:
                continue
            revision, count = window.attempts.get(row.key, (record.revision, 0))
            count = count if revision == record.revision else 0
            if count >= self._attempt_limit:
                continue
            window.attempts[row.key] = (record.revision, count + 1)
            outcome = window.engine.flush_one(key=row.key)
            budget -= 1
            if outcome.status != "confirmed":
                self._issue("writer_" + outcome.status, row.key.start, row.key.window.end, loss=False)
        return budget

    def _deliver(self, window: _Window):
        view = window.engine.read()
        if window.delivered != view.intervals:
            result = self._history.ingest(view)
            window.awaiting_history = result.status == "capacity_exceeded"
            if window.awaiting_history or result.conflicts:
                self._issue(result.status, window.start, view.closed_through, result.conflicts or 1)
            if not window.awaiting_history:
                window.delivered = view.intervals
        return view

    def _report_pending(self, rows: tuple[IntervalView, ...]) -> None:
        pending = [row.key for row in rows if row.pending is not None]
        if pending:
            self._issue("writer_unresolved", min(key.start for key in pending),
                        max(key.window.end for key in pending), len(pending), loss=False)

    def read(self) -> PipelineView:
        with self._lock:
            checkpoint = self._checkpoint
            windows = []
            for window in self._windows:
                view = window.engine.read()
                windows.append(WindowProgress(window.start, window.end, view.processed_cursor,
                                              view.closed_through, view.confirmed_through,
                                              window.awaiting_history, sum(row.pending is not None for row in view.intervals)))
            months = tuple(self._history.evaluate(spec.output, as_of=checkpoint.as_of, zone=self._zone)
                           for spec in self._series)
            return PipelineView(checkpoint.instance, self._started, checkpoint.as_of, months, tuple(windows),
                                tuple(self._issues), self._loss_span, self._issue_overflow)

    def close(self) -> tuple[PipelineIssue, ...]:
        with self._lock:
            if self._closed:
                return tuple(self._issues)
            self._sync()
            self._closed = True
            self._coordinator.close()
            for window in self._windows:
                view = self._deliver(window)
                self._report_pending(view.intervals)
                window.engine.close()
            return tuple(self._issues)
