"""Sparse, solver-neutral joint advisory model. All objectives are minimized."""
from bisect import bisect_left
from dataclasses import dataclass
from itertools import product
from math import fsum, isfinite, prod

from .planning_inputs import PlanningInputs, candidate_starts


EPS = 1e-9
Terms = tuple[tuple[int, float], ...]


@dataclass(frozen=True)
class ModelLimits:
    max_variables: int = 4096
    max_rows: int = 12000
    max_nonzeros: int = 250000
    max_segments: int = 4096
    time_limit_s: float = 2.0
    relative_gap: float = 0.0
    node_limit: int = 10000

    def __post_init__(self):
        budgets = (self.max_variables, self.max_rows, self.max_nonzeros, self.max_segments, self.node_limit)
        if any(type(value) is not int or value <= 0 for value in budgets) or not (
            isfinite(self.time_limit_s) and self.time_limit_s > 0 and 0 <= self.relative_gap < 1
        ):
            raise ValueError("invalid_model_limits")


@dataclass(frozen=True)
class Variable:
    name: str
    upper: float
    binary: bool = False
    # All variables have lower bound zero.


@dataclass(frozen=True)
class Row:
    terms: Terms
    upper: float


@dataclass(frozen=True)
class Objective:
    name: str
    terms: Terms


@dataclass(frozen=True)
class Start:
    column: int
    device: str
    start: float
    end: float
    watts: float


@dataclass(frozen=True)
class Flow:
    demand: Terms
    surplus: float
    imported: int
    regime: int


@dataclass(frozen=True)
class Peak:
    column: int
    quarters: tuple[tuple[Terms, float], ...]


@dataclass(frozen=True)
class Model:
    inputs: PlanningInputs
    variables: tuple[Variable, ...]
    rows: tuple[Row, ...]
    objectives: tuple[Objective, ...]
    starts: tuple[Start, ...]
    choices: tuple[tuple[int, ...], ...]
    flows: tuple[Flow, ...]
    peaks: tuple[Peak, ...]
    limits: ModelLimits


def _terms(values):
    return tuple((column, value) for column, value in sorted(values.items()) if value)


def _add(target, terms, factor=1.0):
    for column, value in terms:
        target[column] = target.get(column, 0.0) + factor * value


def _value(terms, vector):
    return fsum(value * vector[column] for column, value in terms)


class _Builder:
    def __init__(self, limits):
        self.limits = limits
        self.variables = []
        self.rows = []
        self.nonzeros = 0

    def variable(self, name, upper, binary=False):
        if len(self.variables) >= self.limits.max_variables:
            raise ValueError("model_variable_limit")
        column = len(self.variables)
        self.variables.append(Variable(name, upper, binary))
        return column

    def row(self, values, upper):
        terms = _terms(values)
        self.nonzeros += len(terms)
        if len(self.rows) >= self.limits.max_rows or self.nonzeros > self.limits.max_nonzeros:
            raise ValueError("model_row_or_nonzero_limit")
        self.rows.append(Row(terms, upper))


def _flow(builder, demand, surplus, upper, flows):
    """Exact incremental import max(0, demand - surplus), even at negative prices."""
    if surplus <= 0:
        return demand
    if upper <= surplus:
        return ()
    cap = upper - surplus
    imported = builder.variable("import", cap)
    regime = builder.variable("import_active", 1, binary=True)
    builder.row({**dict(demand), imported: -1}, surplus)
    builder.row({imported: 1, regime: -cap}, 0)
    builder.row({**{col: -value for col, value in demand}, imported: 1, regime: surplus}, 0)
    flows.append(Flow(demand, surplus, imported, regime))
    return ((imported, 1.0),)


