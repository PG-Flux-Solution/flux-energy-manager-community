"""Experimental, gated coordination of a read-only external planner."""
import asyncio
from dataclasses import asdict
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from time import monotonic

from .highs_adapter import SolveResult, StageResult, validate_for_publication
from .optimization import optimize_prepared
from .plan_validation import validate_plan


# Enable only in a development build after qualifying the exact HA Core image.
DEPLOYMENT_QUALIFIED = False
MAX_PAYLOAD = 2 * 1024 * 1024
WORKER_TIMEOUT_S = 4


def profile_revision(profiles, options):
    payload = json.dumps([profiles, dict(options)], sort_keys=True, separators=(",", ":"))
    return sha256(payload.encode()).hexdigest()


def _key(data, checked):
    priority = tuple(-count for _, count in checked["priority_counts"])
    imported = checked["device_import_kwh"]
    peak = checked["monthly_peak_increase_kw"] if data.peak_shaving else 0.
    cost = (checked["economic_cost_eur"] or 0.) + (checked.get("estimated_incremental_demand_eur") or 0.)
    if data.strategy == "pv_priority":
        targets = imported, peak, cost
    elif data.strategy == "peak_priority":
        targets = peak, imported, cost
    else:
        targets = (cost + 0.10 * imported + 0.05 * peak,)
    return priority + tuple(round(value, 9) for value in targets)


def backend_diagnostics(requested, reason=None):
    return {"requested": requested, "used": "heuristic", "status": "fallback" if reason else "standard",
            "fallback_reason": reason, "runtime_s": None, "gap": None, "quality": "heuristic"}


async def run_worker(data, revision):
    """Start a short-lived local process. Cancellation kills and joins the child."""
    payload = json.dumps(
        {"data": asdict(data), "zone": getattr(data.local_time.tzinfo, "key", None), "revision": revision},
        default=lambda value: value.isoformat(), allow_nan=False,
    ).encode()
    if len(payload) > MAX_PAYLOAD:
        raise ValueError("worker_input_limit")
    if sys.platform != "linux":
        raise ValueError("unsupported_worker_platform")
    worker = Path(__file__).with_name("milp_worker.py")
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(worker), stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env={"PATH": os.defpath, "LANG": "C.UTF-8", "OMP_NUM_THREADS": "1",
             "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"},
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(payload), WORKER_TIMEOUT_S)
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await asyncio.shield(process.wait())
    if process.returncode or len(stdout) > MAX_PAYLOAD:
        raise ValueError("worker_failed")
    if not stdout.strip():
        raise ValueError("worker_failed")
    response = json.loads(stdout.rstrip().splitlines()[-1])
    if "error" in response:
        raise ValueError(response["error"])
    response["quarter_end"] = datetime.fromisoformat(response["quarter_end"])
    response["stages"] = tuple(StageResult(**stage) for stage in response["stages"])
    return SolveResult(**response)


class MilpCoordinator:
    """One active worker per config entry. A reload closes the old instance."""
    def __init__(self, runner=run_worker):
        self._runner = runner
        self._task = None
        self._closed = False

    async def close(self):
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def compare(self, data, revision, heuristic, refresh):
        """Return a verified MILP rendering, or diagnostics explaining its rejection.

        The caller recomputes any fallback from the fresh capture returned by refresh.
        """
        if data.budget_quality in ("heuristic_only", "legacy_fallback"):
            return None, backend_diagnostics("milp", "precision_budget_unverified")
        if self._closed or self._task is not None:
            return None, backend_diagnostics("milp", "closed" if self._closed else "worker_busy")
        reference = [(row["device"], row["start_in_s"]) for row in heuristic["devices"]
                     if row["start_in_s"] is not None]
        checked = validate_plan(data, reference, as_of=data.origin)
        if checked["status"] != "valid":
            return None, backend_diagnostics("milp", "invalid_heuristic_reference")
        started = monotonic()
        task = self._task = asyncio.create_task(self._runner(data, revision))
        try:
            result = await asyncio.wait_for(task, WORKER_TIMEOUT_S + 0.5)
            if self._closed:
                return None, backend_diagnostics("milp", "closed")
            current, current_revision, at = refresh()
            if current is not None and current.tariff_revision != data.tariff_revision:
                return None, backend_diagnostics("milp", "tariff_revision_changed")
            proof = validate_for_publication(result, current, profile_revision=current_revision, as_of=at)
            gap = result.stages[-1].gap if result.stages else None
            reason = None
            if proof["status"] != "valid":
                reason = proof["reason"] if result.starts is not None else result.status
            elif _key(data, proof) > _key(data, checked):
                reason = "worse_than_heuristic"
            info = backend_diagnostics("milp", reason)
            info.update(status=result.status, runtime_s=result.elapsed_s, gap=gap)
            if reason:
                return None, info
            rendered = optimize_prepared(data, selected_starts=dict(result.starts))
            assigned = {row["device"]: row["start_in_s"] for row in rendered["devices"]
                        if row["start_in_s"] is not None}
            if assigned != dict(result.starts):
                info["fallback_reason"] = "rendered_assignment_mismatch"
                return None, info
            info.update(used="milp", quality="optimal" if result.status == "optimal" else "validated_incumbent")
            return rendered, info
        except asyncio.TimeoutError:
            info = backend_diagnostics("milp", "worker_timeout")
        except (ValueError, TypeError, KeyError, OSError, RuntimeError) as exc:
            info = backend_diagnostics("milp", str(exc) if str(exc).startswith("model_") else "worker_error")
        finally:
            self._task = None
        info["runtime_s"] = monotonic() - started
        return None, info
