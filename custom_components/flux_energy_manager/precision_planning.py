"""Read-only bridge from the committed precision checkpoint to planning."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from fractions import Fraction
from math import inf, nextafter
from zoneinfo import ZoneInfo

from . import CAPTURE_KEY
from .grid_budget import GridBudget, PLANNING_MARGIN_KWH, grid_budget
from .precision_quarter import Observation, Quarter, quarter_start
from .precision_reporting import monthly_views


PLANNING_EVIDENCE_CHANGED = "flux_planning_evidence_changed"
_APPROVAL_OWNER = "flux_approval_owner"


def publish_planning_evidence(hass, *, entry_ids=(), reservation=False):
    """Notify display readers after their authoritative inputs have changed."""
    if emit := getattr(getattr(hass, "bus", None), "async_fire", None):
        emit(PLANNING_EVIDENCE_CHANGED, {"entry_ids": tuple(entry_ids), "reservation": reservation})


@dataclass(frozen=True)
class PlanningHistory:
    key: tuple[int, datetime, str]
    peaks: tuple[tuple[str, float], ...]
    quality: str | None
    authority_generation: int = 0


@dataclass(frozen=True)
class PrecisionPlanningSnapshot:
    quarter: Quarter
    sources: tuple[tuple[str, str], ...]
    observations: tuple[Observation, ...]
    captured_at: datetime
    import_age_s: float | None
    power_age_s: float | None
    power_w: float | None
    budget: GridBudget
    history_generation: int
    month_peaks: tuple[tuple[str, float], ...]
    month_quality: str | None
    history_verified: bool
    reservations: str
    import_prefix: tuple[tuple[datetime, str], ...] = ()
    authority_generation: int = 0

    @property
    def approval_eligible(self):
        return (self.budget.approval_eligible and self.import_age_s is not None
                and self.power_w is not None and self.history_verified and bool(self.import_prefix)
                and self.quarter.imported.measured_wh is not None)

    @property
    def revision(self):
        # Bind reported physical evidence, archive revisions and the reservation
        # state. A reader's instantaneous age is checked separately.
        facts = (self.quarter.revision, self.sources, self.observations, self.history_generation,
                 self.month_peaks, self.month_quality, self.reservations, self.budget.upper_kwh,
                 self.budget.limit_kw, self.budget.reserve_w, self.budget.margin_kwh, self.history_verified,
                 self.import_prefix[-1] if self.import_prefix else None, self.authority_generation)
        return sha256(repr(facts).encode()).hexdigest()

    def planner_input(self):
        if self.budget.reservation_status == "blocked":
            return {"status": "invalid_data", "reason": "shared_budget_reserved", "precision": self}
        if self.budget.planning_used_kwh is None or self.power_w is None:
            return {"status": "invalid_data", "reason": "precision_measurement_unavailable", "precision": self}
        return {
            "status": "valid", "quarter_source": "flux_precision",
            "quarter_start": self.quarter.start.isoformat(), "quarter_end": self.quarter.end.isoformat(),
            "used_kwh": self.budget.planning_used_kwh, "grid_w": self.power_w,
            "remaining_s": self.budget.remaining_s, "limit_kw": self.budget.limit_kw,
            "power_age_s": self.power_age_s,
            "energy_age_s": (self.import_age_s if self.import_age_s is not None
                             else (self.captured_at - self.quarter.observed_until).total_seconds()),
            "precision": self,
        }


def reservation_state(hass, now):
    until = hass.data.get(_APPROVAL_OWNER + "_budget", {}).get("until")
    if until is not None and until > now:
        return "blocked"
    owner = hass.data.get(_APPROVAL_OWNER)
    checked = getattr(owner, "fence_checked_at", None)
    if getattr(owner, "fenced", False) and checked is not None:
        return "blocked"
    if checked is not None and timedelta(0) <= now - checked <= timedelta(seconds=5):
        return "clear"
    return "unknown"


def reservation_deadline(hass, now, status):
    """Return a known expiry of the current reservation evidence, if it has one."""
    if status == "blocked":
        until = hass.data.get(_APPROVAL_OWNER + "_budget", {}).get("until")
        return until if until is not None and until > now else None
    if status == "clear":
        return hass.data[_APPROVAL_OWNER].fence_checked_at + timedelta(seconds=5)
    return None


def load_planning_history(store, meter, checkpoint, now, zone_name, previous):
    key = (checkpoint.history_generation, quarter_start(now), zone_name)
    authority = checkpoint.authority_generation
    if previous is not None and previous.key == key and previous.authority_generation == authority:
        return previous
    with store.history_rows(meter, checkpoint.generation, authority_generation=authority) as (rows, summaries):
        views = monthly_views(rows, summaries, now, zone_name)
    month = now.astimezone(ZoneInfo(zone_name)).strftime("%Y-%m")
    current, forecast = views["current"], views["next"]
    peaks = []
    if current["peak_kw"] is not None:
        peaks.append((month, current["peak_kw"]))
    if forecast["status"] in ("provisional", "estimated") and forecast.get("peak_kw") is not None:
        peaks.append((forecast["target_month"], forecast["peak_kw"]))
    return PlanningHistory(key, tuple(peaks), current["measurement_quality"], authority)


def _precision_owner(hass, entry):
    capture = hass.data.get(CAPTURE_KEY)
    return capture.entries.get(entry.entry_id) if capture is not None else None


def precision_dependencies(hass, entry):
    """Return registry references from the owner that actually supplies Precision."""
    owner = _precision_owner(hass, entry)
    if owner is None:
        return set(), None
    return {source.spec.entity_id for source in owner.binding.sources}, owner.binding.device_id


def precision_context(hass, entry, now):
    """Share the capture owner's authority and checkpoint gate with the display fence."""
    owner = _precision_owner(hass, entry)
    if owner is None:
        return None
    checkpoint = owner.checkpoint
    view = owner.view()
    if (getattr(owner, "closed", False) or checkpoint is None or view.snapshot is None
            or getattr(owner, "authority_pending", False)
            or not owner._valid_binding()
            or not timedelta(0) <= now - checkpoint.snapshot.as_of < timedelta(seconds=30)):
        return None
    return owner, checkpoint, view


