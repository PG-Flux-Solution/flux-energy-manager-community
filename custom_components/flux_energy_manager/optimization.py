"""Read-only planning with a conservative grid budget and separate estimates."""
from dataclasses import replace
from datetime import timedelta

from .planning_inputs import DEFAULT_HORIZON_HOURS, MAX_HORIZON_HOURS, candidate_starts, demand_delta, prepare_planning

_ADVICE = {
    "selected_pv_priority": ("Lower estimated grid import among feasible starts.",
                            "Unter den passenden Startzeiten ist der geschätzte Netzbezug am geringsten."),
    "selected_peak_priority": ("Lower estimated increase in monthly peak among feasible starts.",
                              "Unter den passenden Startzeiten steigt die geschätzte Monatsspitze am wenigsten."),
    "selected_balanced": ("Selected by estimated cost, grid import and monthly peak.",
                          "Ausgewählt nach geschätzten Kosten, Netzbezug und Monatsspitze."),
    "no_grid_safe_window": ("No complete run fits the horizon and quarter-hour grid limit.",
                            "Keine vollständige Laufzeit passt zum Horizont und zur Viertelstunden-Netzgrenze."),
    "device_data_unverified": ("Current device readiness could not be verified.",
                               "Der aktuelle Gerätezustand reicht für eine Startempfehlung nicht aus."),
    "device_running": ("The device is already running.", "Das Gerät läuft bereits."),
    "logical_device_already_planned": ("Another profile already represents this consumer in the plan.",
                                       "Ein anderes Profil repr?sentiert diesen Verbraucher bereits im Plan."),
    "invalid_device": ("Device power or duration is invalid.", "Geräteleistung oder Laufzeit ist ungültig."),
    "battery_data_unavailable": ("Battery readings or the configured power sign are unverified.",
                                "Batteriemesswerte oder das konfigurierte Leistungsvorzeichen sind ungültig."),
    "battery_below_reserve": ("Battery charge is below the configured reserve.",
                             "Der Batterieladestand liegt unter der eingestellten Reserve."),
    "grid_sign_unverified": ("Grid export could not be confirmed by local measurements.",
                             "Die Netzeinspeisung konnte mit den vorhandenen Messwerten nicht bestätigt werden."),
    "pv_or_house_data_unavailable": ("Current PV or household readings are missing or unsuitable.",
                                     "Aktuelle Werte für PV oder Hausverbrauch fehlen oder sind ungeeignet."),
    "power_balance_inconsistent": ("Grid power does not match the measured power balance. Check signs and sensors.",
                                   "Die Netzleistung passt nicht zur Leistungsbilanz. Prüfe Vorzeichen und Sensoren."),
    "forecast_covered": ("The run is covered by PV forecast intervals.",
                         "PV-Prognoseintervalle decken die Laufzeit ab."),
    "partial_forecast": ("Only part of the run is covered by the PV forecast.",
                         "Die PV-Prognose deckt nur einen Teil der Laufzeit ab."),
    "conservative": ("No forecast credit. Current solar readings may inform the first five minutes.",
                     "Kein Prognosekredit. Aktuelle PV-Werte können die ersten fünf Minuten der Schätzung beeinflussen."),
    "measured": ("Based on current measurements.", "Beruht auf aktuellen Messwerten."),
    "heuristic_only": ("Informational estimate. The precision budget is unverified.",
                       "Informative Schätzung. Das Präzisionsbudget ist nicht verifiziert."),
    "shared_budget_reserved": ("An active reservation or unresolved operation blocks the grid budget.",
                               "Eine Reservierung oder ein ungeklärter Vorgang sperrt das Netzbudget."),
    "precision_budget_unverified": ("A proven bound for the elapsed grid import is missing.",
                                    "Für den bisherigen Netzbezug fehlt eine nachweisbare Obergrenze."),
    "precision_measurement_unavailable": ("The precision measurements are incomplete or stale.",
                                          "Die Präzisionsmesswerte sind unvollständig oder veraltet."),
    "precision_open_delta": ("A late counter increment could not be assigned to one quarter-hour.",
                             "Eine Zählernachmeldung lässt sich keiner einzelnen Viertelstunde zuordnen."),
    "plan_changed": ("The measurement or device basis changed. A new plan is required.",
                     "Die Mess- oder Gerätegrundlage hat sich geändert. Ein neuer Plan ist erforderlich."),
    "grid_budget_sufficient": ("The modeled load fits the remaining grid budget.",
                               "Die modellierte Last passt in das verbleibende Netzbudget."),
    "grid_budget_exceeded": ("The modeled load could exceed the quarter-hour limit.",
                             "Die modellierte Last könnte das Viertelstundenlimit überschreiten."),
    "selected_joint_milp": ("Selected by the verified joint mathematical plan.",
                            "Durch den geprüften gemeinsamen mathematischen Plan ausgewählt."),
}


