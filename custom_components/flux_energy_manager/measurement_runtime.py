"""Explicit, disabled-by-default HA attachment for isolated qualification."""

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .measurement_adapters import HAReading
from .measurement_contract import SourceBinding
from .measurement_coordinator import SourceConfig
from .measurement_pipeline import MeasurementPipeline, PipelineIssue, PipelineView, SourceReport
from .measurement_quarter import QuarterSeries


@dataclass(frozen=True, slots=True)
class RuntimeDiagnostics:
    peak_buffered: int
    queued_reports: int
    dropped_reports: int
    batches: int
    failure: str | None
    shutdown_loss: PipelineIssue | None
    shutdown_losses: tuple[PipelineIssue, ...]
    terminal_issues: tuple[PipelineIssue, ...]


class MeasurementRuntime:
    """Async owner for transport; one executor batch at a time owns the pipeline."""

    def __init__(self, pipeline: MeasurementPipeline | None,
                 executor: Callable[..., Awaitable[Any]] = asyncio.to_thread, *,
                 capacity: int = 256, batch_size: int = 32):
        if (type(capacity) is not int or type(batch_size) is not int
                or not 1 <= batch_size <= capacity):
            raise ValueError("invalid ingress capacity or batch size")
        self._pipeline, self._executor = pipeline, executor
        self._capacity, self._batch_size = capacity, batch_size
        self._buffer: deque[SourceReport] = deque()
        self._overflow: PipelineIssue | None = None
        self._shutdown_losses: tuple[PipelineIssue, ...] = ()
        self._uncertain_marker: PipelineIssue | None = None
        self._terminal_issues: tuple[PipelineIssue, ...] = ()
        self._peak = self._dropped = self._batches = 0
        self._failure: str | None = None
        self._view: PipelineView | None = None
        self._wake = asyncio.Event()
        self._tick_pending = False
        self._active = False
        self._worker: asyncio.Task | None = None
        self._initialization: asyncio.Future | None = None
        self._closing: asyncio.Task | None = None
        self._unsubscribe: list[Callable[[], None]] = []

    async def start(self, *, register: Callable[[], None] | None = None,
                    factory: Callable[[], MeasurementPipeline] | None = None) -> None:
        if self._worker is not None or self._closing is not None or self._active:
            raise RuntimeError("runtime can only be started once")
        if (factory is None) == (self._pipeline is None):
            raise ValueError("exactly one pipeline or factory required")
        self._active = True
        try:
            if register is not None:
                register()
            self._initialization = asyncio.ensure_future(self._executor(self._initialize, factory))
            pipeline, initial = await asyncio.shield(self._initialization)
            if self._active:
                self._pipeline = pipeline
                if self._overflow is None:
                    self._view = initial
                self._worker = asyncio.create_task(self._run())
        except BaseException:
            await self.close()
            raise

    def _initialize(self, factory):
        pipeline = self._pipeline if factory is None else factory()
        try:
            return pipeline, pipeline.read()
        except BaseException:
            if factory is not None:
                pipeline.close()
            raise

    def add_unsubscribe(self, unsubscribe: Callable[[], None]) -> None:
        self._unsubscribe.append(unsubscribe)

    def offer(self, report: SourceReport) -> bool:
        """Event-loop only. Saturation records the whole discarded batch."""
        if not self._active:
            return False
        if self._overflow is not None:
            issue = self._overflow
            self._overflow = PipelineIssue(issue.code, min(issue.start, report.received_at),
                                           max(issue.end, report.received_at), issue.count + 1)
            self._dropped += 1
            return False
        if len(self._buffer) >= self._capacity:
            self._overflow = self._discard_buffer("input_overflow", extra=report.received_at)
            self._view = None
            self._tick_pending = True
            self._wake.set()
            return False
        self._buffer.append(report)
        self._peak = max(self._peak, len(self._buffer))
        self._wake.set()
        return True

    def tick(self) -> None:
        if self._active:
            self._tick_pending = True
            self._wake.set()

    def read(self) -> PipelineView | None:
        return self._view

    def diagnostics(self) -> RuntimeDiagnostics:
        losses = self._shutdown_losses
        envelope = None
        if len(losses) == 1:
            envelope = losses[0]
        elif losses:
            envelope = PipelineIssue("shutdown_input_loss", min(loss.start for loss in losses),
                                     max(loss.end for loss in losses), sum(loss.count for loss in losses))
        return RuntimeDiagnostics(self._peak, len(self._buffer), self._dropped, self._batches,
                                  self._failure, envelope, losses, self._terminal_issues)

    def _discard_buffer(self, code: str, *, extra: datetime | None = None) -> PipelineIssue | None:
        stamps = [item.received_at for item in self._buffer]
        if extra is not None:
            stamps.append(extra)
        if not stamps:
            return None
        self._buffer.clear()
        self._dropped += len(stamps)
        return PipelineIssue(code, min(stamps), max(stamps), len(stamps))

    def _retain_losses(self, *losses: PipelineIssue | None) -> None:
        self._shutdown_losses += tuple(loss for loss in losses if loss is not None)

    def _detach(self) -> None:
        while self._unsubscribe:
            unsubscribe = self._unsubscribe.pop()
            try:
                unsubscribe()
            except Exception:
                self._failure = self._failure or "unsubscribe_failed"

    async def _run(self) -> None:
        while self._active:
            await self._wake.wait()
            if not self._active:
                return
            self._wake.clear()
            loss, self._overflow = self._overflow, None
            # A loss marker is a separate executor item. Its recovery must
            # finish before the following reports leave the ingress buffer.
            count = 0 if loss is not None else min(self._batch_size, len(self._buffer))
            batch = tuple(self._buffer.popleft() for _ in range(count))
            # Publish the processed prefix even under sustained load. The
            # remaining ingress count is available separately as lag.
            publish = self._tick_pending
            if publish:
                self._tick_pending = False
            if self._buffer:
                self._wake.set()
            try:
                result = await self._executor(self._process, batch, loss, publish)
                self._batches += 1
            except Exception:
                self._failure = "worker_failed"
                # The committed prefix of a failed executor batch is uncertain.
                # Report its full span rather than treating it as delivered.
                self._active = False
                self._view = None
                stamps = [item.received_at for item in batch]
                uncertain = PipelineIssue("worker_failed", min(stamps), max(stamps), len(stamps)) if stamps else None
                self._dropped += len(batch)
                self._uncertain_marker = loss
                self._retain_losses(uncertain, loss, self._overflow, self._discard_buffer("worker_discarded"))
                self._overflow = None
                self._detach()
                return
            if self._active and self._overflow is None and result is not None:
                self._view = result

    def _process(self, batch: tuple[SourceReport, ...], loss: PipelineIssue | None, publish: bool):
        if loss is not None:
            self._pipeline.note_loss(loss.start, loss.end, loss.count, code=loss.code)
        for report in batch:
            self._pipeline.ingest_ha(report)
        if publish:
            self._pipeline.advance()
            return self._pipeline.read()
        return None

    async def close(self) -> None:
        if self._closing is None:
            self._active = False
            self._view = None
            self._detach()
            self._retain_losses(self._overflow, self._discard_buffer("shutdown_discarded"))
            self._overflow = None
            self._wake.set()
            self._closing = asyncio.create_task(self._finish())
        await asyncio.shield(self._closing)

    async def _finish(self) -> None:
        try:
            if self._initialization is not None:
                try:
                    self._pipeline, _ = await self._initialization
                except Exception:
                    pass  # start() reports the original error.
            if self._worker is not None:
                await self._worker
            if self._pipeline is not None:
                self._terminal_issues = await self._executor(self._close_pipeline)
        finally:
            self._pipeline = None
            self._worker = None
            self._initialization = None

    def _close_pipeline(self) -> tuple[PipelineIssue, ...]:
        try:
            for loss in sorted(self._shutdown_losses, key=lambda entry: entry.start):
                # A failed executor may have run none or all of the marker.
                # Reapply invalidation before closing, without another count.
                self._pipeline.note_loss(loss.start, loss.end, loss.count, code=loss.code,
                                         record=loss is not self._uncertain_marker)
        finally:
            terminal = self._pipeline.close()
        return terminal