def capture_precision(hass, entry, now):
    context = precision_context(hass, entry, now)
    if context is None:
        return None
    owner, checkpoint, view = context
    capture = hass.data[CAPTURE_KEY]
    start = quarter_start(now)
    quarter = next((item for item in view.snapshot.quarters if item.start == start), None)
    if quarter is None:
        return None
    sources = tuple((row.spec.channel, row.identity) for row in owner.binding.sources)
    observations = tuple(row for row in checkpoint.last_valid if (row.channel, row.source_id) in sources)

    def fresh(channel, maximum):
        for row in observations:
            if row.channel != channel or row.measured_at is None or row.reported_at is None or channel in view.stale_channels:
                continue
            age = max((now - row.measured_at).total_seconds(), (now - row.reported_at).total_seconds())
            if now >= row.received_at and 0 <= age < maximum:
                return row, age
        return None, None

    power, power_age = fresh("power", 60)
    _, energy_age = fresh("import", 60)
    used = quarter.imported.measured_wh
    if used is None:
        used = quarter.imported.estimated_wh
    # The elapsed upper bound says nothing about the unsampled tail after
    # the checkpoint. Even fresh instantaneous power cannot upper-bound it.
    upper = quarter.imported.upper_wh
    if now != quarter.observed_until or energy_age is None or owner.pending or owner.inflight or any(
        delta.channel == "import" for delta in quarter.open_deltas
    ):
        upper = None
    if used is None and upper is None:
        estimate = None
    else:
        # The estimate may project unobserved time but never acts as proof.
        estimate = float(used) / 1000 if used is not None else None
        if estimate is not None and power is not None:
            estimate += max(0.0, float(power.value)) * (now - quarter.observed_until).total_seconds() / 3_600_000
    reservations = reservation_state(hass, now)
    try:
        upper_kwh = None
        if upper is not None:
            exact = upper / 1000
            upper_kwh = float(exact)
            if Fraction(upper_kwh) < exact:
                upper_kwh = nextafter(upper_kwh, inf)
        budget = grid_budget(
            entry.options.get("grid_limit_kw", 5), (quarter.end - now).total_seconds(),
            estimate, upper_kwh,
            reserve_w=entry.options.get("optimization_reserve_w", 200),
            margin_kwh=PLANNING_MARGIN_KWH, reservation_status=reservations,
        )
    except (TypeError, ValueError, OverflowError):
        return None
    history = owner.planning_history
    authority = getattr(checkpoint, "authority_generation", 0)
    if getattr(capture, "migration_errors", {}).get(entry.entry_id):
        history = None
    if history is not None and (
        history.key != (checkpoint.history_generation, start, hass.config.time_zone)
        or history.authority_generation != authority
    ):
        history = None
    return PrecisionPlanningSnapshot(
        quarter, sources, observations, now, energy_age, power_age,
        float(power.value) if power is not None else None, budget,
        checkpoint.history_generation, history.peaks if history else (),
        history.quality if history else None, history is not None, reservations,
        checkpoint.import_prefix,
        authority,
    )


def planning_measurement(hass, entry, now, legacy, *, allow_fallback=True):
    if not entry.options.get("precision_planning"):
        return legacy()
    evidence = capture_precision(hass, entry, now)
    if evidence is not None:
        data = evidence.planner_input()
        if data["status"] == "valid" or evidence.reservations == "blocked":
            return data
    if not allow_fallback:
        return {"status": "invalid_data", "reason": "precision_budget_unverified"}
    if reservation_state(hass, now) == "blocked":
        return {"status": "invalid_data", "reason": "shared_budget_reserved", "precision_fallback": True}
    return {**legacy(), "precision_fallback": True}
