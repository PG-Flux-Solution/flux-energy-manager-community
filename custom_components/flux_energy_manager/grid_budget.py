"""Shared current-quarter accounting for display and advisory backends."""

from dataclasses import dataclass
from math import isfinite


PLANNING_MARGIN_KWH = 0.01


@dataclass(frozen=True)
class GridBudget:
    limit_kw: float
    remaining_s: float
    estimate_kwh: float | None
    upper_kwh: float | None
    reserve_w: float
    margin_kwh: float
    reservation_status: str

    @property
    def approval_eligible(self):
        return self.upper_kwh is not None and self.reservation_status == "clear"

    @property
    def planning_used_kwh(self):
        return self.upper_kwh if self.upper_kwh is not None else self.estimate_kwh

    @property
    def reserved_kwh(self):
        return self.margin_kwh + self.reserve_w * self.remaining_s / 3_600_000

    def remaining(self, used):
        if used is None or self.reservation_status == "blocked":
            return None
        return max(0.0, self.limit_kw / 4 - used - self.reserved_kwh)

    def attributes(self):
        safe = self.remaining(self.upper_kwh) if self.approval_eligible else None
        heuristic = self.remaining(self.estimate_kwh)
        return {
            "safe_remaining_kwh": safe,
            "safe_allowed_kw": safe * 3600 / self.remaining_s if safe is not None and self.remaining_s else None,
            "heuristic_remaining_kwh": heuristic,
            "heuristic_allowed_kw": heuristic * 3600 / self.remaining_s
            if heuristic is not None and self.remaining_s else None,
            "remaining": safe if safe is not None else heuristic,
            "budget_quality": ("blocked" if self.reservation_status == "blocked" else
                               "proven_as_of" if safe is not None else
                               "heuristic" if heuristic is not None else "unknown"),
            "reservation_status": self.reservation_status,
            "reserved_kwh": self.reserved_kwh,
            "remaining_seconds": self.remaining_s,
        }


def grid_budget(limit_kw, remaining_s, estimate_kwh, upper_kwh, *, reserve_w=0,
                margin_kwh=0, reservation_status="clear"):
    limit, remaining, reserve, margin = map(float, (limit_kw, remaining_s, reserve_w, margin_kwh))
    estimate = None if estimate_kwh is None else float(estimate_kwh)
    upper = None if upper_kwh is None else float(upper_kwh)
    if (not all(isfinite(v) and v >= 0 for v in (limit, remaining, reserve, margin, estimate, upper) if v is not None)
            or limit == 0 or remaining > 900 or reservation_status not in ("clear", "blocked", "unknown")):
        raise ValueError("invalid_grid_budget")
    return GridBudget(limit, remaining, estimate, upper, reserve, margin, reservation_status)