def advice_text(reason, language):
    fallback = ("The available data do not support a start recommendation.",
                "Die verfügbaren Daten reichen für eine Startempfehlung nicht aus.")
    return _ADVICE.get(reason, fallback)[str(language).lower().startswith("de")]


def _candidate(device_w, start, end, intervals, months, references, model_kwh, gross_w):
    imports = {}
    energy = solar = cost = coverage = 0.0
    for interval in intervals:
        if interval.start >= end:
            break
        duration = min(end, interval.end) - max(start, interval.start)
        if duration <= 0:
            continue
        device_kwh = device_w * duration / 3600000
        spare_w = max(0.0, interval.pv_w - gross_w - interval.load_w)
        solar_kwh = min(device_w, spare_w) * duration / 3600000
        import_kwh = device_kwh - solar_kwh
        imports[interval.quarter] = imports.get(interval.quarter, 0.0) + import_kwh
        energy += import_kwh
        solar += solar_kwh
        cost += (import_kwh * interval.buy_ct + solar_kwh * interval.sell_ct) / 100
        if interval.forecast:
            coverage += duration

    peaks = {}
    for quarter, added in imports.items():
        month = months[quarter]
        peaks[month] = max(peaks.get(month, 0.0), (model_kwh[quarter] + added) * 4)
    increase = sum(max(0.0, peak - references[month]) for month, peak in peaks.items())
    return energy, solar, cost, coverage, increase, peaks, imports


def _score(strategy, start, estimate, financial=None, peak_shaving=True):
    imported, _, cost, _, peak_increase, _, _ = estimate
    cost += financial or 0.
    if not peak_shaving:
        peak_increase = 0.
    if strategy == "pv_priority":
        return imported, peak_increase, cost, start
    if strategy == "peak_priority":
        return peak_increase, imported, cost, start
    # Explicit weights in estimated EUR per kWh / kW. They express a
    # preference and do not represent an electricity tariff.
    return cost + 0.10 * imported + 0.05 * peak_increase, start


def optimize(snapshot, profiles, activities, *, now, settings, battery, live=None,
             forecast_points=(), month_peaks=None, horizon_hours=DEFAULT_HORIZON_HOURS,
             reserve_w=200, strategy="balanced", grid_tariff_options=None):
    """Compare discrete starts and reserve both headroom and supply in priority order."""
    try:
        data = prepare_planning(
            snapshot, profiles, activities, now=now, settings=settings, battery=battery,
            live=live, forecast_points=forecast_points, month_peaks=month_peaks,
            horizon_hours=horizon_hours, reserve_w=reserve_w, strategy=strategy,
            grid_tariff_options=grid_tariff_options,
        )
    except ValueError as exc:
        return {"status": "invalid_data", "reason": exc.args[0], "devices": []}
    return optimize_prepared(data)


class PlanningCancelled(Exception):
    """A display calculation lost its publication fence."""


