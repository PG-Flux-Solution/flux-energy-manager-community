"""Tariff calculations, independent of Home Assistant helpers."""
from datetime import datetime
from math import isfinite


def tariff_settings(options):
    defaults = {
        "energy_ct": 15.06, "energy_fixed_month": 6.228,
        "grid_ct": 8.46, "grid_summer_ct": 6.77,
        "grid_fixed_year": 54.0, "meter_year": 28.8,
        "electricity_tax_ct": 0.1, "renewables_ct": 0.583,
        "loss_contribution_ct": 0.037,
        "renewables_fixed_year": 19.02,
        "renewables_grid_fixed_year": 3.796,
        "export_ct": 5.46, "export_vat_factor": 1.0,
        "export_fixed_month": 0.0,
        "export_fee_from": "2027-07-01",
        "export_fee_month": 5.19,
        "vat_pct": 20.0,
    }
    result = {}
    for key, default in defaults.items():
        if key == "export_fee_from":
            result[key] = str(options.get("tariff_" + key, default))
            continue
        value = float(options.get("tariff_" + key, default))
        if not isfinite(value) or value < 0:
            raise ValueError("invalid_tariff_" + key)
        result[key] = value
    return result


def summer_low(now):
    local = now
    return 4 <= local.month <= 9 and 10 <= local.hour < 16


def tariff_rate(now, settings):
    grid = settings["grid_summer_ct"] if summer_low(now) else settings["grid_ct"]
    vat = 1 + settings["vat_pct"] / 100
    variable_net_ct = (
        grid + settings["electricity_tax_ct"] +
        settings["renewables_ct"] + settings["loss_contribution_ct"]
    ) * vat
    return {
        "energy_ct_kwh": settings["energy_ct"],
        "network_and_levies_ct_kwh": round(variable_net_ct, 5),
        "total_ct_kwh": round(settings["energy_ct"] + variable_net_ct, 5),
        "export_ct_kwh": settings["export_ct"] * settings["export_vat_factor"],
        "summer_low": summer_low(now),
    }


def fixed_monthly(settings, now):
    vat = 1 + settings["vat_pct"] / 100
    network = (
        settings["grid_fixed_year"] + settings["meter_year"]
        + settings["renewables_fixed_year"]
        + settings["renewables_grid_fixed_year"]
    ) / 12 * vat
    fee = settings["export_fixed_month"]
    if now.date() >= datetime.fromisoformat(settings["export_fee_from"]).date():
        fee += settings["export_fee_month"] * vat
    return round(settings["energy_fixed_month"] + network + fee, 4)
