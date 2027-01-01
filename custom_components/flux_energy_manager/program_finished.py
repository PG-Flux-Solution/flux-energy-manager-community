"""Mobile push when a Flux appliance cycle has finished (no HA automation needed)."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from homeassistant.util import dt as dt_util

from .mobile_notification_policy import OPTION, Policy, build_finished_message
from .mobile_notifications import recipient_any

EVENT_PROGRAM_FINISHED = "flux_energy_manager_program_finished"
NOTIFIER_KEY = "flux_program_finished_notifier"
SEND_TIMEOUT = 10
RECENT_RETENTION = timedelta(hours=6)


class ProgramFinishedNotifier:
    """Listen for cycle-finished events and deliver one mobile push per cycle."""

    def __init__(self, hass):
        self.hass = hass
        self.unsub = None
        self.recent = {}

    def start(self):
        if self.unsub is None:
            self.unsub = self.hass.bus.async_listen(EVENT_PROGRAM_FINISHED, self._handle)

    def close(self):
        if self.unsub is not None:
            self.unsub()
            self.unsub = None
        self.recent.clear()

    def _profile(self, entry, profile_id):
        for profile in entry.options.get("devices", []) or []:
            if isinstance(profile, dict) and profile.get("id") == profile_id:
                return profile
        return None

    async def _handle(self, event):
        data = event.data or {}
        entry = self.hass.config_entries.async_get_entry(str(data.get("entry_id") or ""))
        if entry is None:
            return
        settings = entry.options.get(OPTION)
        if not isinstance(settings, dict) or not settings.get("finished"):
            return
        try:
            policy = Policy.parse(settings)
        except (ValueError, KeyError, TypeError, OverflowError):
            return
        profile = self._profile(entry, data.get("profile_id"))
        if profile is None or not policy.wants(profile):
            return
        now = dt_util.utcnow()
        if policy.quiet(dt_util.as_local(now)):
            return
        key = (entry.entry_id, data.get("profile_id"), data.get("started_at"))
        last = self.recent.get(key)
        if last is not None and now - last < RECENT_RETENTION:
            return
        targets = settings.get("finished_recipients") or [policy.recipient]
        if not isinstance(targets, list):
            targets = [targets]
        services = []
        for target in targets:
            if not isinstance(target, str) or not target:
                continue
            endpoint = await recipient_any(self.hass, target)
            if endpoint is not None and endpoint[1] not in services:
                services.append(endpoint[1])
        if not services:
            return
        duration = None
        try:
            if data.get("started_at") is not None and data.get("finished_at") is not None:
                duration = float(data["finished_at"]) - float(data["started_at"])
        except (TypeError, ValueError):
            duration = None
        message = build_finished_message(str(data.get("name") or profile.get("name") or ""), duration,
                                private=policy.private, language=policy.language)
        delivered = False
        for service in services:
            try:
                async with asyncio.timeout(SEND_TIMEOUT):
                    await self.hass.services.async_call("notify", service, message, blocking=True)
            except Exception:  # noqa: BLE001 - one broken device must not block the others
                continue
            delivered = True
        if not delivered:
            return
        self.recent[key] = now
        if len(self.recent) > 64:
            self.recent = {k: v for k, v in self.recent.items() if now - v < RECENT_RETENTION}


def async_setup_program_finished(hass):
    if NOTIFIER_KEY in hass.data:
        return hass.data[NOTIFIER_KEY]
    notifier = ProgramFinishedNotifier(hass)
    notifier.start()
    hass.data[NOTIFIER_KEY] = notifier
    return notifier


def async_teardown_program_finished(hass):
    notifier = hass.data.pop(NOTIFIER_KEY, None)
    if notifier is not None:
        notifier.close()
