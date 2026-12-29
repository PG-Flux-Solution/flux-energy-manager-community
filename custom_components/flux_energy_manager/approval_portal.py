"""Opt-in, authenticated HA simulation and the mobile navigation entry point."""
import asyncio
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from secrets import token_urlsafe
from time import monotonic
from uuid import UUID, uuid4

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.helpers import entity_registry
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .approval_capabilities import inspect_idle
from .approval_journal import JournalError, SQLiteDispatchJournal
from .approvals import (
    Action, ApprovalError, ApprovalMachine, FeedbackRequirement,
    Recommendation, StartWindow, State, Target, UserBinding,
)
from .approval_planning import capture_advice, revision
from .device_measurements import switch_binding
from .mobile_notification_policy import OPTION as MOBILE_OPTION
from .history_lifecycle import RUNTIME_KEY
from .identity_models import CatalogError
from .precision_planning import publish_planning_evidence, reservation_state


KEY = "flux_approval_owner"
PANEL = "flux-approval"
MAX_REQUESTS = 32
MAX_IDENTIFIER_LENGTH = 128


class _NoDispatchReservations:
    def acquire(self, *_):
        return False

    def release(self, *_):
        raise RuntimeError("simulation_never_reserves")


def companion_payload(operation_id):
    """Construct a URI notification for an external, separately authorized sender."""
    if not isinstance(operation_id, UUID):
        raise ValueError("invalid_operation_id")
    uri = f"/{PANEL}?request={operation_id}"
    return {
        "message": "Flux · Simulation",
        "data": {"url": uri, "clickAction": uri,
                 "actions": [{"action": "URI", "title": "Flux", "uri": uri}]},
    }


