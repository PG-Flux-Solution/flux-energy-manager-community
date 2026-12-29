"""Pure, read-only washer cycle detection; no Home Assistant service calls."""

from dataclasses import dataclass
from math import isfinite


@dataclass(frozen=True)
class WasherCycle:
    status: str = "off"  # off, running, finished
    start_candidate_s: float | None = None
    started_s: float | None = None
    finish_candidate_s: float | None = None


def update_cycle(cycle: WasherCycle, watts, now_s: float, *,
                 start_w: float = 10.0, start_confirm_s: float = 120.0,
                 finish_w: float = 4.0, finish_confirm_s: float = 300.0,
                 min_runtime_s: float = 2700.0) -> WasherCycle:
    """Update with a timestamp in seconds on one monotonic timeline.

    A reading below 4 W is required (strictly less than).
    Invalid samples interrupt candidate timers, without declaring completion.
    Finished remains latched until a new start is confirmed.
    """
    if not isfinite(now_s):
        raise ValueError("invalid_timestamp")
    try:
        power = float(watts)
    except (TypeError, ValueError):
        power = float("nan")
    if not isfinite(power) or power < 0:
        return WasherCycle(cycle.status, None if cycle.status == "off" else cycle.start_candidate_s,
                           cycle.started_s, None)
    if cycle.status == "finished":
        if not isfinite(power) or power <= start_w:
            return WasherCycle("finished", None, cycle.started_s, None)
        since = cycle.start_candidate_s if cycle.start_candidate_s is not None and now_s >= cycle.start_candidate_s else now_s
        if now_s - since >= start_confirm_s:
            return WasherCycle("running", None, since, None)
        return WasherCycle("finished", since, cycle.started_s, None)
    if cycle.status == "off":
        if power <= start_w:
            return WasherCycle()
        since = cycle.start_candidate_s if cycle.start_candidate_s is not None and now_s >= cycle.start_candidate_s else now_s
        if now_s - since >= start_confirm_s:
            return WasherCycle("running", None, since, None)
        return WasherCycle("off", since, None, None)
    if cycle.status != "running" or cycle.started_s is None:
        raise ValueError("invalid_cycle")
    if now_s < cycle.started_s:
        raise ValueError("non_monotonic_timestamp")
    if now_s - cycle.started_s < min_runtime_s or power >= finish_w:
        return WasherCycle("running", None, cycle.started_s, None)
    since = cycle.finish_candidate_s if cycle.finish_candidate_s is not None and now_s >= cycle.finish_candidate_s else now_s
    if now_s - since >= finish_confirm_s:
        return WasherCycle("finished", None, cycle.started_s, since)
    return WasherCycle("running", None, cycle.started_s, since)
