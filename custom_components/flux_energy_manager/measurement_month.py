"""Isolated calendar history and conservative monthly peak estimates."""

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from functools import lru_cache
from statistics import median
from threading import Lock
from uuid import UUID
from zoneinfo import ZoneInfo

from .measurement_contract import (
    Availability, Direction, MeasurementChannel, Quality, Quantity, QuarterKey, QuarterRevision,
)
from .measurement_quarter import IntervalAssessment, IntervalView, MAX_INTERVALS, QuarterView
from .monthly_forecast import month_after, month_before
from .precision_quarter import QUARTER, quarter_start


DEFAULT_HISTORY_KEYS = 32_768
MAX_HISTORY_KEYS = 131_072
TRAINING_DAYS = 56
_DAY = timedelta(days=1)
_QUARTER_US = QUARTER // timedelta(microseconds=1)
_PENDING_STATUSES = frozenset(("pending", "failed", "unknown_outcome", "conflict"))
DEFAULT_GROUPS = ("weekday",) * 5 + ("weekend",) * 2


def _utc(at: datetime) -> datetime:
    if not isinstance(at, datetime) or at.utcoffset() is None:
        raise ValueError("timezone-aware timestamp required")
    return at.astimezone(timezone.utc)


def _month(day: date) -> str:
    return day.isoformat()[:7]