class ApprovalOwner:
    def __init__(self, journal, clock, budget):
        self.clock = clock
        self.budget = budget
        self.advice = {}
        self.blockers = {}
        self.machine = ApprovalMachine(journal, _NoDispatchReservations(), clock)
        journal.prune_terminal(clock())
        self.entries = {}
        self.history_leases = {}
        self.items = {}
        self.views = {}
        self.inspections = {}
        self.fenced = True
        self.fence_checked_at = None
        self.unsubscribe_prune = None
        self.journal = journal
        self.mobile = None

    def prune(self):
        self.journal.prune_terminal(self.clock())

    async def refresh_fences(self, hass):
        previous = reservation_state(hass, self.clock())
        self.fenced = True
        self.fence_checked_at = None
        checked_at = self.clock()
        try:
            fences, held = await hass.async_add_executor_job(self.journal.fence_snapshot, checked_at)
            self.fenced = bool(fences) or held
            self.fence_checked_at = checked_at
        finally:
            if reservation_state(hass, self.clock()) != previous:
                publish_planning_evidence(hass, reservation=True)
        return fences

    async def inspect_fence(self, hass, connection, user_id, operation_id, *, resolve):
        fences = await self.refresh_fences(hass)
        _require_active_admin(hass, connection, user_id)
        now = self.clock()
        stamp = monotonic()
        for key, value in tuple(self.inspections.items()):
            if value[3] <= stamp or (KEY, key) not in value[0].subscriptions:
                self._discard_inspection(key)
        expected = fences.get(operation_id)
        previous = self.inspections.get(operation_id)
        if resolve:
            if previous is None or previous[0] is not connection or previous[1:3] != (user_id, expected):
                raise ApprovalError("inspection_required")
            self._discard_inspection(operation_id)
        elif previous is not None and previous[0] is not connection:
            raise ApprovalError("inspection_in_progress")
        evidence = inspect_idle(hass, self.entries, expected, now) if expected else None
        if evidence is None:
            return {"eligible": False}
        observed, entity = evidence
        if observed <= datetime.fromisoformat(expected[4]):
            return {"eligible": False}
        if not resolve:
            if previous is None and len(self.inspections) >= MAX_REQUESTS:
                raise ApprovalError("request_limit")
            self._discard_inspection(operation_id)
            connection.subscriptions[(KEY, operation_id)] = lambda: None
            self.inspections[operation_id] = (connection, user_id, expected, stamp + 15)
            return {"eligible": True, "target": entity}
        try:
            await _owned_job(hass, partial(
                self.journal.resolve_bound_idle, operation_id, expected, observed_at=observed, at=now,
            ))
        finally:
            # Never retain approvals that predate an attempted reconciliation.
            for item in tuple(self.items.values()):
                self._discard(item)
        return {"resolved": True}

    def _discard_inspection(self, operation_id):
        previous = self.inspections.pop(operation_id, None)
        if previous:
            previous[0].subscriptions.pop((KEY, operation_id), None)

    def _clear_inspections(self):
        for operation_id in tuple(self.inspections):
            self._discard_inspection(operation_id)

    def _discard(self, item):
        self.machine.forget_simulation(item.id)
        self.items.pop(item.id, None)
        self.advice.pop(item.id, None)
        self.blockers.pop(item.id, None)
        self.views.pop(item.id, None)

    def remove_entry(self, entry_id):
        self.entries.pop(entry_id, None)
        self.history_leases.pop(entry_id, None)
        if self.mobile is not None:
            self.mobile.remove(entry_id)
        self._clear_inspections()
        for item in tuple(self.items.values()):
            if item.entry_id == entry_id:
                self._discard(item)

    def close(self):
        if self.mobile is not None:
            self.mobile.close()
        self.machine.close()
        self.entries.clear()
        self.history_leases.clear()
        self.items.clear()
        self.advice.clear()
        self.blockers.clear()
        self.views.clear()
        self._clear_inspections()

    async def verify_entry(self, hass, entry_id):
        entry = self.entries.get(entry_id)
        if (entry is None or hass.config_entries.async_get_entry(entry_id) is not entry
                or entry.state is not ConfigEntryState.LOADED):
            raise ApprovalError("not_available")
        runtime = hass.data.get(RUNTIME_KEY)
        if runtime is not None:
            try:
                await runtime.verify_safety_lease(entry_id, self.history_leases.get(entry_id))
            except (CatalogError, OSError):
                raise ApprovalError("not_available") from None

    @staticmethod
    def profiles(hass, entries):
        registry = entity_registry.async_get(hass)
        for entry in entries:
            if entry.state is not ConfigEntryState.LOADED or not entry.options.get("approval_simulation"):
                continue
            for profile in entry.options.get("devices", []):
                connection = profile.get("connection")
                if (
                    isinstance(connection, dict)
                    and connection.get("source") == "ha_entity"
                    and connection.get("control_mode") == "read_only"
                    and switch_binding(connection, registry.async_get)
                ):
                    yield entry, profile, connection

    def create(self, hass, user_id, entry_id, profile_id, *, expected=None):
        self.machine.expire()
        now = self.clock()
        for item in tuple(self.items.values()):
            if now >= item.expires_at + timedelta(minutes=5):
                self._discard(item)
        if len(self.items) >= MAX_REQUESTS:
            raise ApprovalError("request_limit")
        selected = next(((entry, profile, conf) for entry, profile, conf in self.profiles(hass, self.entries.values())
                         if (entry.entry_id, profile["id"]) == (entry_id, profile_id)), None)
        if selected is None:
            raise ApprovalError("not_available")
        entry, profile, conf = selected
        if self.fenced:
            raise ApprovalError("journal_fence")
        if expected is None:
            advice = capture_advice(hass, entry, profile, conf, now)
        else:
            advice = capture_advice(hass, entry, profile, conf, now, predecessor=expected.precision_anchor)
            if not expected.matches(advice):
                raise ApprovalError("plan_changed")
        # Future proposals are informational. They cannot be confirmed even
        # if this particular view remains open until its scheduled start.
        future = advice.start > now or (expected is not None and expected.start > expected.observed_at)
        close = advice.start + timedelta(seconds=60) if future else advice.expires
        item = Recommendation(
            uuid4(), entry_id, profile_id,
            Target(advice.target_id, advice.meter_id, conf["control_entity"]),
            Action.SWITCH_ON, user_id, revision(profile), revision(conf), advice.fingerprint,
            StartWindow(advice.start, close), advice.expires,
            FeedbackRequirement(conf["feedback_sensor"], "on", timedelta(seconds=15)),
        )
        self.machine.recommend(item)
        self.items[item.id] = item
        self.advice[item.id] = (advice, future)
        return {"operation_id": str(item.id), "notification": companion_payload(item.id)}

    def _recheck(self, hass, entry, profile, item):
        now = self.clock()
        if self.fenced:
            raise ApprovalError("journal_fence")
        if (profile is None or revision(profile) != item.profile_revision
                or revision(profile.get("connection")) != item.capability_revision):
            raise ApprovalError("profile_changed")
        original, future = self.advice[item.id]
        if future:
            raise ApprovalError("future_start")
        if self.budget.get("until", now) > now:
            raise ApprovalError("shared_budget_reserved")
        current = capture_advice(hass, entry, profile, profile["connection"], now,
                                 predecessor=original.precision_anchor)
        if not original.matches(current) or current.start != now:
            raise ApprovalError("plan_changed")
        return max(current.finish, original.finish)

    def detail(self, hass, operation_id, connection, user_id, decision=None):
        self.machine.expire()
        item = self.items.get(operation_id)
        entry = self.entries.get(item.entry_id) if item is not None else None
        if (entry is None or entry.state is not ConfigEntryState.LOADED
                or not entry.options.get("approval_simulation")
                or item.authorized_user_id != user_id):
            raise ApprovalError("not_available")
        profile = next((p for p in entry.options.get("devices", []) if p["id"] == item.profile_id), None)
        status = self.machine.state(operation_id)
        advice, future = self.advice[operation_id]
        blocker = self.blockers.get(operation_id)
        if future and status == State.RECOMMENDED:
            blocker = "future_start"
        session = self.views.get(operation_id)
        if decision is None and status == State.RECOMMENDED and session is None:
            session = self.views[operation_id] = (connection, UserBinding(user_id, token_urlsafe(32)))
        if decision is not None:
            if session is None or session[0] is not connection:
                raise ApprovalError("session_mismatch")
            if status != State.RECOMMENDED:
                raise ApprovalError("invalid_transition")
            binding = session[1]
            until = None
            if decision:
                try:
                    until = self._recheck(hass, entry, profile, item)
                except ApprovalError as exc:
                    blocker = self.blockers[operation_id] = exc.args[0]
                    self.machine.supersede(operation_id)
            if blocker is None or not decision:
                token = self.machine.open_simulation(operation_id, binding)
                self.machine.finish_simulation(operation_id, binding, token, accepted=decision)
                if until is not None:
                    self.budget["until"] = until
                    publish_planning_evidence(hass, reservation=True)
            status = self.machine.state(operation_id)
            self.views.pop(operation_id, None)
        return {
            "operation_id": str(item.id), "target": item.target.entity_id, "action": item.action,
            "start": item.window.opens_at.isoformat(), "end": item.window.closes_at.isoformat(),
            "expires": item.expires_at.isoformat(), "status": status, "simulation": True,
            "source": "heuristic", "grid_kwh": advice.grid_kwh, "pv_kwh": advice.pv_kwh,
            "run_end": advice.finish.isoformat(), "blocker": blocker,
            "can_confirm": status == State.RECOMMENDED and blocker is None,
            "can_decide": status == State.RECOMMENDED and session is not None and session[0] is connection,
        }