async def async_attach(hass, sources: Mapping[str, SourceConfig], series: tuple[QuarterSeries, ...], *,
                       zone: ZoneInfo, enabled: bool = False, tick_interval: timedelta = timedelta(seconds=30),
                       verify_relationship: Callable[[SourceBinding, SourceBinding], bool] | None = None,
                       capacity: int = 256, batch_size: int = 32,
                       correction_window: timedelta = timedelta(hours=1), window_slots: int = 96,
                       history_capacity: int | None = None,
                       clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                       ) -> MeasurementRuntime | None:
    """Entry point for isolated HA tests. Production setup does not call it."""
    if not enabled:
        return None
    if tick_interval <= timedelta(0) or not sources or any(
        not isinstance(entity, str) or not entity.strip() for entity in sources
    ):
        raise ValueError("explicit entity mapping and positive tick required")
    bindings = dict(sources)
    capture_start = clock()
    from homeassistant.core import callback
    from homeassistant.helpers.event import (
        async_track_state_change_event, async_track_state_report_event, async_track_time_interval,
    )

    def build():
        return MeasurementPipeline(bindings.values(), series, zone=zone, clock=clock,
                                   verify_relationship=verify_relationship, correction_window=correction_window,
                                   window_slots=window_slots, history_capacity=history_capacity,
                                   capture_start=capture_start)

    runtime = MeasurementRuntime(None, hass.async_add_executor_job, capacity=capacity, batch_size=batch_size)

    @callback
    def on_report(event):
        source = bindings.get(event.data.get("entity_id"))
        if source is None:
            return
        received = clock()
        state = event.data.get("new_state")
        reading = None
        if state is not None:
            attrs = state.attributes
            reading = HAReading(
                state.state, attrs.get("unit_of_measurement"),
                event.data.get("last_reported", state.last_reported), state.last_updated, state.last_changed,
                attrs.get("device_class"), attrs.get("state_class"),
                bool(attrs.get("restored")), bool(attrs.get("assumed_state")),
            )
        runtime.offer(SourceReport(source, reading, received))

    @callback
    def on_tick(_):
        runtime.tick()

    def register():
        entities = tuple(bindings)
        runtime.add_unsubscribe(async_track_state_change_event(hass, entities, on_report))
        runtime.add_unsubscribe(async_track_state_report_event(hass, entities, on_report))
        runtime.add_unsubscribe(async_track_time_interval(hass, on_tick, tick_interval))

    await runtime.start(register=register, factory=build)
    return runtime