@lru_cache(maxsize=32)
def month_starts(month: str, zone: ZoneInfo) -> tuple[datetime, ...]:
    """Assign each UTC quarter to the local date of its start instant."""
    start = datetime.fromisoformat(month + "-01").replace(tzinfo=timezone.utc)
    end = datetime.fromisoformat(month_after(month) + "-01").replace(tzinfo=timezone.utc)
    # Enumerate in UTC, then classify, even if local midnight is ambiguous,
    # skipped or shifted away from the UTC quarter grid.
    first = start - _DAY
    return tuple(
        at for offset in range((end + _DAY - first) // QUARTER)
        if _month((at := first + offset * QUARTER).astimezone(zone).date()) == month
    )


@dataclass(frozen=True, slots=True)
class Peak:
    key: QuarterKey
    kw: Fraction
    quality: Quality


@dataclass(frozen=True, slots=True)
class MonthCoverage:
    expected: int
    closed: int
    open: int
    future: int
    with_status: int
    missing: int
    invalid: int
    conflicts: int
    numeric: int
    estimated: int
    qualified: int
    writer_confirmed_status: int
    writer_confirmed_numeric: int

    @property
    def without_status(self) -> int:
        return self.closed - self.with_status


@dataclass(frozen=True, slots=True)
class ObservedMonth:
    month: str
    highest_known: Peak | None
    highest_writer_confirmed: Peak | None
    coverage: MonthCoverage
    closed_month: bool

    @property
    def complete_numeric_coverage(self) -> bool:
        expected = self.coverage.expected if self.closed_month else self.coverage.closed
        return expected > 0 and self.coverage.numeric == expected


@dataclass(frozen=True, slots=True)
class Forecast:
    target_month: str
    diagnosis: str
    expected_days: int
    complete_days: int
    group_days: tuple[tuple[str, int], ...]
    last_complete_day: date | None
    peak_kw: Fraction | None = None
    low_kw: Fraction | None = None
    high_kw: Fraction | None = None
    method: str = "recency_weighted_daily_peaks_by_weekday_group"
    uncertainty: str = "empirical_spread_not_prediction_interval"


@dataclass(frozen=True, slots=True)
class MonthlyView:
    channel: MeasurementChannel
    timezone: str
    as_of: datetime
    previous: ObservedMonth
    current: ObservedMonth
    forecast: Forecast
    knowledge_basis: str = "current_ram_snapshot"

    @property
    def calendar_cutoff(self) -> datetime:
        return self.as_of


@dataclass(frozen=True, slots=True)
class IngestSummary:
    status: str
    updated: int = 0
    ignored: int = 0
    conflicts: int = 0


@dataclass(frozen=True, slots=True)
class _Entry:
    instance: UUID
    sequence: int
    row: IntervalView
    conflict: bool = False
    quarantined: bool = False


class MonthHistory:
    """Bounded read model of trusted in-process QuarterEngine views.

    A conflicting key has no current contribution until a later qualified
    cross-instance reconciliation. This module has no such authority.
    """

    def __init__(self, *, capacity: int = DEFAULT_HISTORY_KEYS):
        if type(capacity) is not int or not 1 <= capacity <= MAX_HISTORY_KEYS:
            raise ValueError("invalid history capacity")
        self._capacity = capacity
        self._rows: dict[QuarterKey, _Entry] = {}
        self._lock = Lock()

    def ingest(self, view: QuarterView) -> IngestSummary:
        if (not isinstance(view, QuarterView) or not isinstance(view.instance, UUID)
                or type(view.observation_sequence) is not int or view.observation_sequence < 1
                or type(view.intervals) is not tuple or len(view.intervals) > MAX_INTERVALS):
            raise ValueError("invalid quarter view")
        first, end, closed = map(_utc, (view.observed_from, view.observation_end, view.closed_through))
        first_key = quarter_start(first)
        if (not first < end or not first_key <= closed <= end
                or closed != quarter_start(closed) or end != quarter_start(end)):
            raise ValueError("invalid observation range")
        with self._lock:
            changes = {}
            seen = set()
            added = ignored = conflicts = 0
            for row in view.intervals:
                if (not isinstance(row, IntervalView) or not isinstance(row.key, QuarterKey)
                        or not self._valid_row(row) or row.key in seen
                        or not first_key <= row.key.start < closed):
                    raise ValueError("invalid or duplicate quarter row")
                key = row.key
                seen.add(key)
                old = self._rows.get(key)
                if old is None:
                    added += 1
                elif old.conflict:
                    ignored += 1
                    continue
                elif old.instance != view.instance:
                    changes[key] = replace(old, conflict=True)
                    conflicts += 1
                    continue
                elif view.observation_sequence < old.sequence:
                    ignored += 1
                    continue
                elif (view.observation_sequence == old.sequence and old.row != row
                      or row.latest.revision < old.row.latest.revision
                      or row.latest.assessed_at < old.row.latest.assessed_at
                      or row.latest.revision == old.row.latest.revision and row.latest != old.row.latest
                      or (row.last_confirmed is not None and row.last_confirmed.revision == old.row.latest.revision
                          and row.last_confirmed != old.row.latest)
                      or self._confirmation_regressed(old.row.last_confirmed, row.last_confirmed)):
                    changes[key] = replace(old, conflict=True)
                    conflicts += 1
                    continue
                elif view.observation_sequence == old.sequence:
                    ignored += 1
                    continue
                changes[key] = _Entry(view.instance, view.observation_sequence, row,
                                      quarantined=old is not None and old.quarantined)
            if len(self._rows) + added > self._capacity:
                return IngestSummary("capacity_exceeded")
            self._rows.update(changes)
            return IngestSummary("conflict" if conflicts else "accepted", len(changes) - conflicts, ignored, conflicts)

    def quarantine_range(self, start: datetime, end: datetime, *, retired_before: datetime) -> int:
        """Withhold affected retired values without deleting or reissuing receipts."""
        start, end, retired_before = map(_utc, (start, end, retired_before))
        if end < start:
            raise ValueError("invalid quarantine range")
        count = 0
        with self._lock:
            for key, entry in self._rows.items():
                if (not entry.quarantined and key.start < retired_before
                        and key.start <= end and key.start + QUARTER > start):
                    self._rows[key] = replace(entry, quarantined=True)
                    count += 1
        return count

    @staticmethod
    def _valid_row(row: IntervalView) -> bool:
        assessment = row.assessment
        if (not isinstance(assessment, IntervalAssessment) or not isinstance(row.latest, QuarterRevision)
                or type(assessment.status) is not str or type(row.commit_status) is not str):
            return False
        value, observed = assessment.energy_wh, assessment.observed_microseconds
        if type(observed) is not int or not 0 <= observed <= _QUARTER_US:
            return False
        if assessment.availability is Availability.AVAILABLE:
            if (type(value) not in (int, Fraction) or value < 0 or assessment.status != "estimated"
                    or observed != _QUARTER_US or assessment.reason is not None):
                return False
        else:
            if value is not None or type(assessment.reason) is not str or not assessment.reason.strip():
                return False
            if assessment.availability is Availability.INVALID:
                if assessment.status != "invalid":
                    return False
            elif (assessment.availability is not Availability.MISSING
                  or assessment.reason != assessment.status
                  or (assessment.status == "partial" and not 0 < observed < _QUARTER_US)
                  or (assessment.status in ("missing", "counter_not_attributable") and observed != 0)
                  or assessment.status not in ("partial", "missing", "counter_not_attributable")):
                return False
        latest, pending, last, current = row.latest, row.pending, row.last_confirmed, row.current_confirmed
        for record in (latest, pending, last, current):
            if record is not None and (
                not isinstance(record, QuarterRevision) or record.key != row.key
                or (record.measurement is not None and record.measurement.quality is not Quality.ESTIMATED)
            ):
                return False
        if pending is None:
            return (row.commit_status == "confirmed" and latest == last == current
                    and assessment.matches(latest))
        if pending != latest or current is not None or row.commit_status not in _PENDING_STATUSES:
            return False
        # While a revision is frozen the live assessment may legitimately
        # differ. Only the issued predecessor chain is constrained here.
        return (
            latest.supersedes is None if last is None else
            latest.supersedes == last.revision and last.assessed_at <= latest.assessed_at
        )

    @staticmethod
    def _confirmation_regressed(previous: QuarterRevision | None, incoming: QuarterRevision | None) -> bool:
        return previous is not None and (
            incoming is None or incoming.revision < previous.revision
            or incoming.assessed_at < previous.assessed_at
            or (incoming.revision == previous.revision and incoming != previous)
        )

    def evaluate(self, channel: MeasurementChannel, *, as_of: datetime, zone: ZoneInfo,
                 day_groups: tuple[str, ...] = DEFAULT_GROUPS) -> MonthlyView:
        """Use a calendar cutoff with today's retained RAM assessments and receipts.

        This does not reconstruct which revisions were known at the cutoff.
        A chronological replay must supply a separate prefix-only history.
        """
        if (not isinstance(zone, ZoneInfo) or not isinstance(channel, MeasurementChannel)
                or channel.quantity is not Quantity.INTERVAL_ENERGY or channel.direction is Direction.NET):
            raise ValueError("explicit channel and IANA timezone required")
        if type(day_groups) is not tuple or len(day_groups) != 7 or any(
            type(group) is not str or not group.strip() for group in day_groups
        ):
            raise ValueError("seven nonblank weekday groups required")
        at = _utc(as_of)
        today = at.astimezone(zone).date()
        month = _month(today)
        with self._lock:
            return MonthlyView(
                channel, zone.key, at,
                self._observed(channel, month_before(month), at, zone, closed_month=True),
                self._observed(channel, month, at, zone, closed_month=False),
                self._forecast(channel, month_after(month), today, at, zone, day_groups),
            )

    def _observed(self, channel, month, at, zone, *, closed_month):
        starts = month_starts(month, zone)
        closed = opened = status = invalid = conflicts = numeric = confirmed = confirmed_numeric = 0
        known_peak = confirmed_peak = None
        for start in starts:
            if start + QUARTER > at:
                opened += start <= at
                continue
            closed += 1
            key = QuarterKey(channel, start)
            entry = self._rows.get(key)
            if entry is None:
                continue
            status += 1
            if entry.conflict:
                conflicts += 1
                invalid += 1
                continue
            if entry.quarantined:
                invalid += 1
                continue
            row = entry.row
            if row.assessment.availability is Availability.INVALID:
                invalid += 1
            if row.assessment.energy_wh is not None:
                numeric += 1
                known_peak = _peak(known_peak, key, row.assessment.energy_wh)
            record = row.current_confirmed
            if record is not None:
                confirmed += 1
                if record.measurement is not None:
                    confirmed_numeric += 1
                    confirmed_peak = _peak(confirmed_peak, key, record.measurement.value)
        coverage = MonthCoverage(
            len(starts), closed, opened, len(starts) - closed - opened, status,
            closed - invalid - numeric, invalid, conflicts, numeric, numeric, 0, confirmed, confirmed_numeric,
        )
        return ObservedMonth(month, known_peak, confirmed_peak, coverage, closed_month)

    def _forecast(self, channel, target, today, at, zone, groups):
        first = today - TRAINING_DAYS * _DAY
        days = {}
        month, last_month = _month(first), _month(today)
        while month <= last_month:
            for start in month_starts(month, zone):
                day = start.astimezone(zone).date()
                if first <= day < today:
                    days.setdefault(day, []).append(start)
            month = month_after(month)
        samples = {}
        expected = 0
        for day, starts in days.items():
            if max(starts) + QUARTER > at:
                continue
            expected += 1
            peak_wh = 0
            for start in starts:
                entry = self._rows.get(QuarterKey(channel, start))
                if entry is None or entry.conflict or entry.quarantined or entry.row.assessment.energy_wh is None:
                    break
                peak_wh = max(peak_wh, entry.row.assessment.energy_wh)
            else:
                samples[day] = Fraction(peak_wh) / 250
        has_older_data = not samples and any(
            key.channel == channel and key.start.astimezone(zone).date() < first
            and not entry.conflict and not entry.quarantined and entry.row.assessment.energy_wh is not None
            for key, entry in self._rows.items()
        )
        return _predict(target, today, zone, groups, expected, samples, has_older_data=has_older_data)


def _peak(previous: Peak | None, key: QuarterKey, wh: Fraction) -> Peak:
    kw = Fraction(wh) / 250
    if previous is not None and previous.kw >= kw:
        return previous
    return Peak(key, kw, Quality.ESTIMATED)


def _weighted_quantile(values, q):
    total = sum(weight for _, weight in values)
    count = 0
    for value, weight in sorted(values):
        count += weight
        if count >= total * q:
            return value
    raise AssertionError("quantile requires samples")


def _predict(target, today, zone, groups, expected, samples, *, has_older_data=False):
    target_groups = sorted({groups[start.astimezone(zone).weekday()] for start in month_starts(target, zone)})
    grouped = {group: [] for group in target_groups}
    for day, value in samples.items():
        group = groups[day.weekday()]
        if group in grouped:
            grouped[group].append(((today - day).days, value))
    counts = tuple((group, len(values)) for group, values in grouped.items())
    last = max(samples, default=None)
    metadata = (expected, len(samples), counts, last)
    if has_older_data or (last is not None and (today - last).days > 7):
        return Forecast(target, "stale_history", *metadata)
    if len(samples) < 28 or 4 * len(samples) < 3 * expected:
        return Forecast(target, "insufficient_coverage", *metadata)
    if any(count < 4 for _, count in counts):
        return Forecast(target, "insufficient_day_group", *metadata)
    ranges = []
    for values in grouped.values():
        recent = [value for age, value in values if age <= 14]
        earlier = [value for age, value in values if 14 < age <= 28]
        if min(len(recent), len(earlier)) >= 3:
            left, right = median(recent), median(earlier)
            if max(left, right) > Fraction(3, 2) * min(left, right):
                return Forecast(target, "profile_shift", *metadata)
        weighted = [(value, 3 if age <= 14 else 2 if age <= 28 else 1) for age, value in values]
        ranges.append(tuple(_weighted_quantile(weighted, q) for q in (
            Fraction(9, 10), Fraction(3, 4), Fraction(49, 50),
        )))
    peak, low, high = (max(column) for column in zip(*ranges))
    return Forecast(target, "estimated", *metadata, peak, low, high)