async def _owned_job(hass, fn):
    """Hold ownership until a started SQLite mutation has settled."""
    job = asyncio.ensure_future(hass.async_add_executor_job(fn))
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        completion = asyncio.gather(job, return_exceptions=True)
        while not completion.done():
            try:
                await asyncio.shield(completion)
            except asyncio.CancelledError:
                continue
        raise


def _authorized(hass, connection):
    refresh_id = connection.refresh_token_id
    credential = hass.auth.async_get_refresh_token(refresh_id) if refresh_id else None
    if (
        credential and credential.user.id == connection.user.id
        and credential.user.is_active and credential.user.is_admin
        and (credential.expire_at is None or credential.expire_at > dt_util.utcnow().timestamp())
    ):
        return credential.user.id
    return None


def _require_active_admin(hass, connection, user_id):
    if hass.data.get(KEY + "_stopped") or _authorized(hass, connection) != user_id:
        raise ApprovalError("not_authorized")


def _register_commands(hass):
    slots = asyncio.Semaphore(MAX_REQUESTS)

    def register(kind, fields):
        name = "flux_energy_manager/approval_" + kind
        identifier = vol.All(str, vol.Length(min=1, max=MAX_IDENTIFIER_LENGTH))

        @websocket_api.websocket_command({"type": name, **dict.fromkeys(fields, identifier)})
        @websocket_api.async_response
        async def command(hass, connection, msg):
            if _authorized(hass, connection) is None:
                connection.send_error(msg["id"], "unauthorized", "Unauthorized")
                return
            if slots.locked():
                connection.send_error(msg["id"], "approval_unavailable", "Approval unavailable")
                return
            async with slots, hass.data[KEY + "_lock"]:
                user_id = _authorized(hass, connection)
                if user_id is None:
                    connection.send_error(msg["id"], "unauthorized", "Unauthorized")
                    return
                owner = hass.data.get(KEY)
                if owner is None or hass.data.get(KEY + "_stopped"):
                    connection.send_error(msg["id"], "disabled", "Simulation is disabled")
                    return
                try:
                    result = await _handle(hass, owner, connection, user_id, kind, msg)
                except ApprovalError as exc:
                    if kind == "create":
                        connection.send_result(msg["id"], {"blocker": exc.args[0]})
                        return
                    connection.send_error(msg["id"], "approval_unavailable", "Approval unavailable")
                except (ValueError, KeyError, JournalError):
                    connection.send_error(msg["id"], "approval_unavailable", "Approval unavailable")
                else:
                    connection.send_result(msg["id"], result)

        websocket_api.async_register_command(hass, command)

    for kind, fields in (("list", ()), ("create", ("entry_id", "profile_id")),
                         ("mobile", ("recommendation_id",)),
                         ("detail", ("operation_id",)), ("confirm", ("operation_id",)),
                         ("decline", ("operation_id",)), ("fences", ()),
                         ("inspect", ("operation_id",)), ("resolve", ("operation_id",))):
        register(kind, fields)


