"""Opt-in capture for isolated HA parallel measurement."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from functools import partial
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import callback
from homeassistant.helpers import device_registry, entity_registry
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_state_report_event,
    async_track_time_interval,
    async_track_utc_time_change,
)
from homeassistant.util import dt as dt_util

from . import CAPTURE_KEY
from .precision_quarter import Observation, Snapshot, quarter_start
from .precision_planning import load_planning_history, publish_planning_evidence
from .precision_storage import PrecisionStorageError, PrecisionStore


CHECK_INTERVAL = timedelta(seconds=5)
CHECKPOINT_INTERVAL = timedelta(seconds=15)
CHECKPOINT_DEADLINE = timedelta(seconds=30)
FRESHNESS = timedelta(seconds=60)
MAX_PENDING = 2048
MAX_METERS = 8
_UNITS = {"power": {"W": 1, "kW": 1000},
          "import": {"Wh": 1, "kWh": 1000}, "export": {"Wh": 1, "kWh": 1000}}


@dataclass(frozen=True)
class CaptureSource:
    channel: str
    entity_id: str
    measurement_time_attribute: str = "measurement_time"
    counter_epoch_attribute: str = "counter_epoch"
    error_wh: Fraction | None = None
    modulus_wh: Fraction | None = None
    wrap_count_attribute: str = "counter_wrap_count"


@dataclass(frozen=True)
class CaptureConfig:
    device_identifier: tuple[str, str]
    sources: tuple[CaptureSource, ...]


@dataclass(frozen=True)
class _Source:
    spec: CaptureSource
    identity: str


@dataclass(frozen=True)
class _Binding:
    meter: str
    device_id: str
    device_identifier: tuple[str, str]
    sources: tuple[_Source, ...]

    def persisted(self):
        return {
            "device_id": self.device_id, "device_identifier": self.device_identifier,
            "sources": [(source.spec.channel, source.spec.entity_id, source.identity) for source in self.sources],
        }


@dataclass(frozen=True)
class CaptureView:
    generation: int | None = None
    snapshot: Snapshot | None = None
    stale_channels: tuple[str, ...] = ()
    issue: str | None = None
    dropped: int = 0


def _registered_source(registry, spec, device_id):
    row = registry.async_get(spec.entity_id)
    if (row is None or row.disabled or row.device_id != device_id
            or row.domain != "sensor" or not row.unique_id or not row.config_entry_id):
        raise ValueError("unverified_precision_source")
    identity = sha256(repr((row.id, row.platform, row.unique_id, row.config_entry_id)).encode()).hexdigest()
    return _Source(spec, identity)


def _binding(hass, config):
    if not config.sources or len({item.channel for item in config.sources}) != len(config.sources):
        raise ValueError("invalid_precision_channels")
    if len({item.entity_id for item in config.sources}) != len(config.sources):
        raise ValueError("duplicate_precision_entity")
    if any(
        item.channel not in _UNITS or not item.measurement_time_attribute
        or (item.channel != "power" and not item.counter_epoch_attribute)
        or (item.error_wh is not None and (
            item.channel == "power" or type(item.error_wh) not in (int, Fraction) or item.error_wh < 0
        ))
        or (item.modulus_wh is not None and (
            item.channel == "power" or type(item.modulus_wh) not in (int, Fraction) or item.modulus_wh <= 0
        ))
        for item in config.sources
    ):
        raise ValueError("invalid_precision_source_config")
    device_reg = device_registry.async_get(hass)
    # Core 2026.2 exposes a mapping. Newer registries with per-entry device
    # lookups expose an iterable of device entries.
    entries = device_reg.devices
    if not hasattr(device_reg, "async_get_devices"):
        entries = entries.values()
    devices = [device for device in entries if config.device_identifier in device.identifiers]
    if len(devices) != 1:
        raise ValueError("unverified_precision_device")
    (device,) = devices
    registry = entity_registry.async_get(hass)
    sources = tuple(_registered_source(registry, spec, device.id)
                    for spec in sorted(config.sources, key=lambda item: item.channel))
    # One owner per device even if a second entry supplies an alternative identifier.
    return _Binding(device.id, device.id, config.device_identifier, sources)


class _Owner:
    def __init__(self, hass, store, binding, clock, queue_limit, *, ownership_store=None):
        self.hass = hass
        self.store = store
        self.ownership_store = ownership_store
        self.write_lock = asyncio.Lock()
        self.binding = binding
        self.clock = clock
        self.queue_limit = queue_limit
        self.sources = {item.spec.entity_id: item for item in binding.sources}
        self.channel_times = {}
        self.stale_channels = tuple(source.spec.channel for source in binding.sources)
        self.last_evidence = {}
        self.power_epoch = uuid4().hex
        self.reporting_lock = asyncio.Lock()
        self.reporting_cache = None
        self.cost_cache = {}
        self.pending = []
        self.inflight = 0
        self.entries = set()
        self.planning_entries = set()
        self.planning_history = None
        self.authority_pending = False
        self.checkpoint = None
        self.job = None
        self.issue = None
        self.dropped = 0
        self.closed = False
        self.unsubscribers = ()

    @callback
    def start(self):
        entities = tuple(self.sources)
        self.unsubscribers = (
            async_track_state_change_event(self.hass, entities, self._event),
            async_track_state_report_event(self.hass, entities, self._event),
            async_track_time_interval(self.hass, self._tick, CHECK_INTERVAL),
            async_track_utc_time_change(self.hass, self._boundary, minute=(0, 15, 30, 45), second=0),
        )
        for entity, source in self.sources.items():
            # A cached power state cannot bridge time before this capture session.
            if source.spec.channel != "power":
                self._record(source, self.hass.states.get(entity), self.clock())

    @callback
    def _event(self, event):
        source = self.sources[event.data["entity_id"]]
        self._record(source, event.data.get("new_state"), self.clock(),
                     event.data.get("last_reported", event.time_fired))

    def _valid_binding(self):
        devices = device_registry.async_get(self.hass)
        device = devices.async_get(self.binding.device_id)
        if device is None or self.binding.device_identifier not in device.identifiers:
            return False
        registry = entity_registry.async_get(self.hass)
        try:
            return all(_registered_source(registry, source.spec, self.binding.device_id) == source
                       for source in self.binding.sources)
        except ValueError:
            return False

    def _record(self, source, state, now, report_stamp=None):
        if self.closed:
            return
        if self.issue:
            self.dropped += 1
            return
        if not self._valid_binding():
            self._fail("precision_binding_changed", rejected=1)
            return
        spec = source.spec
        channel = spec.channel
        try:
            if state is None or state.attributes.get("restored") or state.attributes.get("assumed_state"):
                raise ValueError("unqualified_state")
            reported = report_stamp or state.last_reported
            if not state.last_updated <= reported <= now:
                raise ValueError("invalid_ha_report_time")
            stamp = state.attributes.get(spec.measurement_time_attribute)
            if not isinstance(stamp, (str, datetime)):
                raise ValueError("missing_physical_timestamp")
            measured = datetime.fromisoformat(stamp) if isinstance(stamp, str) else stamp
            if measured.utcoffset() is None or measured > reported:
                raise ValueError("invalid_physical_timestamp")
            epoch = self.power_epoch if channel == "power" else state.attributes.get(spec.counter_epoch_attribute)
            if not isinstance(epoch, str) or not 0 < len(epoch) <= 128:
                raise ValueError("missing_counter_epoch")
            unit = _UNITS[channel].get(state.attributes.get("unit_of_measurement"))
            value = None
            if unit is not None and state.state not in ("unknown", "unavailable"):
                decimal = Decimal(state.state)
                if (not decimal.is_finite() or decimal.adjusted() > 15
                        or decimal.as_tuple().exponent < -12):
                    raise ValueError("invalid_numeric_state")
                value = Fraction(decimal) * unit
            wraps = state.attributes.get(spec.wrap_count_attribute) if spec.modulus_wh is not None else None
            observation = Observation(self.binding.meter, source.identity, epoch, channel, measured, reported,
                                      now, value, error_wh=spec.error_wh, wrap_count=wraps)
        except (InvalidOperation, ValueError, TypeError, OverflowError, ZeroDivisionError):
            self.channel_times.pop(channel, None)
            self._refresh_freshness(now)
            if channel == "power":
                self.power_epoch = uuid4().hex
            return
        if value is None:
            self.channel_times.pop(channel, None)
        elif channel not in self.channel_times or measured >= self.channel_times[channel][0]:
            self.channel_times[channel] = (measured, reported)
        self._refresh_freshness(now)
        if observation.evidence == self.last_evidence.get(channel):
            return
        if len(self.pending) + self.inflight >= self.queue_limit:
            self._fail("precision_queue_overflow", rejected=1)
            return
        self.last_evidence[channel] = observation.evidence
        self.pending.append(observation)

    def _fail(self, issue, *, rejected=0):
        first_issue = self.issue is None
        self.issue = self.issue or issue
        self.dropped += len(self.pending) + rejected
        self.pending.clear()
        if first_issue and self.planning_entries:
            publish_planning_evidence(self.hass, entry_ids=self.planning_entries)

    @callback
    def _refresh_freshness(self, now):
        stale = []
        for source in self.binding.sources:
            channel = source.spec.channel
            times = self.channel_times.get(channel)
            if times is None or any(not timedelta(0) <= now - stamp <= FRESHNESS for stamp in times):
                stale.append(channel)
        previous = self.stale_channels
        self.stale_channels = tuple(stale)
        if self.planning_entries and {"power", "import"} & (set(previous) ^ set(stale)):
            publish_planning_evidence(self.hass, entry_ids=self.planning_entries)

    @callback
    def view(self):
        now = self.clock()
        issue = self.issue
        if self.checkpoint and now - self.checkpoint.snapshot.as_of >= CHECKPOINT_DEADLINE:
            issue = issue or "precision_checkpoint_overdue"
        return CaptureView(
            self.checkpoint.generation if self.checkpoint else None,
            self.checkpoint.snapshot if self.checkpoint and not issue else None,
            self.stale_channels, issue, self.dropped,
        )

    @callback
    def _tick(self, _):
        now = self.clock()
        self._refresh_freshness(now)
        if not self.closed and not self.issue and not self._valid_binding():
            self._fail("precision_binding_changed")
        if (self.checkpoint is None or now - self.checkpoint.snapshot.as_of >= CHECKPOINT_INTERVAL
                or quarter_start(now) != quarter_start(self.checkpoint.snapshot.as_of)):
            self._schedule()

    @callback
    def _boundary(self, _):
        self._schedule()

    @callback
    def _schedule(self):
        if not self.closed and not self.issue and (self.job is None or self.job.done()):
            self.job = self.hass.async_create_task(self._flush(), "Flux precision checkpoint")

    async def _flush(self):
        batch, self.pending = tuple(self.pending), []
        self.inflight = len(batch)
        moduli = {(source.spec.channel, source.identity): source.spec.modulus_wh
                  for source in self.binding.sources if source.spec.modulus_wh is not None}
        # The task is owned independently of setup/unload and shielded by its waiters.
        try:
            self.checkpoint, self.planning_history = await self.hass.async_add_executor_job(
                _save if self.ownership_store is None else partial(_save, ownership_store=self.ownership_store),
                self.store, self.binding, batch, self.clock(), moduli,
                self.hass.config.time_zone if self.planning_entries else None, self.planning_history,
            )
        except PrecisionStorageError as exc:
            self._fail(str(exc), rejected=len(batch))
        finally:
            self.inflight = 0
        if self.planning_entries:
            publish_planning_evidence(self.hass, entry_ids=self.planning_entries)

    async def flush(self):
        self._schedule()
        if self.job is not None:
            await asyncio.shield(self.job)

    async def write_store(self, entry_id, method, *args):
        async with self.write_lock:
            if self.closed or (entry_id is not None and entry_id not in self.entries):
                raise PrecisionStorageError("precision_writer_detached")
            if self.ownership_store is not None:
                method = partial(method, ownership_store=self.ownership_store)
            return await _settle(self.hass.async_add_executor_job(method, *args))

    async def close(self):
        self.closed = True
        async with self.write_lock:
            pass
        for unsubscribe in self.unsubscribers:
            unsubscribe()
        self.unsubscribers = ()
        if self.job is not None:
            await asyncio.shield(self.job)
        if self.issue is None:
            self.job = self.hass.async_create_task(self._flush(), "Flux precision unload checkpoint")
            await asyncio.shield(self.job)


def _save(store, binding, observations, now, moduli, zone, planning_history, *, ownership_store=None):
    try:
        store.path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PrecisionStorageError("precision_storage_directory") from exc
    commit = store.commit if ownership_store is None else partial(store.commit, ownership_store=ownership_store)
    checkpoint = commit(binding.meter, binding.persisted(), observations, now, counter_moduli=moduli,
                        track_import_prefix=zone is not None)
    if zone is None:
        return checkpoint, None
    try:
        history = load_planning_history(store, binding.meter, checkpoint, now, zone, planning_history)
    except (PrecisionStorageError, ValueError, TypeError, KeyError, OverflowError):
        history = None
    return checkpoint, history


async def _settle(operation):
    task = asyncio.ensure_future(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        completion = asyncio.gather(task, return_exceptions=True)
        while not completion.done():
            try:
                await asyncio.shield(completion)
            except asyncio.CancelledError:
                continue
        raise


class PrecisionCapture:
    """HA-instance owner registry shared by opt-in displays and test harnesses."""

    def __init__(self, hass, database, entries, clock, queue_limit, *, managed_stores=None):
        self.hass = hass
        self.store = PrecisionStore(database) if managed_stores is None else managed_stores.precision
        self.ownership_store = None if managed_stores is None else managed_stores.store_id
        self.configs = dict(entries)
        self.clock = clock
        self.queue_limit = queue_limit
        self.lock = asyncio.Lock()
        self.owners = {}
        self.entries = {}
        self.errors = {}
        self.display_configs = set()
        self.migration_errors = {}
        self.cost_errors = {}
        self.stopped = False
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._stop)

    async def attach(self, entry_id, *, planning=False, verified_binding=None):
        async with self.lock:
            config = self.configs.get(entry_id)
            if config is None or self.stopped or entry_id in self.entries:
                return
            try:
                binding = _binding(self.hass, config)
                if self.ownership_store is not None and binding != verified_binding:
                    raise ValueError("precision_ownership_unverified")
                owner = self.owners.get(binding.meter)
                if owner is not None and owner.binding != binding:
                    raise ValueError("precision_meter_already_bound")
                if owner is None:
                    if len(self.owners) >= MAX_METERS:
                        raise ValueError("precision_meter_limit")
                    owner = _Owner(self.hass, self.store, binding, self.clock, self.queue_limit,
                                   ownership_store=self.ownership_store)
                    self.owners[binding.meter] = owner
                    owner.start()
            except ValueError as exc:
                self.errors[entry_id] = str(exc)
                return
            self.errors.pop(entry_id, None)
            owner.entries.add(entry_id)
            if planning:
                owner.planning_entries.add(entry_id)
            self.entries[entry_id] = owner
            if planning:
                publish_planning_evidence(self.hass, entry_ids=(entry_id,))
            if (owner.checkpoint is None or (planning and owner.planning_history is None)) and owner.issue is None:
                try:
                    await owner.flush()
                except asyncio.CancelledError:
                    self.entries.pop(entry_id)
                    owner.entries.remove(entry_id)
                    owner.planning_entries.discard(entry_id)
                    if planning:
                        publish_planning_evidence(self.hass, entry_ids=(entry_id,))
                    if not owner.entries:
                        try:
                            await _settle(owner.close())
                        finally:
                            self.owners.pop(binding.meter, None)
                    raise

    async def detach(self, entry_id):
        async with self.lock:
            self.errors.pop(entry_id, None)
            self.migration_errors.pop(entry_id, None)
            self.cost_errors.pop(entry_id, None)
            if entry_id in self.display_configs:
                self.configs.pop(entry_id, None)
                self.display_configs.remove(entry_id)
            owner = self.entries.pop(entry_id, None)
            if owner is None:
                return
            owner.cost_cache.pop(entry_id, None)
            owner.entries.remove(entry_id)
            was_planning = entry_id in owner.planning_entries
            owner.planning_entries.discard(entry_id)
            if was_planning:
                publish_planning_evidence(self.hass, entry_ids=(entry_id,))
            async with owner.write_lock:
                pass
            if not owner.entries:
                try:
                    await _settle(owner.close())
                finally:
                    self.owners.pop(owner.binding.meter, None)

    async def _stop(self, _):
        self.stopped = True
        async with self.lock:
            try:
                await _settle(asyncio.gather(*(owner.close() for owner in self.owners.values())))
            finally:
                self.entries.clear()
                self.owners.clear()

    @callback
    def view(self, entry_id):
        owner = self.entries.get(entry_id)
        if owner is not None:
            return owner.view()
        return CaptureView(issue=self.errors.get(entry_id, "precision_capture_inactive"))


@callback
def install_isolated_capture(hass, database: Path, entries, *, clock=dt_util.utcnow, queue_limit=MAX_PENDING):
    """Enable only in an explicitly prepared isolated test HA instance."""
    if CAPTURE_KEY in hass.data or not 0 < queue_limit <= MAX_PENDING:
        raise ValueError("invalid isolated capture installation")
    capture = PrecisionCapture(hass, Path(database), entries, clock, queue_limit)
    hass.data[CAPTURE_KEY] = capture
    return capture
