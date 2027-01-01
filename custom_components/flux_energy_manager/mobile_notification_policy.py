"""Bounded, offline-testable policy for navigation-only recommendations."""

from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from math import isfinite
import re
from uuid import UUID


OPTION = "mobile_recommendations"
MAX_ATTEMPTS = 48
RETENTION = timedelta(days=1)
DEVICE_TYPES = ("generic", "washer", "dryer", "dishwasher", "boiler")
SERVICE = re.compile(r"mobile_app_[a-z0-9_]+\Z")
HASH = re.compile(r"[a-f0-9]{64}\Z")


@dataclass(frozen=True)
class Policy:
    recipient: str
    user: str
    devices: tuple = ()
    categories: tuple = ()
    private: bool = True
    language: str = "de"
    interval: int = 30
    maximum: int = 4
    period: int = 360
    quiet_start: time | None = None
    quiet_end: time | None = None
    minimum_savings: float = 0.
    lifetime: int = 120

    @classmethod
    def parse(cls, raw):
        def number(key, default, low, high):
            value = raw.get(key, default)
            if type(value) is not int or not low <= value <= high:
                raise ValueError("invalid_notification_policy")
            return value

        def clock(key):
            value = raw.get(key)
            if not value:
                return None
            if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", value):
                raise ValueError("invalid_notification_quiet_hours")
            return time.fromisoformat(value)

        start, end = clock("quiet_start"), clock("quiet_end")
        if (start is None) != (end is None) or (start is not None and start == end):
            raise ValueError("invalid_notification_quiet_hours")
        recipient, user = raw["recipient"], raw["user"]
        selections = (raw.get("devices", ()), raw.get("categories", ()))
        if not all(isinstance(items, (list, tuple)) for items in selections):
            raise ValueError("invalid_notification_selection")
        devices, categories = map(tuple, selections)
        private = raw.get("private", True)
        language = raw.get("language", "de")
        minimum = float(raw.get("minimum_savings", 0))
        if (not recipient or not user or len(recipient) > 128 or len(user) > 128
                or len(devices) > 16 or any(not isinstance(item, str) for item in devices)
                or any(item not in DEVICE_TYPES for item in categories)
                or type(private) is not bool or language not in ("de", "en")
                or not isfinite(minimum) or not 0 <= minimum <= 100):
            raise ValueError("invalid_notification_policy")
        return cls(recipient, user, devices, categories, private, language,
                   number("interval", 30, 15, 1440), number("maximum", 4, 1, 12),
                   number("period", 360, 60, 1440), start, end, minimum,
                   number("lifetime", 120, 30, 300))

    def quiet(self, local):
        if self.quiet_start is None:
            return False
        hour = local.time()
        if self.quiet_start < self.quiet_end:
            return self.quiet_start <= hour < self.quiet_end
        return hour >= self.quiet_start or hour < self.quiet_end

    def wants(self, profile):
        return (not self.devices and not self.categories or profile["id"] in self.devices
                or profile.get("device_type", "generic") in self.categories)


def restore(data):
    if data is None:
        return ()
    if not isinstance(data, dict) or set(data) != {"attempts"}:
        raise ValueError("invalid_notification_storage")
    rows = data["attempts"]
    if not isinstance(rows, list) or len(rows) > MAX_ATTEMPTS:
        raise ValueError("invalid_notification_storage")
    result = []
    for item in rows:
        if (not isinstance(item, list) or len(item) != 3
                or any(not isinstance(value, str) for value in item)
                or not all(HASH.fullmatch(value) for value in item[1:])):
            raise ValueError("invalid_notification_storage")
        stamp = datetime.fromisoformat(item[0])
        if stamp.utcoffset() != timedelta(0):
            raise ValueError("invalid_notification_storage")
        result.append((stamp, item[1], item[2]))
    return tuple(result)


