"""Isolated owner of bounded live measurement state and immutable read views."""

from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from threading import Lock
from time import monotonic_ns
from uuid import UUID, uuid4

from .measurement_adapters import (
    AdapterResult, AuthorityResult, CounterDiagnostic, Polarity, Relationship, compare_ha_reports, counter_transition,
)
from .measurement_contract import (
    Availability, Freshness, Measurement, MeasurementChannel, MeasurementSnapshot, Origin,
    Quality, Quantity, SnapshotVersion, SourceBinding, TimeWindow, Trust,
)


MAX_SOURCES = 256
MAX_EVENTS = 512
_SourceKey = tuple[MeasurementChannel, str]


@dataclass(frozen=True, slots=True)
class SourceConfig:
    """Order in the configuration defines preference within each channel."""

    binding: SourceBinding
    max_report_age: timedelta
    polarity: Polarity = Polarity.AS_REPORTED
    upstream: SourceBinding | None = None
    relationship: Relationship = Relationship.UNKNOWN

    def __post_init__(self):
        if (self.binding.origin not in (Origin.HA_STATE, Origin.HA_DERIVED)
                or self.binding.trust is not Trust.UNVERIFIED
                or self.binding.channel.quantity is Quantity.INTERVAL_ENERGY
                or not isinstance(self.max_report_age, timedelta) or self.max_report_age <= timedelta(0)
                or not isinstance(self.polarity, Polarity) or not isinstance(self.relationship, Relationship)):
            raise ValueError("invalid live source configuration")
        if self.upstream is None:
            if self.relationship is not Relationship.UNKNOWN:
                raise ValueError("alias relationship requires an upstream binding")
        elif (self.binding.origin is not Origin.HA_DERIVED
              or self.upstream.channel != self.binding.channel or self.relationship is Relationship.UNKNOWN):
            raise ValueError("invalid alias scope")


def _key(binding: SourceBinding) -> _SourceKey:
    return binding.channel, binding.source_id


def _utc(at: datetime) -> datetime:
    if not isinstance(at, datetime) or at.utcoffset() is None:
        raise ValueError("timezone-aware clock required")
    return at.astimezone(timezone.utc)


@dataclass(slots=True)
class _SourceState:
    config: SourceConfig
    connected: bool = True
    fence: datetime | None = None
    watermark: datetime | None = None
    high_report: AdapterResult | None = None
    observed: AdapterResult | None = None
    accepted: AdapterResult | None = None
    fault: str | None = None
    fault_report: AdapterResult | None = None
    deadline: datetime | None = None
    continuity_broken: bool = False


@dataclass(frozen=True, slots=True)
class SourceView:
    binding: SourceBinding
    observed: AdapterResult | None
    accepted: AdapterResult | None
    watermark: datetime | None
    recovery_after: datetime | None
    issue: str | None


@dataclass(frozen=True, slots=True)
class ChannelView:
    channel: MeasurementChannel
    version: SnapshotVersion
    sources: tuple[SourceView, ...]
    snapshot: MeasurementSnapshot | None
    estimated_fallback: bool
    issue: str | None


@dataclass(frozen=True, slots=True)
class EventCursor:
    instance: UUID
    sequence: int


@dataclass(frozen=True, slots=True)
class CoordinatorEvent:
    cursor: EventCursor
    at: datetime
    status: str
    binding: SourceBinding | None
    accepted: AdapterResult | None
    selected: SourceBinding | None
    continuity: CounterDiagnostic | None


@dataclass(frozen=True, slots=True)
class EventBatch:
    cursor: EventCursor
    events: tuple[CoordinatorEvent, ...]
    gap: str | None = None


@dataclass(frozen=True, slots=True)
class CoordinatorView:
    cursor: EventCursor
    as_of: datetime
    channels: tuple[ChannelView, ...]

    @property
    def instance(self) -> UUID:
        return self.cursor.instance


@dataclass(frozen=True, slots=True)
class IngestResult:
    """One delivery result. A caller can forward accepted events to Phase 1D."""

    status: str
    accepted: AdapterResult | None = None
    continuity: CounterDiagnostic | None = None
    cursor: EventCursor | None = None


@dataclass(slots=True)
class _ChannelState:
    sources: list[_SourceState]
    source_revision: int = 1
    data_revision: int = 1
    selected: _SourceKey | None = None