def build_model(data, *, limits=ModelLimits()):
    """Build a model with hard grid rows and ordered objective stages."""
    if not isinstance(data, PlanningInputs):
        raise ValueError("unvalidated_inputs")
    builder = _Builder(limits)
    starts, choices = [], []
    priority_terms = {}
    quarter_rows = [{} for _ in data.base_quarter_kwh]
    headroom = [max(0.0, data.limit_kw / 4 - base) for base in data.base_quarter_kwh]
    for device in data.devices:
        group = []
        for start, end, overlap in candidate_starts(data, device):
            if any(amount > headroom[q] + EPS or headroom[q] == 0 for q, amount in overlap.items()):
                continue
            column = builder.variable(f"start:{device.id}:{start}", 1, binary=True)
            starts.append(Start(column, device.id, start, end, device.watts))
            group.append(column)
            priority_terms.setdefault(device.priority, {})[column] = -1
            for q, amount in overlap.items():
                quarter_rows[q][column] = amount
        if group:
            choices.append(tuple(group))
            builder.row(dict.fromkeys(group, 1), 1)
    for row, cap in zip(quarter_rows, headroom):
        if row:
            builder.row(row, cap)

    edges = sorted({start.end for start in starts} | {i.start for i in data.intervals} | {data.intervals[-1].end})
    if len(edges) - 1 > limits.max_segments:
        raise ValueError("model_segment_limit")
    demands = [{} for _ in edges[1:]]
    count = 0
    for start in starts:
        begin, end = bisect_left(edges, start.start), bisect_left(edges, start.end)
        count += end - begin
        if count > limits.max_nonzeros:
            raise ValueError("model_overlap_limit")
        for idx in range(begin, end):
            demands[idx][start.column] = start.watts * (edges[idx + 1] - edges[idx]) / 3600000

    imports, costs, flows = {}, {}, []
    base = [0.0] * len(quarter_rows)
    base[0] = data.used_kwh
    quarter_imports = [{} for _ in base]
    intervals = iter(data.intervals)
    interval = next(intervals)
    by_column = {start.column: start.device for start in starts}
    for left, right, demand in zip(edges, edges[1:], demands):
        while left >= interval.end:
            interval = next(intervals)
        kwh_per_watt = (right - left) / 3600000
        surplus = max(0.0, interval.pv_w - data.gross_w) * kwh_per_watt
        base[interval.quarter] += max(0.0, data.gross_w - interval.pv_w) * kwh_per_watt
        if not demand:
            continue
        # At most one start per device can contribute to this segment.
        upper = {}
        for column, energy in demand.items():
            key = by_column[column]
            upper[key] = max(upper.get(key, 0.0), energy)
        grid = _flow(builder, _terms(demand), surplus, fsum(upper.values()), flows)
        _add(quarter_imports[interval.quarter], grid)
        _add(imports, grid)
        _add(costs, demand.items(), interval.sell_ct / 100)
        _add(costs, grid, (interval.buy_ct - interval.sell_ct) / 100)

    references = dict(data.month_peaks)
    for month, baseline in zip(data.months, base):
        references[month] = max(references.get(month, 0.0), baseline * 4)
    peak_terms = {}
    peaks = []
    demand_prices = {row[0]: row[1:] for row in data.demand_prices}
    for month in sorted(set(data.months)):
        relevant = [(q, values) for q, values in enumerate(quarter_imports) if data.months[q] == month and values]
        if not relevant:
            continue
        # Device import never exceeds added hard-grid energy.
        column = builder.variable(f"peak_increase:{month}", data.limit_kw)
        peak_terms[column] = 1
        rows = []
        for q, values in relevant:
            rhs = references[month] - base[q] * 4
            terms = {col: 4 * value for col, value in values.items()}
            builder.row({**terms, column: -1}, rhs)
            rows.append((_terms(terms), rhs))
        peaks.append(Peak(column, tuple(rows)))
        if month in demand_prices:
            minimum, tier, low, high = demand_prices[month]
            if high < low:
                raise ValueError("model_nonconvex_demand_tariff")
            base_kw = max(minimum, references[month])
            for band, (threshold, slope) in enumerate(((base_kw, low), (max(base_kw, tier), high - low))):
                if not slope:
                    continue
                billable = builder.variable(f"billed_increment:{month}:{band}", data.limit_kw)
                costs[billable] = slope
                band_rows = []
                for q, values in relevant:
                    rhs = threshold - base[q] * 4
                    terms = {col: 4 * value for col, value in values.items()}
                    builder.row({**terms, billable: -1}, rhs)
                    band_rows.append((_terms(terms), rhs))
                peaks.append(Peak(billable, tuple(band_rows)))

    objectives = [Objective(f"priority:{p}", _terms(terms)) for p, terms in sorted(priority_terms.items())]
    if data.strategy == "balanced":
        balanced = dict(costs)
        _add(balanced, imports.items(), 0.10)
        if data.peak_shaving:
            _add(balanced, peak_terms.items(), 0.05)
        objectives.append(Objective("balanced", _terms(balanced)))
    else:
        criteria = [("grid_import_kwh", imports)]
        if data.peak_shaving:
            criteria.append(("monthly_peak_increase_kw", peak_terms))
        if data.strategy == "peak_priority":
            criteria.reverse()
        for name, terms in [*criteria, ("estimated_cost_eur", costs)]:
            objectives.append(Objective(name, _terms(terms)))
    for group in choices:
        objectives.append(Objective(
            f"tie:{by_column[group[0]]}",
            tuple((column, rank - len(group)) for rank, column in enumerate(group)),
        ))
    return Model(
        data, tuple(builder.variables), tuple(builder.rows), tuple(objectives), tuple(starts),
        tuple(choices), tuple(flows), tuple(peaks), limits,
    )


def evaluate_starts(model, starts):
    """Complete a fixed start combination analytically and verify all sparse rows."""
    columns = {(start.device, start.start): start.column for start in model.starts}
    vector = [0.0] * len(model.variables)
    selected = set()
    try:
        for device, offset in starts:
            if type(offset) not in (float, int):
                return None
            column = columns.get((device, offset))
            if column is None or column in selected:
                return None
            selected.add(column)
            vector[column] = 1.0
    except (TypeError, ValueError):
        return None
    for flow in model.flows:
        imported = max(0.0, _value(flow.demand, vector) - flow.surplus)
        vector[flow.imported] = imported
        vector[flow.regime] = float(imported > 0)
    for peak in model.peaks:
        vector[peak.column] = max(0.0, *(_value(terms, vector) - rhs for terms, rhs in peak.quarters))
    if any(value > var.upper + EPS for value, var in zip(vector, model.variables)):
        return None
    if any(_value(row.terms, vector) > row.upper + EPS for row in model.rows):
        return None
    return tuple(_value(stage.terms, vector) for stage in model.objectives)


def enumerate_reference(model, *, max_combinations=10000):
    """Exhaustive oracle for small models, never an HA planning backend."""
    size = prod(len(group) + 1 for group in model.choices)
    if size > max_combinations:
        raise ValueError("reference_enumeration_limit")
    by_column = {start.column: (start.device, start.start) for start in model.starts}
    best = None
    feasible = 0
    for combination in product(*[(None, *group) for group in model.choices]):
        starts = tuple(by_column[column] for column in combination if column is not None)
        value = evaluate_starts(model, starts)
        if value is not None:
            feasible += 1
            # Ignore floating-point noise in the mathematical reference.
            ranked = tuple(round(term, 9) for term in value)
            if best is None or ranked < best[0]:
                best = ranked, starts, value
    if best is None:
        return {"status": "infeasible", "combinations": size, "feasible": 0}
    return {"status": "optimal", "starts": best[1], "objective": best[2],
            "combinations": size, "feasible": feasible}
