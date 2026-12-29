"""Optional, synchronous HiGHS adapter for use outside the HA event loop."""
from asyncio import get_running_loop
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from importlib import import_module
import json
from math import isfinite
from time import monotonic

from .milp_model import evaluate_starts
from .plan_validation import validate_plan
from .planning_inputs import PlanningInputs


OBJECTIVE_TOLERANCE = 5e-8
ACCEPTED_STATUSES = {"optimal", "feasible_time_limit", "feasible_node_limit", "feasible_gap"}


@dataclass(frozen=True)
class StageResult:
    name: str
    status: str
    value: float | None
    dual_bound: float | None
    gap: float | None
    nodes: int
    seconds: float


@dataclass(frozen=True)
class SolveResult:
    status: str
    starts: tuple[tuple[str, float], ...] | None
    objective: tuple[float, ...] | None
    fingerprint: str
    profile_revision: str
    quarter_end: datetime
    stages: tuple[StageResult, ...]
    elapsed_s: float
    version: str | None
    reason: str | None = None


def input_fingerprint(data):
    payload = json.dumps(asdict(data), default=lambda value: value.isoformat(),
                         sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(payload.encode()).hexdigest()


def validate_for_publication(result, current, *, profile_revision, as_of):
    """Future HA boundary: caller must supply the latest, independently captured state."""
    if result.status not in ACCEPTED_STATUSES or result.starts is None:
        return {"status": "invalid_plan", "reason": "no_verified_solver_candidate"}
    if profile_revision != result.profile_revision:
        return {"status": "invalid_plan", "reason": "profiles_changed"}
    if not isinstance(as_of, datetime) or as_of.utcoffset() is None:
        return {"status": "invalid_plan", "reason": "invalid_validation_time"}
    if as_of.astimezone(timezone.utc) >= result.quarter_end:
        return {"status": "invalid_plan", "reason": "quarter_changed"}
    if not isinstance(current, PlanningInputs):
        return {"status": "invalid_plan", "reason": "unvalidated_inputs"}
    if current.budget_quality in ("heuristic_only", "legacy_fallback"):
        return {"status": "invalid_plan", "reason": "precision_budget_unverified"}
    if current.origin + timedelta(seconds=current.bounds[1]) != result.quarter_end:
        return {"status": "invalid_plan", "reason": "quarter_changed"}
    if input_fingerprint(current) != result.fingerprint:
        return {"status": "invalid_plan", "reason": "inputs_changed"}
    return validate_plan(current, result.starts, as_of=as_of)


def _check(api, status):
    if status == api.HighsStatus.kError:
        raise RuntimeError("highs_api_error")


def _load_stage(api, np, model, objective, fixed):
    highs = api.Highs()
    for name, value in {
        "output_flag": False, "threads": 1, "parallel": "off", "random_seed": 0,
        "mip_feasibility_tolerance": 1e-8, "mip_abs_gap": 0.0,
        "allow_unbounded_or_infeasible": False,
    }.items():
        _check(api, highs.setOptionValue(name, value))
    size = len(model.variables)
    _check(api, highs.addVars(size, np.zeros(size), np.array([v.upper for v in model.variables], dtype=float)))
    binary = np.array([i for i, v in enumerate(model.variables) if v.binary], dtype=np.int32)
    if len(binary):
        _check(api, highs.changeColsIntegrality(
            len(binary), binary, np.full(len(binary), int(api.HighsVarType.kInteger), dtype=np.uint8),
        ))
    columns = np.arange(size, dtype=np.int32)
    costs = np.zeros(size)
    for column, coefficient in objective.terms:
        costs[column] = coefficient
    _check(api, highs.changeColsCost(size, columns, costs))

    rows = [(row.terms, -api.kHighsInf, row.upper) for row in model.rows]
    rows.extend((terms, value, value) for _, terms, value in fixed)
    if rows:
        starts, indices, values = [], [], []
        for terms, _, _ in rows:
            starts.append(len(indices))
            for column, coefficient in terms:
                indices.append(column)
                values.append(coefficient)
        _check(api, highs.addRows(
            len(rows), np.array([row[1] for row in rows]), np.array([row[2] for row in rows]),
            len(indices), np.array(starts, dtype=np.int32), np.array(indices, dtype=np.int32),
            np.array(values, dtype=float),
        ))
    return highs


def _number(value):
    return float(value) if isfinite(value) else None


def _native_status(status):
    return {
        "kOptimal": "optimal", "kTimeLimit": "time_limit", "kSolutionLimit": "node_limit",
        "kInfeasible": "infeasible", "kUnbounded": "unbounded",
        "kUnboundedOrInfeasible": "unbounded_or_infeasible",
    }.get(status.name, "solver_error")


def solve(model, *, profile_revision):
    """Solve ordered stages with a shared time/node budget and return a verified proposal."""
    try:
        get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError("solve_must_run_outside_event_loop")
    started = monotonic()
    data = model.inputs
    fingerprint = input_fingerprint(data)
    stages = []
    version = None
    best = None

    def finish(status, reason=None, *, keep=False):
        starts, values = best if keep and best is not None else (None, None)
        if starts is not None and status in ("time_limit", "node_limit", "gap"):
            status = "feasible_" + status
        return SolveResult(status, starts, values, fingerprint, profile_revision,
                           data.origin + timedelta(seconds=data.bounds[1]), tuple(stages),
                           monotonic() - started, version, reason)

    try:
        api = import_module("highspy")
        np = import_module("numpy")
    except ModuleNotFoundError as exc:
        return finish("missing_dependency", exc.name)
    except (ImportError, OSError) as exc:
        return finish("solver_error", str(exc))

    try:
        version = api.Highs().version()
        if not model.variables:
            values = evaluate_starts(model, ())
            if values is None:
                return finish("infeasible")
            if validate_plan(data, (), as_of=data.origin)["status"] != "valid":
                return finish("solver_error", "invalid_empty_candidate")
            best = (), values
            return finish("optimal", keep=True)
        fixed = []
        nodes = 0
        for index, objective in enumerate(model.objectives):
            if not objective.terms and best is not None:
                continue
            stage_started = monotonic()
            if stage_started - started >= model.limits.time_limit_s:
                return finish("time_limit", keep=True)
            if nodes >= model.limits.node_limit:
                return finish("node_limit", keep=True)
            highs = _load_stage(api, np, model, objective, fixed)
            remaining = model.limits.time_limit_s - (monotonic() - started)
            if remaining <= 0:
                return finish("time_limit", keep=True)
            _check(api, highs.setOptionValue("time_limit", remaining))
            _check(api, highs.setOptionValue("mip_max_nodes", min(2147483647, model.limits.node_limit - nodes)))
            integer_stage = objective.name.startswith(("priority:", "tie:"))
            gap_limit = 0.0 if integer_stage else model.limits.relative_gap
            _check(api, highs.setOptionValue("mip_rel_gap", gap_limit))
            native_started = monotonic()
            _check(api, highs.run())
            native_elapsed = monotonic() - native_started
            status = _native_status(highs.getModelStatus())
            info = highs.getInfo()
            stage_nodes = max(0, int(info.mip_node_count))
            nodes += stage_nodes
            bound, gap = _number(info.mip_dual_bound), _number(info.mip_gap)
            solution = highs.getSolution()
            value = _number(highs.getObjectiveValue()) if solution.value_valid else None
            stages.append(StageResult(objective.name, status, value, bound, gap,
                                      stage_nodes, native_elapsed))
            if status not in ("optimal", "time_limit", "node_limit"):
                return finish(status, highs.getModelStatus().name)
            if not solution.value_valid:
                if status == "optimal":
                    return finish("solver_error", "missing_optimal_solution")
                return finish(status, keep=True)

            selected = []
            for start in model.starts:
                bit = solution.col_value[start.column]
                if not isfinite(bit) or min(abs(bit), abs(bit - 1)) > OBJECTIVE_TOLERANCE:
                    if status != "optimal":
                        return finish(status, "nonintegral_incumbent_rejected", keep=True)
                    return finish("solver_error", "nonintegral_start")
                if bit > 0.5:
                    selected.append((start.device, start.start))
            starts = tuple(selected)
            verified = validate_plan(data, starts, as_of=data.origin)
            values = evaluate_starts(model, starts)
            if verified["status"] != "valid" or values is None:
                if status != "optimal":
                    return finish(status, "incumbent_rejected", keep=True)
                return finish("solver_error", verified.get("reason", "invalid_model_candidate"))
            if any(abs(values[pos] - optimum) > OBJECTIVE_TOLERANCE for pos, _, optimum in fixed):
                return finish("solver_error", "fixed_stage_regressed")
            if best is None or tuple(round(v, 9) for v in values) < tuple(round(v, 9) for v in best[1]):
                best = starts, values
            if status != "optimal":
                return finish(status, keep=True)
            if value is None or abs(values[index] - value) > OBJECTIVE_TOLERANCE:
                return finish("solver_error", "objective_mismatch")
            if gap_limit and (bound is None or value - bound > OBJECTIVE_TOLERANCE):
                return finish("gap", "unproven_stage_optimum", keep=True)
            fixed.append((index, objective.terms, values[index]))
            best = starts, values
        return finish("optimal", keep=True)
    except (RuntimeError, ValueError, TypeError, AttributeError, OverflowError) as exc:
        return finish("solver_error", str(exc))
