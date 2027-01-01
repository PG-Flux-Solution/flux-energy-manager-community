"""HA lifecycle adapter for mobile recommendation delivery."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .approval_journal import JournalError
from .approval_planning import VerifiedAdvice, capture_advice, revision
from .approval_portal import KEY
from .approvals import ApprovalError
from .mobile_notification_policy import OPTION, RETENTION, SERVICE, Policy, payload, reserve, restore
from .history_lifecycle import RUNTIME_KEY
from .identity_models import CatalogError


STORE_KEY = "flux_mobile_notification_attempts"
MAX_LINKS = 32
SEND_TIMEOUT = 10
DEPLOYMENT_QUALIFIED = False


def _registered_service(hass, entry):
    # Use the loaded integration's registration and its own resolved target
    # mapping. Importing mobile_app here would also load optional cloud code.
    webhook = entry.data.get("webhook_id")
    try:
        registry = hass.data["mobile_app"]
        if not webhook or registry["config_entries"].get(webhook) is not entry:
            return None
        targets = registry["notify"].registered_targets
    except (KeyError, AttributeError):
        return None
    names = [name for name, registered in targets.items()
             if registered == webhook and SERVICE.fullmatch(name) and hass.services.has_service("notify", name)]
    return names[0] if len(names) == 1 else None


async def recipient(hass, entry_id, user_id=None):
    """Resolve a registered mobile target and its active administrative owner."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != "mobile_app" or entry.state is not ConfigEntryState.LOADED:
        return None
    owner = entry.data.get("user_id")
    if not owner or (user_id is not None and owner != user_id):
        return None
    try:
        user = await hass.auth.async_get_user(owner)
    except (HomeAssistantError, OSError):
        return None
    if (user is None or not user.is_active or not user.is_admin
            or hass.config_entries.async_get_entry(entry_id) is not entry
            or entry.state is not ConfigEntryState.LOADED or entry.data.get("user_id") != owner):
        return None
    service = _registered_service(hass, entry)
    return (owner, service) if service is not None else None


async def recipients(hass):
    result = []
    for entry in hass.config_entries.async_entries("mobile_app"):
        endpoint = await recipient(hass, entry.entry_id)
        if endpoint is not None:
            result.append({"value": entry.entry_id, "label": f"{entry.title} ({endpoint[1]})"})
    return result


