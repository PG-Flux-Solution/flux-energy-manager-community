"""Opt-in Austrian SNE-G-V rules. Regional prices and amendments are input data."""

from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, localcontext

from .grid_tariff import CALCULATION, DemandTerms, PriceStatus, Window, quantity, utc


LEGAL_BASIS = "BGBl. II Nr. 299/2026"
START = date(2027, 1, 1)
WINAP_START = date(2027, 10, 1)
DEFAULT_SWITCH = date(2027, 12, 1)
SNAP = Window("snap", frozenset(range(4, 10)), time(10), time(16))
WINAP = Window("winap", frozenset((10, 11, 12, 1, 2, 3)), time(23), time(5))
ZERO = Decimal(0)
UNSUPPORTED = DemandTerms("unsupported", None)
STANDARD_CONNECTIONS = ("metered", "legacy_unmetered", "small_metered", "small_unmetered", "interruptible")
NE7_TIERS = ("demand", "demand_above_10")


@dataclass(frozen=True)
class RegionalSwitch:
    area: str
    first_regular_day: date
    known_at: datetime
    revision: str
    status: PriceStatus
    source: str
    legal_basis: str | None = None

    def __post_init__(self):
        object.__setattr__(self, "known_at", utc(self.known_at))
        object.__setattr__(self, "status", PriceStatus(self.status))
        if (not START <= self.first_regular_day <= date(2028, 7, 1)
                or not self.area or not self.revision or not self.source
                or self.status == PriceStatus.MANUAL
                or self.status == PriceStatus.PUBLISHED and not self.legal_basis):
            raise ValueError("invalid_regional_switch")


@dataclass(frozen=True)
class AustrianRules:
    timed_work_measured: bool
    agreed_kw: Decimal | None = None
    flexible_kw: Decimal = ZERO
    small_unmetered_kw: Decimal | None = None
    switches: tuple[RegionalSwitch, ...] = ()
    revision = LEGAL_BASIS + "/flux-calendar-v1"
    round_billing_quantities = True

    def __post_init__(self):
        object.__setattr__(self, "switches", tuple(self.switches))
        for name in ("agreed_kw", "flexible_kw", "small_unmetered_kw"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, quantity(value))
        if (self.flexible_kw and (self.agreed_kw is None or self.flexible_kw > self.agreed_kw)
                or self.small_unmetered_kw is not None and self.small_unmetered_kw > 2):
            raise ValueError("invalid_connection_power")

    def switch(self, area, as_of, simulation=False):
        """Return the selected amendment, if any, with its source and revision."""
        candidates = [row for row in self.switches if row.area == area and row.known_at <= utc(as_of)
                      and (simulation or row.status == PriceStatus.PUBLISHED)]
        if not candidates:
            return None
        key = lambda row: (row.status == PriceStatus.DRAFT, row.known_at)
        top = max(map(key, candidates))
        latest = {row for row in candidates if key(row) == top}
        if len(latest) != 1:
            raise ValueError("conflicting_regional_switches")
        return latest.pop()

    def _transition(self, scope, local, as_of, simulation):
        change = self.switch(scope.area, as_of, simulation)
        return scope.level == 7 and local.date() < (change.first_regular_day if change else DEFAULT_SWITCH)

    def work_component(self, scope, local, as_of, simulation):
        if scope.country != "AT" or local.date() < START or not 1 <= scope.level <= 7:
            return None
        if scope.connection == "interruptible" and local.year < 2030:
            return "work_interruptible"
        if scope.connection not in STANDARD_CONNECTIONS:
            return None
        component = "work"
        if scope.level == 7 and self.timed_work_measured:
            if SNAP.matches(local):
                component = "snap"
            elif local.date() >= WINAP_START and WINAP.matches(local):
                component = "winap"
        if scope.connection == "legacy_unmetered" and self._transition(scope, local, as_of, simulation):
            return component + "_transition"
        return component

    def demand_terms(self, scope, local, as_of, simulation):
        if scope.country != "AT" or local.date() < START or not 1 <= scope.level <= 7:
            return UNSUPPORTED
        if scope.connection == "interruptible" and local.year < 2030:
            return DemandTerms("linear", ZERO, ("demand_interruptible",))
        if scope.connection not in STANDARD_CONNECTIONS:
            return UNSUPPORTED
        if scope.level < 7:
            with localcontext(CALCULATION):
                minimum = (self.agreed_kw - self.flexible_kw) * Decimal(".2") if self.agreed_kw is not None else None
            if scope.connection in ("metered", "interruptible"):
                return DemandTerms("linear", minimum, ("demand",))
            return UNSUPPORTED
        if self._transition(scope, local, as_of, simulation):
            if scope.connection == "legacy_unmetered":
                return DemandTerms("flat", ZERO, ("flat",))
            return DemandTerms("linear", ZERO, ("demand_transition",))
        if scope.connection == "small_unmetered":
            return DemandTerms("rated_tiered", self.small_unmetered_kw, NE7_TIERS, Decimal(10))
        minimum = ZERO if scope.connection == "small_metered" else Decimal(2)
        return DemandTerms("tiered", minimum, NE7_TIERS, Decimal(10))


@dataclass(frozen=True)
class PeakYear:
    year: int
    monthly_kw: tuple[tuple[int, Decimal], ...]
    complete: bool
    source: str
    revision: str
    no_pre_2027_measurements: bool = False

    def __post_init__(self):
        values = tuple(sorted((month, quantity(kw)) for month, kw in self.monthly_kw))
        if (self.year not in (2026, 2027) or not self.source or not self.revision
                or any(not 1 <= month <= 12 for month, _ in values)
                or len({month for month, _ in values}) != len(values)
                or self.no_pre_2027_measurements and (self.year != 2026 or values)):
            raise ValueError("invalid_peak_evidence")
        object.__setattr__(self, "monthly_kw", values)


@dataclass(frozen=True)
class BestandResult:
    power_kw: Decimal | None
    issue: str | None
    evidence: PeakYear | None = None


def existing_connection_power(scope, *, established_on, agreed_on_2026_end_kw, history=(),
                              contracted_on=None, import_connection=True):
    """Evaluate § 34 against one selected revision per calendar year."""
    if (scope.country != "AT" or scope.level != 7 or not import_connection
            or scope.connection in ("small_metered", "small_unmetered", "interruptible")):
        return BestandResult(None, "not_applicable")
    dates = tuple(day for day in (established_on, contracted_on) if day is not None)
    if not dates or min(dates) >= START and len(dates) < 2:
        return BestandResult(None, "missing_connection_evidence")
    if min(dates) >= START:
        return BestandResult(None, "not_applicable")
    history = tuple(history)
    years = {row.year: row for row in history}
    if len(years) != len(history):
        raise ValueError("conflicting_peak_evidence")
    year = years.get(2026)
    if year is not None and year.no_pre_2027_measurements:
        year = years.get(2027)
    if agreed_on_2026_end_kw is None or year is None or not year.complete or len(year.monthly_kw) < 2:
        return BestandResult(None, "incomplete_historical_evidence", year)
    a, b = sorted((kw for _, kw in year.monthly_kw), reverse=True)[:2]
    with localcontext(CALCULATION):
        return BestandResult(max(Decimal(10), quantity(agreed_on_2026_end_kw), (a + b) / 2), None, year)
