"""Self-contained quarter-hour grid-import accounting for advisory planning.

No dependence on forecast helpers or estimated quarter-window sensors.
The first partial quarter after startup is intentionally not eligible.
"""
from datetime import datetime, timedelta, timezone
from math import isclose, isfinite

MAX_SAMPLE_GAP_S = 60
MAX_POWER_AGE_S = 90
COUNTER_REPORT_GRACE_S = 300
COUNTER_STEP_MARGIN = 2
QUARTER = timedelta(minutes=15)
# A short hiccup of the meter/inverter source must not lock the rest of a
# quarter as invalid. The affected sample still reports invalid_data; the
# quarter is flagged "degraded" and recovers on the next healthy sample.
_SOFT_REASONS = (
    "stale_grid_power",
    "stale_import_counter",
    "import_counter_not_reporting",
    "nonfinite_value",
)


def _soft_reason(reason):
    return (
        reason in _SOFT_REASONS
        or reason.startswith("missing_or_invalid_unit:")
        or "could not convert" in reason
    )


def _quarter_start(at):
    return at.replace(minute=(at.minute // 15) * 15, second=0, microsecond=0)


def import_meter_entity(entry):
    return entry.options.get("import_energy_entity") or entry.data.get("energy")


def grid_power_entity(entry):
    return entry.options.get("grid_power_entity") or entry.data.get("grid")


def _used_energy(record, counter_kwh, integrated_kwh):
    return max(0.0, counter_kwh - record["counter_start"], integrated_kwh)


def _utc_timestamp(value, reason):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(reason)
    return value.astimezone(timezone.utc)


def quarter_snapshot(hass, entry, now):
    return _quarter_snapshot(hass.data, hass.states.get, entry, now)


def _measurement(state, unit, entity_id):
    if state is None or state.attributes.get("unit_of_measurement") != unit:
        raise ValueError("missing_or_invalid_unit:" + str(entity_id))
    value = float(state.state)
    if not isfinite(value):
        raise ValueError("nonfinite_value")
    return value


def _event_counter_sample(state, entity_id, at):
    try:
        value = _measurement(state, "kWh", entity_id)
        updated = _utc_timestamp(state.last_updated, "naive_energy_counter_timestamp")
        # HA may update last_reported in place after this event was emitted.
        if value >= 0 and updated <= at:
            return updated, value
    except (AttributeError, TypeError, ValueError, OverflowError):
        pass
    return None


def _counter_evidence(record):
    return record.get("counter_evidence", (record["last_counter_at"], record["last_counter"]))


def _advance_counter_evidence(record, sample, previous=None, *, historical=False):
    """Apply the same strict reset comparison to the cursor and to adjacent HA states."""
    at, value = sample
    seen_at, seen_value = _counter_evidence(record)
    reference = value if historical and at < seen_at else seen_value
    if previous is not None and previous[0] <= at:
        reference = max(reference, previous[1])
    reset = value < reference
    if at > seen_at or (at == seen_at and reset):
        record["counter_evidence"] = sample
    return reset


def observe_quarter_source(hass, entry, entity, old_state, state, at):
    """Record source continuity at event time and tell the watcher if it applies."""
    record = hass.data.get("flux_quarter_" + entry.entry_id)
    if record is None:
        return True
    import_id, grid_id = import_meter_entity(entry), grid_power_entity(entry)
    if (record["import_meter"], record["grid_meter"]) != (import_id, grid_id):
        return True
    event_at = _utc_timestamp(at, "naive_quarter_timestamp")
    start = record["start"]
    previous_period = event_at < start
    anchor_at = record.get("opening_anchor_at")
    if previous_period and (anchor_at is None or event_at < anchor_at):
        return False
    if entity == import_id:
        previous = _event_counter_sample(old_state, entity, event_at)
        sample = _event_counter_sample(state, entity, event_at)
        # A late sample in a borrowed opening can disprove the anchor but
        # must not replace the independently observed current counter.
        evidence = record.copy() if previous_period else record
        lost = sample is None or _advance_counter_evidence(evidence, sample, previous, historical=True)
    else:
        try:
            _measurement(state, "W", entity)
            lost = _utc_timestamp(state.last_updated, "naive_grid_power_timestamp") > event_at
        except (AttributeError, TypeError, ValueError, OverflowError):
            lost = True
    if lost:
        last_loss = record.get("observed_loss_at")
        if last_loss is None or event_at > last_loss:
            record["observed_loss_at"] = event_at
        if event_at < start + QUARTER:
            record["valid"] = record["power_sample_valid"] = False
    return not previous_period or lost


def quarter_plan_status(hass, entry, now):
    """Use the quarter reducer to check validity without advancing its accounting."""
    key = "flux_quarter_" + entry.entry_id
    record = hass.data.get(key)
    preview = {key: record.copy()} if record is not None else {}
    return _quarter_snapshot(preview, hass.states.get, entry, now)["status"]


def _quarter_snapshot(data, states_get, entry, now):
    counter_diagnostics = {}
    provisional = False
    normalized_now = None

    def measurement(entity_id, unit):
        state = states_get(entity_id) if entity_id else None
        return _measurement(state, unit, entity_id), state

    try:
        now = _utc_timestamp(now, "naive_quarter_timestamp")
        normalized_now = now

        key = "flux_quarter_" + entry.entry_id
        completed_key = "flux_completed_quarter_" + entry.entry_id
        record = data.get(key)
        import_id = import_meter_entity(entry)
        grid_id = grid_power_entity(entry)
        same_sources = (
            record is not None and record.get("import_meter") == import_id
            and record.get("grid_meter") == grid_id
        )
        if record is not None and not same_sources:
            # In-flight readings belong to a different source mapping.
            data.pop(completed_key, None)
            record["valid"] = False

        grid_w, grid_state = measurement(grid_id, "W")
        counter_kwh, counter_state = measurement(import_id, "kWh")
        target_kw = float(entry.options.get("grid_limit_kw", 5.0))
        if not isfinite(target_kw) or target_kw <= 0 or counter_kwh < 0:
            raise ValueError("invalid_values")
        grid_reported_at = _utc_timestamp(
            getattr(grid_state, "last_reported", grid_state.last_updated),
            "naive_grid_power_timestamp",
        )
        counter_updated_at = _utc_timestamp(
            counter_state.last_updated, "naive_energy_counter_timestamp"
        )
        counter_reported_at = _utc_timestamp(
            getattr(counter_state, "last_reported", counter_state.last_updated),
            "naive_energy_counter_timestamp",
        )
        power_age = (now - grid_reported_at).total_seconds()
        counter_age = (now - counter_updated_at).total_seconds()
        report_age = (now - counter_reported_at).total_seconds()
        if counter_age < 0 or report_age < 0:
            raise ValueError("future_energy_counter_timestamp")
        resolution = entry.options.get("import_energy_resolution_kwh")
        if resolution is not None:
            resolution = float(resolution)
            if not isfinite(resolution) or resolution <= 0:
                raise ValueError("invalid_import_counter_resolution")
        if not 0 <= power_age <= MAX_POWER_AGE_S:
            raise ValueError("stale_grid_power")
        start = _quarter_start(now)
        end = start + QUARTER
        if record is not None and now < record["last_at"]:
            record["valid"] = False
            data.pop(completed_key, None)
            raise ValueError("out_of_order_quarter_sample")
        if (
            same_sources
            and counter_kwh > record["last_counter"]
            and (counter_updated_at < _counter_evidence(record)[0] or counter_updated_at <= record["last_counter_at"])
        ):
            raise ValueError("out_of_order_import_counter")

        counter_reset = same_sources and _advance_counter_evidence(record, (counter_updated_at, counter_kwh))
        observed_loss = record.get("observed_loss_at") if same_sources else None
        broken_opening = observed_loss is not None and start <= observed_loss < end
        expected_kwh = 0.0
        import_seconds = 0.0
        issue = "import_counter_reset" if counter_reset else None
        if not counter_reset and same_sources and counter_kwh == record["last_counter"]:
            expected_kwh = record["expected_kwh"]
            import_seconds = record["import_seconds"]
            gap = (now - record["last_at"]).total_seconds()
            # Positive power is import. Use the lower of two consecutive
            # readings for this check and carry evidence across idle periods
            # and quarter boundaries. Planning keeps its upper envelope.
            import_w = min(grid_w, record["last_w"])
            if 0 < gap <= MAX_SAMPLE_GAP_S and import_w > 0 and record["power_sample_valid"]:
                expected_kwh += import_w * gap / 3600000
                import_seconds += gap
            if import_seconds > COUNTER_REPORT_GRACE_S:
                if resolution is None:
                    issue = "import_counter_resolution_unknown"
                else:
                    threshold = COUNTER_STEP_MARGIN * resolution
                    if expected_kwh > threshold and not isclose(expected_kwh, threshold):
                        issue = (
                            "import_counter_not_reporting" if report_age > COUNTER_REPORT_GRACE_S
                            else "stale_import_counter"
                        )
        if broken_opening and issue is None:
            issue = "observed_quarter_discontinuity"
        provisional = (not broken_opening and issue == "import_counter_resolution_unknown"
                       and report_age <= COUNTER_REPORT_GRACE_S)
        ambiguous_opening = False
        initial_delay_s = (now - start).total_seconds()
        opening_covered = initial_delay_s == 0
        opening_energy_kwh = 0.0
        opening_anchor_at = None

        if record is not None and record["start"] != start:
            # Never leave a completed quarter from an earlier transition
            # visible when the just-finished quarter is incomplete.
            data.pop(completed_key, None)
            # Finalize only an observed, complete, uninterrupted quarter.
            previous_end = record["start"] + QUARTER
            tail_s = (previous_end - record["last_at"]).total_seconds()
            boundary_delay_s = (now - previous_end).total_seconds()
            opening_gap_s = (now - record["last_at"]).total_seconds()
            last_power_reported_at = record.get("last_power_reported_at")
            anchor_report_age_s = (
                (now - last_power_reported_at).total_seconds()
                if isinstance(last_power_reported_at, datetime)
                and last_power_reported_at.tzinfo is not None
                and last_power_reported_at.utcoffset() is not None
                else None
            )
            previous_report_fresh = (
                anchor_report_age_s is not None
                and 0 <= anchor_report_age_s <= MAX_SAMPLE_GAP_S
            )
            boundary_anchor_valid = (
                previous_end == start
                and same_sources
                and record["power_sample_valid"]
                and previous_report_fresh
                and (issue is None or provisional)
                and 0 <= tail_s <= MAX_SAMPLE_GAP_S
                and 0 <= boundary_delay_s <= MAX_SAMPLE_GAP_S
                and tail_s + boundary_delay_s <= MAX_SAMPLE_GAP_S
                and 0 <= opening_gap_s <= MAX_SAMPLE_GAP_S
                and 0 <= initial_delay_s <= MAX_SAMPLE_GAP_S
            )
            if boundary_anchor_valid:
                opening_covered = True
                if initial_delay_s > 0:
                    opening_anchor_at = record["last_at"]
                # Carry only the last pre-boundary value across the opening
                # interval; do not backdate the first post-boundary reading.
                opening_energy_kwh = (
                    record["last_w"] * initial_delay_s / 3600000
                )
            closing_counter = record["last_counter"]
            closing_progress_at = record["last_progress_at"]
            if record["last_counter_at"] < counter_updated_at <= previous_end:
                closing_counter = counter_kwh
                if closing_counter > record["last_counter"]:
                    closing_progress_at = counter_updated_at
            # Fresh but quantized readings leave the boundary delta ambiguous.
            # An observed advance near the end corroborates the power estimate;
            # a frozen counter or a first advance after the end cannot do so.
            power_only = resolution is None and (record["resolution_unverified"] or provisional)
            corroborated = (
                report_age <= COUNTER_REPORT_GRACE_S
                and closing_progress_at is not None
                and 0 <= (previous_end - closing_progress_at).total_seconds()
                <= COUNTER_REPORT_GRACE_S + MAX_SAMPLE_GAP_S
                and closing_counter > record["counter_start"]
            )
            final_kwh = record["integrated_kwh"] + record["last_w"] * tail_s / 3600000
            observed_zero = final_kwh == 0 and closing_counter == record["counter_start"]
            ambiguous_opening = same_sources and power_only and counter_state.last_updated < start
            complete = (
                record["valid"]
                and previous_report_fresh
                and (issue is None or provisional)
                and (not power_only or corroborated or (observed_zero and issue is None))
                and record["opening_covered"]
                and 0 <= tail_s <= MAX_SAMPLE_GAP_S
                and 0 <= boundary_delay_s <= MAX_SAMPLE_GAP_S
                and tail_s + boundary_delay_s <= MAX_SAMPLE_GAP_S
                and counter_kwh >= record["last_counter"]
                and (counter_kwh == record["last_counter"] or
                     counter_updated_at >= record["start"])
            )
            if complete:
                if not power_only:
                    final_kwh = _used_energy(record, closing_counter, final_kwh)
                data[completed_key] = {
                    "start": record["start"].isoformat(),
                    "end": previous_end.isoformat(),
                    "average_kw": final_kwh * 4,
                    "energy_kwh": final_kwh,
                    "estimated": True,
                }
        if record is None or record["start"] != start:
            record = {
                "start": start,
                "import_meter": import_id,
                "grid_meter": grid_id,
                "counter_start": counter_kwh, "last_counter": counter_kwh,
                "last_counter_at": counter_updated_at,
                "last_progress_at": None,
                "last_w": max(0.0, grid_w), "last_at": now,
                "integrated_kwh": opening_energy_kwh,
                "opening_covered": opening_covered,
                "opening_anchor_at": opening_anchor_at,
                "valid": opening_covered and (issue is None or provisional),
                "resolution_unverified": provisional or ambiguous_opening,
            }
            if broken_opening:
                record["observed_loss_at"] = observed_loss
            data[key] = record
        else:
            gap = (now - record["last_at"]).total_seconds()
            hard_issue = (
                issue is not None and not provisional
                and issue not in ("stale_import_counter", "import_counter_not_reporting")
            )
            if (
                gap < 0 or gap > QUARTER.total_seconds()
                or hard_issue
                or (counter_kwh > record["last_counter"] and counter_state.last_updated < start)
            ):
                record["valid"] = False
            elif record["valid"]:
                if gap > MAX_SAMPLE_GAP_S:
                    record["degraded"] = True
                # Upper-envelope approximation between observations. The
                # import counter delta is also used; never add both together.
                record["integrated_kwh"] += (
                    max(0.0, grid_w, record["last_w"]) * gap / 3600000
                )
            record["last_at"] = now
            record["last_w"] = max(0.0, grid_w)
            if counter_kwh > record["last_counter"]:
                record["last_progress_at"] = counter_updated_at
            record["last_counter"] = counter_kwh
            record["last_counter_at"] = max(record["last_counter_at"], counter_updated_at)

        record["last_power_reported_at"] = grid_reported_at
        record["expected_kwh"] = expected_kwh
        record["import_seconds"] = import_seconds
        record["power_sample_valid"] = True
        record["resolution_unverified"] |= provisional
        counter_diagnostics = {
            "energy_age_s": counter_age,
            "energy_report_age_s": report_age,
            "import_counter_resolution_kwh": resolution,
            "import_counter_resolution_status": "unknown" if resolution is None else "configured",
            "expected_import_since_counter_progress_kwh": expected_kwh,
        }
        if issue is not None:
            raise ValueError(issue)
        if not record["opening_covered"]:
            raise ValueError("waiting_for_next_full_quarter")
        if not record["valid"]:
            raise ValueError("quarter_measurement_gap_or_counter_reset")

        used_kwh = _used_energy(record, counter_kwh, record["integrated_kwh"])
        return {
            "status": "valid",
            "grid_w": grid_w,
            "used_kwh": used_kwh,
            "remaining_s": (end - now).total_seconds(),
            "limit_kw": target_kw,
            # Counter timestamps may remain old during genuine zero import.
            # Report the actual age; do not confuse unchanged with unavailable.
            **counter_diagnostics,
            "power_age_s": power_age,
            "forecast_age_s": None,
            "energy_counter_status": "internal_quarter_tracking",
            "quarter_start": start.isoformat(),
            "quarter_end": end.isoformat(),
            "quarter_source": "flux_internal",
            "quarter_estimated": True,
            "quarter_measurement": "conservative_upper_envelope",
            "quarter_degraded": bool(record.get("degraded", False)),
        }
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        # A missing or malformed source sample must not be silently bridged
        # by a later healthy sample within the same quarter.
        record = data.get("flux_quarter_" + entry.entry_id)
        if record is not None and normalized_now is not None:
            current_start = _quarter_start(normalized_now)
            previous_end = record["start"] + QUARTER
            if record["start"] == current_start or (
                previous_end == current_start
                and 0 <= (normalized_now - previous_end).total_seconds() <= MAX_SAMPLE_GAP_S
            ):
                # A bad sample at the boundary also invalidates the quarter
                # being closed; a later good sample must not resurrect it.
                reason = str(exc)
                boundary = record["start"] != current_start
                if reason == "waiting_for_next_full_quarter":
                    pass
                elif reason == "import_counter_resolution_unknown" and provisional:
                    pass
                elif not boundary and _soft_reason(reason):
                    record["degraded"] = True
                else:
                    record["valid"] = False
                    record["power_sample_valid"] = False
                    data.pop("flux_completed_quarter_" + entry.entry_id, None)
        return {"status": "invalid_data", "reason": str(exc),
                "quarter_source": "flux_internal", **counter_diagnostics}
