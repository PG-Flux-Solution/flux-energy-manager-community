"""Private JSON worker, launched as an isolated Python script by the coordinator."""
if __name__ == "__main__":
    import json
    import resource
    import sys
    from dataclasses import asdict
    from datetime import datetime
    from pathlib import Path
    from types import ModuleType
    from zoneinfo import ZoneInfo

    # Avoid loading Home Assistant or accepting Python import paths from IPC.
    package = ModuleType("_flux_milp")
    package.__path__ = [str(Path(__file__).resolve().parent)]
    sys.modules[package.__name__] = package
    from _flux_milp.highs_adapter import solve
    from _flux_milp.milp_model import build_model
    from _flux_milp.planning_inputs import Interval, PlanningDevice, PlanningInputs

    def main():
        memory = 768 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
        resource.setrlimit(resource.RLIMIT_CPU, (3, 4))
        payload = sys.stdin.buffer.read(2 * 1024 * 1024 + 1)
        if len(payload) > 2 * 1024 * 1024:
            raise ValueError("worker_input_limit")
        job = json.loads(payload)
        data = job["data"]
        for key in ("origin", "local_time", "expires_at"):
            data[key] = datetime.fromisoformat(data[key])
        if job["zone"]:
            data["local_time"] = data["local_time"].astimezone(ZoneInfo(job["zone"]))
        for key in ("bounds", "months", "base_quarter_kwh"):
            data[key] = tuple(data[key])
        data["month_peaks"] = tuple(tuple(pair) for pair in data["month_peaks"])
        data["demand_prices"] = tuple(tuple(row) for row in data.get("demand_prices", ()))
        data["devices"] = tuple(PlanningDevice(**device) for device in data["devices"])
        data["intervals"] = tuple(Interval(**item) for item in data["intervals"])
        return asdict(solve(build_model(PlanningInputs(**data)), profile_revision=job["revision"]))

    try:
        result = main()
    except (ValueError, TypeError, KeyError, OSError, MemoryError) as exc:
        result = {"error": str(exc) or type(exc).__name__}
    print(json.dumps(result, default=lambda value: value.isoformat(), allow_nan=False))
