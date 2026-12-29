"""Entry-local lifecycle and publication for the read-only planning view."""

from asyncio import CancelledError, Event as AsyncEvent, shield
from dataclasses import dataclass
from collections.abc import Callable
from datetime import datetime, timedelta
from logging import getLogger
from threading import Event
from uuid import uuid4

from .optimization import PlanningCancelled

KEY = "flux_planning_coordinators"
_LOGGER = getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Publication:
    revision: str
    calculated_at: datetime
    valid_until: datetime | None
    status: str
    views: object = None
    still_current: Callable[[datetime], bool] | None = None


class PlanningCoordinator:
    """Use HA for polling and refresh batching; own the calculation and its fence."""

    def __init__(self, hass, entry, source, now):
        from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

        self.hass = hass
        self.entry = entry
        self.source = source
        self.now = now
        self.lifecycle = uuid4().hex
        self.generation = 0
        self.fence = 0
        self.publication = None
        self.listeners = 0
        self.unsubscribe = None
        self.expiry = None
        self.worker = None
        self.worker_current = None
        self.update_done = None
        self.refresh = None
        self.refresh_pending = False
        self.cancel = None
        self.paused = False
        self.ha = DataUpdateCoordinator(
            hass, _LOGGER, config_entry=entry,
            name="Flux display planning",
            update_interval=timedelta(seconds=15),
            update_method=self._update,
        )

    def subscribe(self, publish):
        remove = self.ha.async_add_listener(publish)
        self.listeners += 1
        if self.listeners == 1 and not self.paused:
            self._start()

        def unsubscribe():
            remove()
            self.listeners -= 1
            if not self.listeners:
                self._disconnect("initializing")

        return unsubscribe

    def _start(self):
        self.unsubscribe = self.source._watch_plan(self.invalidate)
        self._request()

    def _request(self):
        if self.paused or not self.listeners:
            return
        if self.refresh is not None:
            self.refresh_pending = True
        else:
            self.refresh = self.hass.async_create_task(self._refresh())

    async def _refresh(self):
        try:
            while not self.paused and self.listeners:
                self.refresh_pending = False
                await self.ha.async_request_refresh()
                if not self.refresh_pending:
                    break
        finally:
            self.refresh_pending = False
            self.refresh = None

    def _new(self, status, *, captured=None, deadline=None, views=None, still_current=None):
        self.generation += 1
        return Publication(f"{self.lifecycle}:{self.generation}",
                           captured or self.now(), deadline, status, views, still_current)

    def current(self):
        view = self.publication
        if view is not None and view.views is not None and (
            self.entry.options != self.source._flux_options
            or view.still_current is not None and not view.still_current(self.now())
        ):
            self.invalidate("planning_inputs_changed", refresh=False)
            view = self.publication
        if view is not None and view.valid_until is not None and self.now() >= view.valid_until:
            self.invalidate("planning_expired", refresh=False)
        return self.publication

    def inputs_changed(self, now):
        """Check evidence against the plans in use, independent of event history."""
        publication = self.publication
        return (
            publication is not None and publication.still_current is not None
            and not publication.still_current(now)
        ) or (
            self.worker_current is not None and not self.cancel.is_set()
            and not self.worker_current(now)
        )

    def _clear_timer(self):
        if self.expiry is not None:
            self.expiry.cancel()
            self.expiry = None

    def invalidate(self, status="planning_inputs_changed", *, refresh=True, notify=True):
        self.fence += 1
        self._clear_timer()
        if self.cancel is not None:
            self.cancel.set()
        self.publication = self._new(status)
        if notify:
            self.ha.async_update_listeners()
        if refresh and not self.entry.pref_disable_polling:
            self._request()

    def _expired(self, revision):
        if self.publication is not None and self.publication.revision == revision:
            self.invalidate("planning_expired", refresh=False)

    def _disconnect(self, status):
        if self.unsubscribe is not None:
            self.unsubscribe()
            self.unsubscribe = None
        self.invalidate(status, refresh=False)

    async def pause(self):
        self.paused = True
        self._disconnect("initializing")
        if self.update_done is not None:
            await self.update_done.wait()
        if self.refresh is not None:
            await shield(self.refresh)

    def resume(self):
        self.lifecycle = uuid4().hex
        self.generation = 0
        self.publication = None
        self.paused = False
        if self.listeners:
            self._start()

    async def close(self):
        await self.pause()
        await self.ha.async_shutdown()

    async def _update(self):
        if (self.paused or not self.listeners or self.update_done is not None
                or self.entry.options != self.source._flux_options):
            return self.publication
        self.update_done = AsyncEvent()
        fence = self.fence
        try:
            capture = await self.source._capture_display()
            if fence != self.fence:
                return self.publication
            if capture is None:
                self.invalidate("history_authority_unavailable", refresh=False, notify=False)
                return self.publication
            captured, deadline, calculation, project, still_current = capture
            self.cancel = Event()
            self.worker_current = still_current
            self.worker = self.hass.async_add_executor_job(calculation, self.cancel)
            try:
                result = await shield(self.worker)
            except CancelledError as cancelled:
                self.cancel.set()
                while not self.worker.done():
                    try:
                        await shield(self.worker)
                    except CancelledError:
                        continue
                    except Exception:
                        break
                if not self.worker.cancelled():
                    self.worker.exception()
                raise cancelled
            if (fence != self.fence or self.paused or not self.listeners
                    or self.entry.options != self.source._flux_options):
                return self.publication
            if not still_current(self.now()):
                self.invalidate("planning_inputs_changed", refresh=False, notify=False)
                return self.publication
            if deadline is not None and self.now() >= deadline:
                self.invalidate("planning_expired", refresh=False, notify=False)
                return self.publication
            views = project(result)
            if fence != self.fence or self.paused or not self.listeners or self.entry.options != self.source._flux_options:
                return self.publication
            if not still_current(self.now()):
                self.invalidate("planning_inputs_changed", refresh=False, notify=False)
                return self.publication
            if deadline is not None and self.now() >= deadline:
                self.invalidate("planning_expired", refresh=False, notify=False)
                return self.publication
            self._clear_timer()
            self.publication = self._new("ready", captured=captured, deadline=deadline, views=views,
                                         still_current=still_current)
            if deadline is not None:
                self.expiry = self.hass.loop.call_later(
                    max(0, (deadline - self.now()).total_seconds()), self._expired,
                    self.publication.revision,
                )
        except PlanningCancelled:
            pass
        except Exception:
            _LOGGER.exception("Flux display planning failed")
            if fence == self.fence:
                self.invalidate("planning_error", refresh=False, notify=False)
        finally:
            self.worker = None
            self.worker_current = None
            self.cancel = None
            self.update_done.set()
            self.update_done = None
        return self.publication