def reserve(attempts, now, endpoint, key, policy, *, previous_key=None):
    if any(stamp > now for stamp, _, _ in attempts):
        return None, "clock_unverified"
    recent = tuple(row for row in attempts if now - row[0] < RETENTION)
    same = [row for row in recent if row[1] == endpoint]
    if any(row[2] in (key, previous_key) for row in same):
        return None, "duplicate"
    if (len(recent) >= MAX_ATTEMPTS
            or any(now - row[0] < timedelta(minutes=policy.interval) for row in same)
            or sum(now - row[0] < timedelta(minutes=policy.period) for row in same) >= policy.maximum):
        return None, "rate_limited"
    return (*recent, (now.astimezone(timezone.utc), endpoint, key)), None


def build_finished_message(name: str, duration_s, *, private: bool, language: str) -> dict:
    """Build the notification payload when an appliance programme has finished."""
    german = language != "en"
    if private:
        message = ("Ein Gerät hat sein Programm beendet." if german
                   else "An appliance has finished its programme.")
    else:
        lines = [f"{name} ist fertig" if german else f"{name} has finished"]
        try:
            minutes = int(round(float(duration_s) / 60)) if duration_s is not None else 0
        except (TypeError, ValueError):
            minutes = 0
        if minutes > 0:
            hours, mins = divmod(minutes, 60)
            if hours:
                lines.append(f"Laufzeit: {hours} h {mins} min" if german
                             else f"Duration: {hours} h {mins} min")
            else:
                lines.append(f"Laufzeit: {mins} min" if german else f"Duration: {mins} min")
        message = "\n".join(lines)
    return {"title": "Flux · Programm fertig", "message": message}


def payload(recommendation, advice, profile, expires, policy, zone):
    if not isinstance(recommendation, UUID):
        raise ValueError("invalid_recommendation_id")
    uri = f"/flux-approval?recommendation={recommendation}"
    german = policy.language == "de"
    title = "Flux · Simulation"
    message = ("Eine Empfehlung ist im geschützten Flux-Portal verfügbar."
               if german else "A recommendation is available in the secure Flux portal.")
    if not policy.private:
        def local(stamp):
            return stamp.astimezone(zone).strftime("%d.%m. %H:%M %Z" if german else "%Y-%m-%d %H:%M %Z")

        name = " ".join(str(profile["name"]).split())[:80]
        seconds = (advice.finish - advice.start).total_seconds()
        lines = [
            f"{name} · {advice.reason[0 if german else 1]}",
            f"{'Start' if german else 'Suggested start'}: {local(advice.start)}",
            f"{'Laufzeit' if german else 'Duration'}: {seconds / 60:g} min",
            f"{'Netzbezug' if german else 'Estimated grid import'}: {advice.grid_kwh:.3f} kWh",
            f"{'Gültig bis' if german else 'Expires'}: {local(expires)}",
        ]
        for value, de, en, unit in (
            (advice.energy_kwh, "Energiebedarf", "Estimated energy", "kWh"),
            (advice.pv_estimate_kwh, "PV-Anteil (Prognose)", "Estimated PV contribution", "kWh"),
            (advice.battery_pct, "Batterieladestand", "Battery charge", "%"),
            (advice.estimated_cost_eur, "Geschätzte variable Kosten", "Estimated variable cost", "EUR"),
        ):
            if value is not None and isfinite(value):
                lines.append(f"{de if german else en}: {value:.3f} {unit}")
        if advice.tariff_status == "known":
            lines.append("Konfigurierte Tarifvorschau" if german else "Configured tariff preview")
        if advice.tariff_status == "incomplete":
            lines.append("Tarifdaten unvollständig" if german else "Tariff data incomplete")
        if advice.tariff_status == "draft_simulation":
            lines.append("Tarifentwurf · nur Vorschau" if german else "Draft tariff · preview only")
        if advice.tariff_window in ("standard", "snap", "winap"):
            sources = {
                "published": ("kundgemacht", "published"), "manual": ("manuell", "manual"),
                "draft": ("Entwurf", "draft"),
            }
            source = sources.get(advice.tariff_price_source, ("", ""))
            lines.append(f"{'Aktuelles Tarifband' if german else 'Current tariff band'}: "
                         f"{advice.tariff_window.upper()} {source[0 if german else 1]}".rstrip())
        message = "\n".join(lines)
    return {"title": title, "message": message, "data": {"url": uri, "clickAction": uri}}