async def _handle(hass, owner, connection, user_id, kind, msg):
    if kind == "list":
        return [{"entry_id": entry.entry_id, "profile_id": profile["id"], "name": profile["name"]}
                for entry, profile, _ in owner.profiles(hass, owner.entries.values())]
    if kind == "fences":
        fences = await owner.refresh_fences(hass)
        _require_active_admin(hass, connection, user_id)
        return [{"operation_id": key, "status": fence[3]}
                for key, fence in fences.items()]
    if kind in ("inspect", "resolve"):
        operation_id = str(UUID(msg["operation_id"]))
        return await owner.inspect_fence(hass, connection, user_id, operation_id, resolve=kind == "resolve")
    if kind in ("create", "confirm", "mobile"):
        await owner.refresh_fences(hass)
        _require_active_admin(hass, connection, user_id)
    if kind == "create":
        await owner.verify_entry(hass, msg["entry_id"])
        _require_active_admin(hass, connection, user_id)
        return owner.create(hass, user_id, msg["entry_id"], msg["profile_id"])
    if kind == "mobile":
        if owner.mobile is None:
            raise ApprovalError("not_available")
        link = await owner.mobile.resolve(UUID(msg["recommendation_id"]), user_id)
        await owner.verify_entry(hass, link.entry_id)
        _require_active_admin(hass, connection, user_id)
        created = owner.create(hass, user_id, link.entry_id, link.profile_id, expected=link.advice)
        return owner.detail(hass, UUID(created["operation_id"]), connection, user_id)
    operation = UUID(msg["operation_id"])
    item = owner.items.get(operation)
    if item is None:
        raise ApprovalError("not_available")
    await owner.verify_entry(hass, item.entry_id)
    _require_active_admin(hass, connection, user_id)
    return owner.detail(
        hass, operation, connection, user_id,
        None if kind == "detail" else kind == "confirm",
    )


async def async_prepare_panel(hass):
    """Register the public panel code during startup, even for disabled entries."""
    from homeassistant.components.http import StaticPathConfig

    async with hass.data.setdefault(KEY + "_lock", asyncio.Lock()):
        if hass.http is None or hass.data.get(KEY + "_static"):
            return
        try:
            await hass.http.async_register_static_paths([
                StaticPathConfig(
                    "/flux-approval-panel.js",
                    str(Path(__file__).with_name("approval_panel.js")),
                    False,
                ),
            ])
        except RuntimeError:
            if hass.http.app is None or not hass.http.app.router.frozen:
                raise
            # HA can freeze the HTTP router after startup. Try again on restart.
            return
        hass.data[KEY + "_static"] = True


