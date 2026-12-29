"""Immutable tariff evidence and deterministic pricing, independent of HA."""

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Context, Decimal, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext
from enum import StrEnum
from zoneinfo import ZoneInfo


class PriceStatus(StrEnum):
    DRAFT = "draft"
    PUBLISHED = "published"
    MANUAL = "manual"


CALCULATION = Context(prec=40, rounding=ROUND_HALF_EVEN)


def utc(stamp):
    if stamp.utcoffset() is None:
        raise ValueError("naive_timestamp")
    return stamp.astimezone(timezone.utc)


def quantity(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise ValueError("decimal_input_required")
    value = Decimal(value)
    if not value.is_finite() or value < 0:
        raise ValueError("invalid_quantity")
    return value


@dataclass(frozen=True)
class Money:
    net: Decimal
    gross: Decimal

    def __add__(self, other):
        return Money(CALCULATION.add(self.net, other.net), CALCULATION.add(self.gross, other.gross))


@dataclass(frozen=True)
class Price:
    amount: Decimal
    unit: str
    vat_percent: Decimal
    tax_included: bool = False

    def __post_init__(self):
        object.__setattr__(self, "amount", quantity(self.amount))
        object.__setattr__(self, "vat_percent", quantity(self.vat_percent))
        if self.unit not in ("cent/kWh", "EUR/kWh", "cent/kW/month", "EUR/kW/month",
                             "cent/MW/month", "EUR/point/month"):
            raise ValueError("unsupported_price_unit")

    def charge(self, value, basis):
        units = {"energy": ("cent/kWh", "EUR/kWh"),
                 "demand": ("cent/kW/month", "EUR/kW/month", "cent/MW/month"),
                 "flat": ("EUR/point/month",)}
        if self.unit not in units[basis]:
            raise ValueError("price_unit_mismatch")
        with localcontext(CALCULATION):
            divisor = 100000 if self.unit == "cent/MW/month" else 100 if self.unit.startswith("cent/") else 1
            subtotal = self.amount * quantity(value) / divisor
            vat = 1 + self.vat_percent / 100
            return Money(subtotal / vat, subtotal) if self.tax_included else Money(subtotal, subtotal * vat)


@dataclass(frozen=True)
class Scope:
    country: str
    area: str
    level: int
    connection: str


@dataclass(frozen=True)
class Version:
    scope: Scope
    component: str
    valid_from: datetime
    valid_to: datetime | None
    known_at: datetime
    revision: str
    status: PriceStatus
    source: str
    price: Price
    legal_basis: str | None = None

    def __post_init__(self):
        object.__setattr__(self, "status", PriceStatus(self.status))
        for name in ("valid_from", "valid_to", "known_at"):
            stamp = getattr(self, name)
            if stamp is not None:
                object.__setattr__(self, name, utc(stamp))
        if (self.valid_to is not None and self.valid_from >= self.valid_to
                or not self.revision or not self.source
                or self.status == PriceStatus.PUBLISHED and not self.legal_basis):
            raise ValueError("invalid_tariff_version")


@dataclass(frozen=True)
class TariffBook:
    versions: tuple[Version, ...]

    def __post_init__(self):
        object.__setattr__(self, "versions", tuple(self.versions))

    def eligible(self, scope, as_of, simulation):
        as_of = utc(as_of)
        return tuple(row for row in self.versions if row.scope == scope and row.known_at <= as_of
                     and (simulation or row.status != PriceStatus.DRAFT))

    def resolve(self, scope, component, at, as_of, *, simulation=False):
        return resolve(self.eligible(scope, as_of, simulation), component, utc(at))


def resolve(versions, component, at):
    rows = [row for row in versions if row.component == component and row.valid_from <= at
            and (row.valid_to is None or at < row.valid_to)]
    if not rows:
        return None
    priority = {PriceStatus.MANUAL: 2, PriceStatus.DRAFT: 1, PriceStatus.PUBLISHED: 0}
    key = lambda row: (priority[row.status], row.known_at)
    latest = max(map(key, rows))
    selected = {row for row in rows if key(row) == latest}
    if len(selected) != 1:
        raise ValueError("conflicting_tariff_versions")
    return selected.pop()


@dataclass(frozen=True)
class Window:
    component: str
    months: frozenset[int]
    start: time
    end: time

    def __post_init__(self):
        object.__setattr__(self, "months", frozenset(self.months))
        if (not self.months or not self.months <= set(range(1, 13)) or self.start == self.end
                or any(clock.tzinfo or clock.second or clock.microsecond for clock in (self.start, self.end))):
            raise ValueError("invalid_tariff_window")

    def matches(self, local):
        clock = local.time()
        if self.start < self.end:
            return local.month in self.months and self.start <= clock < self.end
        anchor = local.date() - timedelta(days=clock < self.end)
        return anchor.month in self.months and (clock >= self.start or clock < self.end)


@dataclass(frozen=True)
class DemandTerms:
    mode: str
    minimum_kw: Decimal | None = Decimal(0)
    components: tuple[str, ...] = ()
    tier_kw: Decimal | None = None


@dataclass(frozen=True)
class ManualRules:
    windows: tuple[Window, ...] = ()
    minimum_kw: Decimal = Decimal(0)
    demand_mode: str = "none"
    revision: str = "manual-v1"

    def __post_init__(self):
        object.__setattr__(self, "windows", tuple(self.windows))
        object.__setattr__(self, "minimum_kw", quantity(self.minimum_kw))
        if self.demand_mode not in ("none", "flat", "linear"):
            raise ValueError("invalid_manual_demand_mode")

    def work_component(self, scope, local, as_of, simulation):
        matches = [window.component for window in self.windows if window.matches(local)]
        if len(matches) > 1:
            raise ValueError("overlapping_tariff_windows")
        return matches[0] if matches else "work"

    def demand_terms(self, scope, local, as_of, simulation):
        components = {"none": (), "linear": ("demand",), "flat": ("flat",)}
        return DemandTerms(self.demand_mode, self.minimum_kw, components[self.demand_mode])


@dataclass(frozen=True)
class EnergyInterval:
    start: datetime
    end: datetime
    kwh: Decimal | None
    revision: str

    def __post_init__(self):
        object.__setattr__(self, "start", utc(self.start))
        object.__setattr__(self, "end", utc(self.end))
        if not self.start < self.end <= self.start + timedelta(days=1):
            raise ValueError("invalid_energy_interval")
        if self.kwh is not None:
            object.__setattr__(self, "kwh", quantity(self.kwh))


@dataclass(frozen=True)
class WorkResult:
    amount: Money | None
    allocated_kwh: Decimal
    unallocated: tuple[EnergyInterval, ...]
    prices: tuple[Version, ...]
    measurements: tuple[EnergyInterval, ...]
    rule_revision: str
    simulation: bool
    forecast: bool


def _edges(start, end, versions):
    return {start, *(edge for row in versions for edge in (row.valid_from, row.valid_to)
                     if edge is not None and start < edge < end)}


def work_cost(book, rules, scope, zone, intervals, *, as_of, simulation=False):
    """Price disjoint measured spans. Leave indivisible boundary deltas open."""
    zone = ZoneInfo(zone)
    as_of = utc(as_of)
    versions = book.eligible(scope, as_of, simulation)
    rows = tuple(sorted(set(intervals), key=lambda row: (row.start, row.end)))
    if any(left.end > right.start for left, right in zip(rows, rows[1:])):
        raise ValueError("overlapping_energy_intervals")
    totals, missing = {}, []
    for row in rows:
        points = _edges(row.start, row.end, versions)
        mark = row.start.replace(second=0, microsecond=0) + timedelta(minutes=1)
        while mark < row.end:
            points.add(mark)
            mark += timedelta(minutes=1)
        contexts = set()
        for point in points:
            local = point.astimezone(zone)
            component = rules.work_component(scope, local, as_of, simulation)
            price = None if component is None else resolve(versions, component, point)
            contexts.add((local.year, local.month, component, price))
        if row.kwh is None or len(contexts) != 1 or next(iter(contexts))[-1] is None:
            missing.append(row)
            continue
        context = contexts.pop()
        totals[context] = CALCULATION.add(totals.get(context, Decimal(0)), row.kwh)
    money = Money(Decimal(0), Decimal(0))
    for (_, _, _, version), energy in sorted(totals.items(), key=lambda item: repr(item[0])):
        if getattr(rules, "round_billing_quantities", False):
            energy = energy.quantize(Decimal(1), rounding=ROUND_HALF_UP, context=CALCULATION)
        money += version.price.charge(energy, "energy")
    with localcontext(CALCULATION):
        return WorkResult(money if totals else None, sum(totals.values(), Decimal(0)), tuple(missing),
                          tuple(sorted({key[-1] for key in totals}, key=repr)), rows, rules.revision, simulation,
                          any(row.end > as_of for row in rows))


@dataclass(frozen=True)
class DemandResult:
    mode: str
    observed_peak_kw: Decimal | None
    billed_kw: Decimal | None
    demand: Money | None
    flat: Money | None
    prices: tuple[Version, ...]
    issue: str | None
    rule_revision: str
    simulation: bool
    measurement_revision: str | None
    basis: tuple
    forecast: bool


def demand_cost(book, rules, scope, zone, first_day, end_day, peak_kw, *, as_of,
                complete, simulation=False, measurement_revision=None):
    """Evaluate one evidenced contract segment in a local billing month."""
    days = monthrange(first_day.year, first_day.month)[1]
    month_end = first_day.replace(day=days) + timedelta(days=1)
    if not first_day < end_day <= month_end:
        raise ValueError("invalid_billing_segment")
    peak = quantity(peak_kw) if peak_kw is not None else None
    zone = ZoneInfo(zone)
    as_of = utc(as_of)
    start, end = (utc(datetime.combine(day, time(), zone)) for day in (first_day, end_day))
    versions = book.eligible(scope, as_of, simulation)
    contexts = set()
    points = _edges(start, end, versions)
    points.update(utc(datetime.combine(first_day + timedelta(days=offset), time(), zone))
                  for offset in range(1, (end_day - first_day).days))
    for point in points:
        terms = rules.demand_terms(scope, point.astimezone(zone), as_of, simulation)
        contexts.add((terms, tuple(resolve(versions, key, point) for key in terms.components)))
    metadata = (rules.revision, simulation, measurement_revision,
                (scope, zone.key, first_day, end_day, rules), end > as_of)
    if len(contexts) != 1:
        return DemandResult("mixed", peak, None, None, None, (), "ambiguous_billing_segment", *metadata)
    terms, rates = contexts.pop()
    mode, minimum = terms.mode, terms.minimum_kw
    prices = tuple(rate for rate in rates if rate is not None)
    issue = ("unsupported_or_missing_rule" if mode == "unsupported" or minimum is None
             else "missing_price" if len(prices) != len(rates)
             else "incomplete_peak" if mode in ("linear", "tiered")
             and (peak is None or not complete)
             else None)
    if issue:
        return DemandResult(mode, peak, None, None, None, prices, issue, *metadata)
    with localcontext(CALCULATION):
        fraction = Decimal((end_day - first_day).days) / days
        if mode == "none":
            return DemandResult(mode, peak, None, None, None, (), None, *metadata)
        if mode == "flat":
            return DemandResult(mode, peak, None, None, rates[0].price.charge(fraction, "flat"), prices, None, *metadata)
        billed = minimum if mode == "rated_tiered" else max(peak, minimum)
        if getattr(rules, "round_billing_quantities", False):
            billed = billed.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
        first = min(billed, terms.tier_kw) if terms.tier_kw is not None else billed
        charge = rates[0].price.charge(first * fraction, "demand")
        if terms.tier_kw is not None:
            charge += rates[1].price.charge((billed - first) * fraction, "demand")
        return DemandResult(mode, peak, billed, charge, None, prices, None, *metadata)


def peak_savings(reference, candidate):
    """Compare evaluations for the same tariff, contract segment and scenario."""
    if (reference.mode, reference.prices, reference.basis, reference.simulation) != (
        candidate.mode, candidate.prices, candidate.basis, candidate.simulation
    ):
        raise ValueError("different_peak_cost_basis")
    if reference.mode in ("flat", "none", "rated_tiered"):
        return Money(Decimal(0), Decimal(0))
    if reference.demand is None or candidate.demand is None:
        return None
    return Money(CALCULATION.subtract(reference.demand.net, candidate.demand.net),
                 CALCULATION.subtract(reference.demand.gross, candidate.demand.gross))