async def recipient_any(hass, entry_id):
    """Resolve a loaded mobile target for any active user (programme-finished pushes)."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != "mobile_app" or entry.state is not ConfigEntryState.LOADED:
        return None
    owner = entry.data.get("user_id")
    if not owner:
        return None
    try:
        user = await hass.auth.async_get_user(owner)
    except (HomeAssistantError, OSError):
        return None
    if user is None or not user.is_active:
        return None
    service = _registered_service(hass, entry)
    return (owner, service) if service is not None else None


async def recipients_any(hass):
    result = []
    for entry in hass.config_entries.async_entries("mobile_app"):
        endpoint = await recipient_any(hass, entry.entry_id)
        if endpoint is not None:
            result.append({"value": entry.entry_id, "label": f"{entry.title} ({endpoint[1]})"})
    return result


@dataclass(frozen=True)
class Link:
    entry_id: str
    profile_id: str
    policy: Policy
    advice: VerifiedAdvice
    expires: datetime


class MobileRecommendations:
    def __init__(self, hass, owner, lock, store=None):
        self.hass = hass
        self.owner = owner
        self.lock = lock
        self.store = store if store is not None else Store(hass, 1, STORE_KEY)
        self.attempts = None
        self.failed = False
        self.links = {}
        self.status = {}
        self.task = None
        self.closed = False
        self.unsubscribe = None

    def start(self):
        self.unsubscribe = async_track_time_interval(self.hass, self.tick, timedelta(seconds=30))

    def remove(self, entry_id):
        self.status.pop(entry_id, None)
        self.links = {key: row for key, row in self.links.items() if row.entry_id != entry_id}

    def close(self):
        self.closed = True
        if self.unsubscribe is not None:
            self.unsubscribe()
        self.links.clear()
        self.status.clear()
        if self.task is not None:
            self.task.cancel()

    def _prune(self, now):
        self.links = {key: row for key, row in self.links.items() if now < row.expires}

    def _current(self, key, link):
        entry = self.owner.entries.get(link.entry_id)
        if (self.closed or self.hass.data.get(KEY + "_stopped")
                or entry is None or entry.state is not ConfigEntryState.LOADED
                or not entry.options.get("approval_simulation") or not entry.options.get("precision_planning")
                or self.links.get(key) is not link or self.owner.clock() >= link.expires):
            return False
        try:
            return Policy.parse(entry.options[OPTION]) == link.policy
        except (ValueError, KeyError, TypeError, OverflowError):
            return False

    async def tick(self, _):
        if not DEPLOYMENT_QUALIFIED or self.closed or self.task is not None:
            return
        self.task = asyncio.current_task()
        try:
            async with self.lock:
                candidate = await self._prepare()
                await self._handoff(candidate)
        finally:
            self.task = None

    async def _handoff(self, candidate):
        if candidate is None or self.closed:
            return
        service, key, link, message = candidate
        if (not self._current(key, link)
                or await recipient(self.hass, link.policy.recipient, link.policy.user)
                != (link.policy.user, service) or not self._current(key, link)):
            self.links.pop(key, None)
            if not self.closed and link.entry_id in self.owner.entries:
                self.status[link.entry_id] = "recipient_unavailable"
            return
        if link.policy.quiet(dt_util.as_local(self.owner.clock())):
            self.links.pop(key, None)
            self.status[link.entry_id] = "quiet_hours"
            return
        try:
            await self.owner.refresh_fences(self.hass)
            if self.hass.data.get(RUNTIME_KEY) is not None:
                await self.owner.verify_entry(self.hass, link.entry_id)
            if self.owner.fenced or not self._current(key, link):
                raise ApprovalError("not_available")
            async with asyncio.timeout(SEND_TIMEOUT):
                await self.hass.services.async_call("notify", service, message, blocking=True)
        except Exception:
            self.links.pop(key, None)
            status = "handoff_failed"
        else:
            status = "handed_off"
        if not self.closed and link.entry_id in self.owner.entries:
            self.status[link.entry_id] = status

    async def _prepare(self):
        if self.closed or self.hass.data.get(KEY + "_stopped"):
            return None
        now = self.owner.clock()
        self._prune(now)
        for entry in self.owner.entries.values():
            if (entry.state is not ConfigEntryState.LOADED or not entry.options.get("approval_simulation")
                    or not entry.options.get(OPTION)):
                continue
            if not entry.options.get("precision_planning"):
                self.status[entry.entry_id] = "precision_required"
                continue
            try:
                policy = Policy.parse(entry.options[OPTION])
            except (ValueError, KeyError, TypeError, OverflowError):
                self.status[entry.entry_id] = "invalid_policy"
                continue
            if policy.quiet(dt_util.as_local(now)):
                self.status[entry.entry_id] = "quiet_hours"
                continue
            if policy.minimum_savings:
                # The planner has variable costs, but no validated monetary
                # counterfactual against which to assert savings.
                self.status[entry.entry_id] = "savings_unavailable"
                continue
            endpoint = await recipient(self.hass, policy.recipient, policy.user)
            if endpoint is None:
                self.status[entry.entry_id] = "recipient_unavailable"
                continue
            candidate = await self._for_entry(entry, policy, endpoint[1])
            if candidate is not None:
                return candidate
        return None

    async def _for_entry(self, entry, policy, service):
        entry_id = entry.entry_id
        runtime = self.hass.data.get(RUNTIME_KEY)
        if runtime is not None:
            try:
                marker = await runtime.mobile_restored_at(entry_id)
                if marker is not None:
                    elapsed = self.owner.clock() - datetime.fromisoformat(marker)
                    if elapsed < RETENTION:
                        self.status[entry_id] = "history_dedupe_blocked"
                        return None
            except (CatalogError, OSError, TypeError, ValueError):
                self.status[entry_id] = "history_dedupe_blocked"
                return None
        try:
            if self.failed:
                raise ValueError("notification_storage_unavailable")
            if self.attempts is None:
                self.attempts = restore(await self.store.async_load())
        except (HomeAssistantError, OSError, ValueError, TypeError):
            self.failed = True
            self.status[entry_id] = "storage_unavailable"
            return None
        try:
            await self.owner.refresh_fences(self.hass)
        except (JournalError, OSError):
            self.status[entry_id] = "journal_unavailable"
            return None
        now = self.owner.clock()
        if self.owner.fenced or self.owner.budget.get("until", now) > now:
            self.status[entry_id] = "budget_blocked"
            return None
        if len(self.links) >= MAX_LINKS:
            self.status[entry_id] = "link_limit"
            return None
        self.status[entry_id] = "no_recommendation"
        for _, profile, conf in self.owner.profiles(self.hass, (entry,)):
            if not policy.wants(profile):
                continue
            try:
                advice = capture_advice(self.hass, entry, profile, conf, now)
            except ApprovalError:
                continue
            digest = revision((advice.target_id, advice.meter_id, advice.basis))
            previous_key = revision((entry_id, profile["id"], advice.basis))
            attempts, issue = reserve(
                self.attempts, now, revision(policy.recipient), digest, policy, previous_key=previous_key,
            )
            if attempts is None:
                self.status[entry_id] = issue
                if issue == "duplicate":
                    continue
                return None
            try:
                await self.store.async_save({"attempts": [[stamp.isoformat(), dest, key]
                                                         for stamp, dest, key in attempts]})
            except (HomeAssistantError, OSError, ValueError, TypeError):
                self.failed = True
                self.status[entry_id] = "storage_unavailable"
                return None
            self.attempts = attempts
            if self.closed or advice.expires <= self.owner.clock():
                return None
            for key, old in tuple(self.links.items()):
                if (old.entry_id, old.profile_id, old.policy.user) == (entry_id, profile["id"], policy.user):
                    self.links.pop(key)
            key = uuid4()
            expires = now + timedelta(seconds=policy.lifetime)
            link = self.links[key] = Link(entry_id, profile["id"], policy, advice, expires)
            local_zone = dt_util.as_local(now).tzinfo
            return service, key, link, payload(key, advice, profile, expires, policy, local_zone)
        return None

    async def resolve(self, key, user):
        self._prune(self.owner.clock())
        link = self.links.get(key)
        if (link is None or link.policy.user != user
                or await recipient(self.hass, link.policy.recipient, user) is None
                or not self._current(key, link)):
            raise ApprovalError("not_available")
        if self.hass.data.get(RUNTIME_KEY) is not None:
            await self.owner.verify_entry(self.hass, link.entry_id)
        if not self._current(key, link):
            raise ApprovalError("not_available")
        self.links.pop(key)
        return link