async def async_attach(hass, entry):
    async with hass.data.setdefault(KEY + "_lock", asyncio.Lock()):
        if hass.data.get(KEY + "_stopped") or "websocket_api" not in hass.config.components:
            return
        if not hass.data.get(KEY + "_stop_listener"):
            async def stop(_):
                hass.data[KEY + "_stopped"] = True
                async with hass.data[KEY + "_lock"]:
                    await _async_close(hass)

            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop)
            hass.data[KEY + "_stop_listener"] = True
        runtime = hass.data.get(RUNTIME_KEY)
        try:
            lease = runtime.lease(entry.entry_id) if runtime is not None else None
        except CatalogError:
            return
        owner = hass.data.get(KEY)
        if owner is None:
            budget = hass.data.setdefault(KEY + "_budget", {})

            stores = runtime.managed_stores if runtime is not None else None

            def create():
                if stores is not None:
                    return ApprovalOwner(stores.journal, dt_util.utcnow, budget)
                path = Path(hass.config.path(".storage", "flux_approvals.sqlite"))
                if runtime is not None:
                    journal = SQLiteDispatchJournal.open_existing(path)
                else:
                    path.parent.mkdir(exist_ok=True)
                    journal = SQLiteDispatchJournal(path)
                return ApprovalOwner(journal, dt_util.utcnow, budget)

            try:
                owner = await _owned_job(hass, create)
            except (JournalError, OSError):
                return
            if hass.data.get(KEY + "_stopped"):
                owner.close()
                return
            if not hass.data.get(KEY + "_commands"):
                _register_commands(hass)
                hass.data[KEY + "_commands"] = True
            hass.data[KEY] = owner

            async def prune(_):
                async with hass.data[KEY + "_lock"]:
                    if hass.data.get(KEY) is owner:
                        try:
                            await _owned_job(hass, owner.prune)
                        except JournalError:
                            owner.fenced = True

            owner.unsubscribe_prune = async_track_time_interval(hass, prune, timedelta(days=1))
        if entry.entry_id in owner.entries and (
            owner.entries[entry.entry_id] is not entry or owner.history_leases.get(entry.entry_id) is not lease
        ):
            owner.remove_entry(entry.entry_id)
        owner.entries[entry.entry_id] = entry
        owner.history_leases[entry.entry_id] = lease
        if hass.data.get(KEY + "_static") and "frontend" in hass.config.components:
            from homeassistant.components.panel_custom import async_register_panel

            if not hass.data.get(KEY + "_panel"):
                await async_register_panel(
                    hass, PANEL, "flux-approval-panel", module_url="/flux-approval-panel.js",
                    sidebar_title="Flux · Simulation", sidebar_icon="mdi:shield-check",
                    require_admin=True,
                )
                hass.data[KEY + "_panel"] = True
        if hass.data.get(KEY + "_panel") and owner.mobile is None and entry.options.get(MOBILE_OPTION):
            from .mobile_notifications import DEPLOYMENT_QUALIFIED, MobileRecommendations

            if DEPLOYMENT_QUALIFIED:
                owner.mobile = MobileRecommendations(hass, owner, hass.data[KEY + "_lock"])
                owner.mobile.start()


async def _async_close(hass):
    owner = hass.data.pop(KEY, None)
    if owner is not None:
        if owner.unsubscribe_prune:
            owner.unsubscribe_prune()
        owner.close()
    if hass.data.pop(KEY + "_panel", None):
        from homeassistant.components.frontend import async_remove_panel

        async_remove_panel(hass, PANEL)


async def async_detach(hass, entry):
    async with hass.data.setdefault(KEY + "_lock", asyncio.Lock()):
        owner = hass.data.get(KEY)
        if owner is not None and entry.entry_id in owner.entries:
            owner.remove_entry(entry.entry_id)
            if not owner.entries:
                await _async_close(hass)
