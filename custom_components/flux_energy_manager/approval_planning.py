"""Prepare and independently verify real heuristic recommendations for the dry run."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
import json
from math import isclose

from homeassistant.helpers import entity_registry

from .approvals import ApprovalError
from .device_measurements import CHANNELS, legacy_state, switch_binding
from .optimization import advice_text, optimize_prepared
from .planning_inputs import prepare_planning
from .plan_validation import validate_plan
from .quarter import grid_power_entity, import_meter_entity
from .sensor import FluxSchedule


def revision(value):
    return sha256(json.dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class VerifiedAdvice:
    target_id: str
    meter_id: str
    basis: str
    start: datetime
    finish: datetime
    expires: datetime
    grid_kwh: float
    pv_kwh: float
    observed_at: datetime
    used_kwh: float
    grid_w: float
    precision_revision: str | None = None
    precision_anchor: tuple[datetime, str] | None = None
    verified_predecessor: tuple[datetime, str] | None = None
    reason: tuple[str, str] = ("Empfohlenes Startfenster", "Suggested start window")
    energy_kwh: float | None = None
    pv_estimate_kwh: float | None = None
    battery_pct: float | None = None
    estimated_cost_eur: float | None = None
    tariff_status: str | None = None
    tariff_window: str | None = None
    tariff_price_source: str | None = None

    @property
    def fingerprint(self):
        return revision((self.basis, self.used_kwh, self.observed_at, self.start, self.finish,
                         self.precision_revision, self.precision_anchor))

    def matches(self, fresh):
        if self.precision_revision is not None or fresh.precision_revision is not None:
            if (self.precision_anchor is None or fresh.precision_anchor is None
                    or fresh.verified_predecessor != self.precision_anchor):
                return False
        # The quarter integrator advances even between identical meter reports.
        # Allow only the progression explained by unchanged instantaneous power.
        elapsed = (fresh.observed_at - self.observed_at).total_seconds()
        maximum = self.used_kwh + max(0.0, self.grid_w) * elapsed / 3600000
        return (
            fresh.basis == self.basis and elapsed >= 0
            and (fresh.used_kwh >= self.used_kwh or isclose(fresh.used_kwh, self.used_kwh, abs_tol=1e-9))
            and (fresh.used_kwh <= maximum or isclose(fresh.used_kwh, maximum, abs_tol=1e-9))
        )


def _identity(hass, registry, entry, conf, now):
    def device(entity):
        registered = registry(entity)
        return registered.device_id if registered and not registered.disabled_by else None

    # A shared device registry ID anchors power and energy to the same meter.
    # Distinct pairs can be aliases for the same electrical connection.
    meter = device(grid_power_entity(entry))
    if not meter or meter != device(import_meter_entity(entry)):
        raise ApprovalError("meter_identity_unverified")
    expected = grid_power_entity(entry), import_meter_entity(entry)
    for other in hass.config_entries.async_entries(entry.domain):
        if (grid_power_entity(other), import_meter_entity(other)) != expected:
            raise ApprovalError("meter_scope_ambiguous")

    if conf.get("source") != "ha_entity" or not switch_binding(conf, registry):
        raise ApprovalError("target_identity_unverified")
    target = device(conf["control_entity"])
    for key in ("power_sensor", "status_sensor", "mode_sensor", "availability_sensor"):
        if conf.get(key) and device(conf[key]) != target:
            raise ApprovalError("target_identity_unverified")
    if not conf.get("status_sensor") or not conf.get("idle_status_values"):
        raise ApprovalError("device_idle_unverified")
    for key in ("power_sensor", "status_sensor", "mode_sensor", "availability_sensor"):
        entity = conf.get(key)
        if entity and legacy_state(hass.states.get(entity), now, registry(entity), power=key == "power_sensor") is None:
            raise ApprovalError("device_idle_unverified")
    for key in ("control_entity", "feedback_sensor"):
        entity = conf[key]
        if legacy_state(hass.states.get(entity), now, registry(entity)) != "off":
            raise ApprovalError("device_idle_unverified")
    return target, meter


def capture_advice(hass, entry, profile, conf, now, *, predecessor=None):
    if len(entry.options.get("devices", ())) > 16:
        raise ApprovalError("plan_size_limit")
    registry = entity_registry.async_get(hass).async_get
    target, meter = _identity(hass, registry, entry, conf, now)
    # Reuse the active heuristic's input path without publishing entity states.
    schedule = FluxSchedule(entry)
    schedule.hass = hass
    captured = (schedule._capture_plan(now, allow_fallback=False) if entry.options.get("precision_planning")
                else schedule._capture_plan(now))
    _, snapshot, activities, powers, _, diagnostics, params = captured
    evidence = snapshot.get("precision")
    if entry.options.get("precision_planning") and (
        evidence is None or not evidence.approval_eligible or evidence.quarter.meter_id != meter
    ):
        raise ApprovalError("precision_budget_unverified")
    if snapshot["status"] != "valid":
        raise ApprovalError("quarter_data_unavailable")
    if evidence is None and snapshot.get("energy_report_age_s", float("inf")) > 120:
        raise ApprovalError("quarter_data_unavailable")
    grid = grid_power_entity(entry)
    energy = import_meter_entity(entry)
    energy_state = hass.states.get(energy)
    if (
        (evidence is None and legacy_state(hass.states.get(grid), now, registry(grid), power=True) is None)
        or energy_state is None
        or (evidence is None and legacy_state(energy_state, now, registry(energy)) is None)
        or energy_state.attributes.get("device_class") not in (None, "energy")
        or energy_state.attributes.get("state_class") not in (None, "total", "total_increasing")
    ):
        raise ApprovalError("quarter_data_unavailable")
    device_id = profile["id"]
    power = powers.get(device_id)
    if (
        activities.get(device_id) != "idle" or diagnostics.get(device_id, {}).get("quality") != "valid"
        or not isinstance(power, (int, float)) or not 0 <= power < 500
    ):
        raise ApprovalError("device_idle_unverified")
    try:
        data = prepare_planning(snapshot, schedule.profiles, activities, **params)
    except ValueError as exc:
        raise ApprovalError(exc.args[0]) from exc
    rows = optimize_prepared(data)["devices"]
    starts = tuple((row["device"], row["start_in_s"]) for row in rows if row["start_in_s"] is not None)
    joint = validate_plan(data, starts, as_of=now)
    if joint["status"] != "valid":
        raise ApprovalError("plan_unverified")
    if device_id not in joint["runs"]:
        raise ApprovalError("no_grid_safe_window")
    row = next(row for row in rows if row["device"] == device_id)
    offset = row["start_in_s"]
    start = data.origin + timedelta(seconds=offset)
    planned = next(item for item in data.devices if item.id == device_id)
    finish = start + timedelta(seconds=planned.duration_s)
    quarter_end = data.origin + timedelta(seconds=data.bounds[1])
    expires = min(data.expires_at, quarter_end, now + timedelta(seconds=60))
    if expires <= now:
        raise ApprovalError("quarter_data_unavailable")
    device_evidence = []
    for key in sorted(CHANNELS.values()):
        entity = conf.get(key)
        registered = registry(entity) if entity else None
        state = hass.states.get(entity) if entity else None
        if registered is not None:
            device_evidence.append((
                key, registered.id, registered.device_id, registered.platform, registered.unique_id,
                registered.config_entry_id, state.state if state else None,
            ))
    anchor = evidence.import_prefix[-1] if evidence is not None else None
    precision_contract = None
    if evidence is not None:
        imported = evidence.quarter.imported
        precision_contract = (
            evidence.sources, tuple((sample.channel, sample.source_id, sample.epoch)
                                    for sample in evidence.observations),
            evidence.month_quality, evidence.reservations, imported.upper_wh - imported.measured_wh,
            evidence.authority_generation,
        )
    # Freshness is checked on each pass. Wall-clock offsets for "now" and
    # measurement report times are excluded so identical readings can refresh.
    basis = revision((
        entry.options, target, meter, snapshot["quarter_start"], snapshot["quarter_end"],
        snapshot["grid_w"], snapshot["limit_kw"],
        energy_state.state if evidence is None else precision_contract, device_evidence,
        activities, powers, params["battery"], params["live"], params["forecast_points"],
        params["month_peaks"], data.tariff_revision, tuple((key, "now" if seconds == 0 else
                                     (data.origin + timedelta(seconds=seconds)).isoformat())
                                    for key, seconds in starts),
    ))
    tariff_context = {}
    if entry.options.get("grid_tariff_enabled"):
        from .grid_tariff_integration import current_attributes

        tariff_context = current_attributes(entry.options, now)
    return VerifiedAdvice(target, meter, basis, start, finish, expires,
                          row["grid_import_kwh"], row["pv_use_kwh"], now,
                          snapshot["used_kwh"], snapshot["grid_w"], data.measurement_revision, anchor,
                          predecessor if evidence is not None and predecessor in evidence.import_prefix else None,
                          tuple(advice_text(row["reason"], language) for language in ("de", "en")),
                          planned.watts * planned.duration_s / 3600000,
                          row["pv_use_kwh"] if params["live"] is not None else None,
                          data.battery_soc_pct,
                          row["economic_cost_eur"] if row.get("tariff_price_status") == "known" else None,
                          ("draft_simulation" if tariff_context.get("status") == "draft_simulation"
                           else row.get("tariff_price_status")),
                          tariff_context.get("window"), tariff_context.get("price_status"))