class MeasurementCoordinator:
    """One lock serializes state changes and reads. The caller owns scheduling."""

    def __init__(self, sources: Iterable[SourceConfig], *,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 monotonic: Callable[[], int] = monotonic_ns,
                 authority_bindings: Iterable[SourceBinding] = ()):
        self._lock = Lock()
        self._clock = clock
        self._monotonic = monotonic
        self._wall = self._anchor = _utc(clock())
        self._tick = self._anchor_tick = monotonic()
        self._clock_ok = True
        self._instance = uuid4()
        self._sequence = 0
        self._events: deque[CoordinatorEvent] = deque(maxlen=MAX_EVENTS)
        self._closed = False
        self._config_revision = 1
        self._sources, self._channels = self._configure(sources)
        self._authority = set()
        for binding in authority_bindings:
            if (binding.origin is not Origin.INTERVAL_PROVIDER
                    or binding.channel.quantity is not Quantity.INTERVAL_ENERGY
                    or binding.trust is not Trust.UNVERIFIED
                    or binding in self._authority or len(self._authority) >= MAX_SOURCES):
                raise ValueError("invalid historical candidate scope")
            self._authority.add(binding)

    @staticmethod
    def _configure(sources: Iterable[SourceConfig]):
        configured = {}
        channels = {}
        for config in sources:
            key = _key(config.binding)
            if len(configured) >= MAX_SOURCES or key in configured:
                raise ValueError("duplicate source or source limit exceeded")
            state = _SourceState(config)
            configured[key] = state
            channels.setdefault(config.binding.channel, _ChannelState([])).sources.append(state)
        for state in configured.values():
            seen = {_key(state.config.binding)}
            upstream = state.config.upstream
            while upstream is not None:
                key = _key(upstream)
                target = configured.get(key)
                if key in seen or target is None or target.config.binding != upstream:
                    raise ValueError("cyclic, missing or mismatched alias binding")
                seen.add(key)
                upstream = target.config.upstream
        return configured, channels

    def _now(self) -> tuple[datetime, datetime, bool]:
        wall, tick = _utc(self._clock()), self._monotonic()
        if tick < self._tick:
            raise ValueError("monotonic clock moved backwards")
        elapsed = timedelta(microseconds=(tick - self._anchor_tick) // 1000)
        projected = self._anchor + elapsed
        if wall > projected:
            self._anchor, self._anchor_tick = wall, tick
        self._tick = tick
        clock_ok = wall >= self._wall
        self._wall = max(wall, self._wall)
        now = max(wall, projected)
        self._expire(now)
        if self._clock_ok and not clock_ok:
            self._config_revision += 1
            for state in self._sources.values():
                if state.connected:
                    state.fence = now if state.fence is None else max(now, state.fence)
                    state.fault = "clock_rollback"
                    state.deadline = None
                    state.continuity_broken = True
            for channel in self._channels.values():
                channel.selected = None
            self._emit("clock_rollback", now)
        self._clock_ok = clock_ok
        return wall, now, clock_ok

    def _cursor(self) -> EventCursor:
        return EventCursor(self._instance, self._sequence)

    def _emit(self, status: str, at: datetime, binding: SourceBinding | None = None, *,
              accepted: AdapterResult | None = None, continuity: CounterDiagnostic | None = None) -> EventCursor:
        selected = None
        if binding is not None:
            selected = self._refresh_selection(self._channels[binding.channel], at)
        self._sequence += 1
        cursor = self._cursor()
        self._events.append(CoordinatorEvent(cursor, at, status, binding, accepted, selected, continuity))
        return cursor

    def _expire(self, now: datetime) -> None:
        due = [(source.deadline, source) for source in self._sources.values()
               if source.deadline is not None and now >= source.deadline]
        for deadline, source in sorted(due, key=lambda row: row[0]):
            source.deadline = None
            source.fault = "stale_report"
            source.continuity_broken = True
            binding = source.config.binding
            self._channels[binding.channel].source_revision += 1
            self._emit("stale_report", deadline, binding)

    def reconfigure(self, sources: Iterable[SourceConfig]) -> None:
        configured, channels = self._configure(sources)
        with self._lock:
            if self._closed:
                raise RuntimeError("coordinator is closed")
            _, now, _ = self._now()
            if tuple(state.config for state in configured.values()) == tuple(
                state.config for state in self._sources.values()
            ):
                return
            for key, state in configured.items():
                previous = self._sources.get(key)
                if previous is not None and previous.config == state.config:
                    state.accepted = previous.accepted
                    state.watermark = previous.watermark
                if previous is not None and previous.config.binding == state.config.binding:
                    state.connected = previous.connected
                state.fence = now
                state.fault = "configuration_changed"
                state.continuity_broken = True
            self._sources, self._channels = configured, channels
            self._config_revision += 1
            self._emit("configuration_changed", now)

    def set_connected(self, binding: SourceBinding, connected: bool) -> None:
        with self._lock:
            if self._closed:
                raise RuntimeError("coordinator is closed")
            state = self._sources.get(_key(binding))
            if state is None or state.config.binding != binding:
                raise ValueError("unknown source binding")
            _, now, _ = self._now()
            if state.connected == connected:
                return
            state.connected = connected
            state.fence = now
            state.fault = "awaiting_reconnect_report" if connected else "disconnected"
            state.deadline = None
            state.continuity_broken = True
            channel = self._channels[binding.channel]
            channel.source_revision += 1
            channel.data_revision += 1
            self._emit(state.fault, now, binding)

    def ingest(self, result: AdapterResult) -> IngestResult:
        with self._lock:
            if self._closed:
                return IngestResult("closed")
            wall, now, clock_ok = self._now()
            if not isinstance(result, AdapterResult):
                return IngestResult("unsupported_live_evidence")
            item = result.measurement
            state = self._sources.get(_key(item.binding))
            if state is None or state.config.binding != item.binding:
                return IngestResult("unknown_source_binding")
            if (item.quality not in (Quality.UNKNOWN, Quality.ESTIMATED)
                    or item.epoch is not None or item.times.measured_at is not None):
                return IngestResult("unsupported_live_evidence")
            state.observed = result
            if not state.connected:
                return IngestResult("disconnected")

            report = item.times.reported_at
            if not clock_ok or item.times.processed_at > wall:
                return self._invalidate(state, result, "invalid_coordinator_time", now, fence=now)
            if report is not None and state.watermark is not None and report < state.watermark:
                return IngestResult("out_of_order_report")
            config = state.config
            if (result.polarity, result.upstream_binding, result.relationship) != (
                config.polarity, config.upstream, config.relationship,
            ):
                return self._invalidate(state, result, "report_configuration_changed", now, fence=now)
            if report is None:
                return self._invalidate(state, result, item.reason or "report_time_unknown", now, fence=now)
            if state.fence is not None and report <= state.fence:
                return IngestResult("before_recovery_boundary")
            if state.high_report is not None:
                comparison = compare_ha_reports(state.high_report, result)
                if comparison == "repeated_report":
                    return IngestResult(comparison)
                if comparison == "conflicting_report":
                    return self._invalidate(state, result, comparison, now, fence=report)
                if comparison != "new_report":
                    return IngestResult(comparison)

            state.high_report = result
            state.watermark = report
            if item.availability is not Availability.AVAILABLE:
                return self._invalidate(state, result, item.reason or "unavailable", now)
            deadline = self._live_deadline(config, item, now)
            if item.freshness is not Freshness.FRESH or deadline is None:
                return self._invalidate(state, result, "stale_or_unknown_report", now)

            previous = state.accepted
            state.accepted = result
            state.deadline = deadline
            state.fault = None
            state.fault_report = None
            state.fence = None
            channel = self._channels[item.binding.channel]
            channel.data_revision += 1
            selected = self._refresh_selection(channel, now)
            continuity = None
            if previous is not None and item.binding.channel.quantity is Quantity.COUNTER_ENERGY:
                continuity = (CounterDiagnostic("counter_interrupted") if state.continuity_broken or selected != item.binding
                              else counter_transition(previous.measurement, item))
            state.continuity_broken = selected != item.binding
            cursor = self._emit("accepted", now, item.binding, accepted=result, continuity=continuity)
            return IngestResult("accepted", result, continuity, cursor)

    def _invalidate(self, state: _SourceState, result: AdapterResult, reason: str, now: datetime,
                    *, fence: datetime | None = None) -> IngestResult:
        if state.fault == reason and state.fault_report is not None:
            prior, item = state.fault_report.measurement, result.measurement
            if (prior.times.reported_at, prior.availability, prior.value, prior.reason) == (
                item.times.reported_at, item.availability, item.value, item.reason,
            ):
                return IngestResult(reason)
        state.fault_report = result
        state.fault = reason
        state.deadline = None
        state.continuity_broken = True
        if fence is not None:
            state.fence = fence if state.fence is None else max(state.fence, fence)
        self._channels[state.config.binding.channel].data_revision += 1
        return IngestResult(reason, cursor=self._emit(reason, now, state.config.binding))

    @staticmethod
    def _live_deadline(config: SourceConfig, item: Measurement, now: datetime) -> datetime | None:
        window, report = item.times.validity, item.times.reported_at
        if window is None or report is None or not window.contains(now):
            return None
        deadline = report + min(window.end - report, config.max_report_age)
        return deadline if report <= now < deadline else None

    def read(self) -> CoordinatorView:
        with self._lock:
            if self._closed:
                raise RuntimeError("coordinator is closed")
            _, now, clock_ok = self._now()
            return self._view(now, clock_ok)

    def _alias_group(self, state: _SourceState) -> _SourceKey:
        while state.config.upstream is not None:
            state = self._sources[_key(state.config.upstream)]
        return _key(state.config.binding)

    def _selection(self, state: _ChannelState, now: datetime) -> tuple[_SourceState | None, bool]:
        first = None
        alias_values = {}
        for source in state.sources:
            if source.deadline is None or now >= source.deadline:
                continue
            if first is None:
                first = source
            item = source.accepted.measurement
            group = (self._alias_group(source), item.times.reported_at)
            if alias_values.setdefault(group, item.value) != item.value:
                return None, True
        return first, False

    def _refresh_selection(self, state: _ChannelState, at: datetime) -> SourceBinding | None:
        selected, _ = self._selection(state, at)
        binding = selected.config.binding if selected else None
        key = _key(binding) if binding is not None else None
        if key != state.selected:
            for affected in (state.selected, key):
                if affected is not None:
                    self._sources[affected].continuity_broken = True
            state.selected = key
            state.source_revision += 1
        return binding

    def _view(self, now: datetime, clock_ok: bool) -> CoordinatorView:
        views = []
        for channel, state in self._channels.items():
            sources = []
            for source in state.sources:
                config = source.config
                issue = source.fault
                if issue is None:
                    if source.accepted is None:
                        issue = "awaiting_report"
                    elif not clock_ok:
                        issue = "clock_rollback"
                sources.append(SourceView(
                    config.binding, source.observed, source.accepted, source.watermark, source.fence, issue,
                ))

            selected, conflict = self._selection(state, now)
            binding = selected.config.binding if selected else sources[0].binding
            version = SnapshotVersion(binding, state.source_revision, state.data_revision, self._config_revision)
            snapshot = None
            if selected is not None:
                item = selected.accepted.measurement
                snapshot = MeasurementSnapshot(version, TimeWindow(now, selected.deadline), (item,))
            issue = "alias_conflict" if conflict else None if selected else "no_live_value"
            views.append(ChannelView(
                channel, version, tuple(sources), snapshot, bool(selected and binding != sources[0].binding), issue,
            ))
        return CoordinatorView(self._cursor(), now, tuple(views))

    def events_after(self, cursor: EventCursor) -> EventBatch:
        """Return ordered events after a processed cursor, or require resync.

        A caller takes its initial checkpoint from read().cursor. A gap means
        the previous stream cannot be resumed and must not bridge continuity.
        """
        with self._lock:
            if not self._closed:
                self._now()
            current = self._cursor()
            if cursor.instance != self._instance:
                return EventBatch(current, (), "instance_changed")
            if type(cursor.sequence) is not int or not 0 <= cursor.sequence <= self._sequence:
                return EventBatch(current, (), "invalid_cursor")
            if self._events and cursor.sequence < self._events[0].cursor.sequence - 1:
                return EventBatch(current, (), "events_evicted")
            events = tuple(event for event in self._events if event.cursor.sequence > cursor.sequence)
            return EventBatch(current, events)

    def current_estimates(self, view: CoordinatorView) -> tuple[Measurement, ...]:
        """Recheck a view under the owner lock. Estimates confer no authorization."""
        with self._lock:
            if self._closed or view.instance != self._instance:
                return ()
            _, now, clock_ok = self._now()
            current = self._view(now, clock_ok)
            by_channel = {entry.channel: entry for entry in current.channels}
            candidates = []
            for entry in view.channels:
                live = by_channel.get(entry.channel)
                if (entry.snapshot is not None and live is not None and live.snapshot is not None
                        and entry.snapshot.measurements == live.snapshot.measurements and not live.issue):
                    candidates.extend(entry.snapshot.fresh_candidates(live.version, at=now, effective_at=now))
            return tuple(candidates)

    def historical_candidate(self, result: AuthorityResult) -> AuthorityResult | None:
        """Pass through exact scoped provider envelopes without revision or energy decisions."""
        with self._lock:
            if self._closed:
                return None
            item, record = result.measurement, result.provider_record
            if (record is not None and item.binding in self._authority
                    and item.availability is Availability.AVAILABLE and item.quality is Quality.UNKNOWN
                    and item.freshness is Freshness.UNKNOWN and record.finality == "final"
                    and record.meter_id == item.binding.channel.meter_id and record.source_id == item.binding.source_id
                    and item.times.validity is not None
                    and (item.times.validity.start, item.times.validity.end) == (record.start, record.end)):
                return result
            return None

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            _, now, _ = self._now()
            self._closed = True
            self._sources.clear()
            self._channels.clear()
            self._authority.clear()
            self._emit("closed", now)