def optimize_prepared(data, *, selected_starts=None, cancelled=None, logical_devices=None):
    """Render the heuristic or an independently verified fixed joint assignment."""
    now = data.local_time
    strategy = data.strategy
    origin = data.origin
    intervals = list(data.intervals)
    months = data.months
    limit = data.limit_kw
    gross = data.gross_w
    hard = list(data.base_quarter_kwh)
    model = [0.0] * len(hard)
    model[0] = data.used_kwh
    for interval in intervals:
        model[interval.quarter] += max(0.0, gross - interval.pv_w) * (interval.end - interval.start) / 3600000
    month_peaks = dict(data.month_peaks)
    informational = data.budget_quality in ("heuristic_only", "legacy_fallback")

    recommendations = []
    occupied_devices = set()
    logical_devices = logical_devices or {}
    for item in data.devices:
        if cancelled is not None and cancelled():
            raise PlanningCancelled
        device_id = item.id
        activity = item.activity
        row = {"device": device_id, "start_in_s": None, "status": "no_slot"}
        if activity != "idle":
            recommendations.append({**row, "reason": "device_running" if activity == "running" else "device_data_unverified",
                                    "data_quality": "insufficient" if activity != "running" else "measured"})
            continue
        logical_id = logical_devices.get(device_id)
        if logical_id is not None and logical_id in occupied_devices:
            recommendations.append({**row, "reason": "logical_device_already_planned", "data_quality": "conservative"})
            continue
        watts, duration = item.watts, item.duration_s
        if watts is None or duration is None:
            recommendations.append({**row, "reason": "invalid_device", "data_quality": "insufficient"})
            continue
        references = {month: (month_peaks or {}).get(month, 0.0) for month in set(months)}
        for month, energy in zip(months, model):
            references[month] = max(references[month], energy * 4)
        best = None
        count = 0
        earliest_safe = None
        for start, end, overlap in candidate_starts(data, item):
            if cancelled is not None and cancelled():
                raise PlanningCancelled
            if selected_starts is not None and selected_starts.get(device_id) != start:
                continue
            if any(hard[q] + added > limit / 4 for q, added in overlap.items()):
                continue
            earliest_safe = start if earliest_safe is None else min(earliest_safe, start)
            estimate = _candidate(watts, start, end, intervals, months, references, model, gross)
            financial = demand_delta(data, estimate[5], references)
            rank = _score(strategy, start, estimate, financial, data.peak_shaving)
            if best is None or rank < best[0]:
                best = rank, start, end, overlap, estimate
            count += 1
        if best is None:
            recommendations.append({**row, "reason": "no_grid_safe_window", "data_quality": "conservative"})
            continue

        if logical_id is not None:
            occupied_devices.add(logical_id)
        _, start, end, overlap, estimate = best
        imported, solar, cost, coverage, increase, peaks, imports = estimate
        for quarter, added in overlap.items():
            hard[quarter] += added
            model[quarter] += imports[quarter]
        occupied = []
        for interval in intervals:
            if start <= interval.start < end:
                if interval.end > end:
                    occupied.append(replace(interval, end=end, load_w=interval.load_w + watts))
                    occupied.append(replace(interval, start=end))
                else:
                    occupied.append(replace(interval, load_w=interval.load_w + watts))
            else:
                occupied.append(interval)
        intervals = occupied
        quality = "conservative"
        if coverage:
            quality = "forecast_covered" if coverage >= duration - 1e-6 else "partial_forecast"
        recommendations.append({
            **row, "start_in_s": start, "status": "scenario_possible",
            "candidate_count": count, "selection": strategy,
            "earliest_safe": selected_starts is None and start == earliest_safe,
            "data_quality": "heuristic_only" if informational else quality,
            "reason": "selected_" + strategy if selected_starts is None else "selected_joint_milp",
            "window_start_at": (origin + timedelta(seconds=start)).astimezone(now.tzinfo).isoformat(),
            "window_end_at": (origin + timedelta(seconds=end)).astimezone(now.tzinfo).isoformat(),
            "grid_import_kwh": round(imported, 5), "pv_use_kwh": round(solar, 5),
            "economic_cost_eur": round(cost, 5) if data.tariff_prices_available else None,
            **({"tariff_revision": data.tariff_revision,
                "tariff_price_status": "known" if data.tariff_prices_available else "incomplete",
                "estimated_incremental_demand_eur": demand_delta(data, peaks, references)}
               if data.tariff_revision is not None else {}),
            "forecast_coverage_pct": round(100 * coverage / duration, 1),
            "estimated_monthly_peak_increase_kw": round(increase, 4),
            "estimated_affected_quarter_peak_by_month_kw": {key: round(value, 4) for key, value in peaks.items()},
        })

    quarter_kw = [round(value * 4, 4) for value in hard]
    headroom = [round(limit - value, 4) for value in quarter_kw]
    return {
        "status": "scenario", "devices": recommendations, "quarter_kw": quarter_kw,
        **({"budget_quality": data.budget_quality} if data.measurement_revision is not None or informational else {}),
        "reserve_kw": headroom, "current_reserve_kw": headroom[0], "minimum_reserve_kw": min(headroom),
        "peak_quarter_kw": max(quarter_kw), "peak_utilization_pct": round(max(quarter_kw) / limit * 100, 2),
    }
