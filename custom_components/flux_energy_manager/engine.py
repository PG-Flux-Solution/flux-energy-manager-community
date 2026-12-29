"""Original Flux advisory calculation core. No Home Assistant or hardware calls."""
from dataclasses import dataclass
from math import isfinite

@dataclass(frozen=True)
class Device:
    name: str
    watts: float
    minutes: int
    priority: int = 10

def plan(grid_w, used_kwh, remaining_s, limit_kw, devices, *, energy_age_s, power_age_s, reserve_w=200, energy_margin=.01, horizon=16, slot_cost=None, quarter_validated=False):
    """Conservative constant-load scenario; sequential priority allocation by quarter.
    Returns no recommendation on invalid inputs. All times relative to snapshot.
    """
    vals=(grid_w,used_kwh,remaining_s,limit_kw,energy_age_s,power_age_s,reserve_w,energy_margin)
    valid_energy_age = 0 <= energy_age_s and (quarter_validated or energy_age_s <= 120)
    if not all(isfinite(v) for v in vals) or not (0<remaining_s<=900 and valid_energy_age and 0<=power_age_s<=60 and limit_kw>0 and used_kwh>=0 and reserve_w>=0 and energy_margin>=0 and isinstance(horizon,int) and 2<=horizon<=192):
        return {'status':'invalid_data','devices':[]}
    if len({d.name for d in devices})!=len(devices) or any(not isfinite(d.watts) or d.watts<=0 or not isinstance(d.minutes,int) or d.minutes<=0 for d in devices):
        return {'status':'invalid_device','devices':[]}
    base=(max(0,grid_w)+reserve_w)/1000
    corrected = used_kwh + energy_margin
    if not quarter_validated:
        corrected += max(0, grid_w) / 1000 * min(energy_age_s, 900 - remaining_s) / 3600
    bounds=[0]+[remaining_s+900*i for i in range(horizon)]
    budgets=[corrected+base*remaining_s/3600]+[base/4]*(horizon-1)
    results=[]
    for d in sorted(devices,key=lambda d:(d.priority,d.name)):
        candidates=[]
        for start in bounds[:-1]:
            end=start+d.minutes*60
            if end>bounds[-1]:
                break
            additions=[
                d.watts/1000*max(0,min(end,b)-max(start,a))/3600
                for a,b in zip(bounds,bounds[1:])
            ]
            if all(x==0 or e+x<=limit_kw/4 for e,x in zip(budgets,additions)):
                if slot_cost is None:
                    score=float(start)
                else:
                    try:
                        score=float(slot_cost(d,start))
                    except (TypeError,ValueError,OverflowError):
                        continue
                    if not isfinite(score):
                        continue
                candidates.append((score,start,additions))
        if candidates:
            score,start,additions=min(candidates,key=lambda row:(row[0],row[1]))
            budgets=[e+x for e,x in zip(budgets,additions)]
            results.append({
                'device':d.name,'start_in_s':start,
                'status':'scenario_possible',
                'candidate_count':len(candidates),
                'selection': 'economic_cost' if slot_cost is not None else 'earliest_safe',
                'estimated_score':round(score,5) if slot_cost is not None else None,
            })
        else:
            results.append({'device':d.name,'start_in_s':None,'status':'no_slot'})
    quarter_kw = [round(e * 4, 4) for e in budgets]
    # The reserve is relative to the configured quarter-hour target,
    # not a guaranteed instantaneous power allowance.
    reserve_kw = [round(limit_kw - value, 4) for value in quarter_kw]
    peak_kw = max(quarter_kw)
    return {
        'status': 'scenario',
        'devices': results,
        'quarter_kw': quarter_kw,
        'reserve_kw': reserve_kw,
        'current_reserve_kw': reserve_kw[0],
        'minimum_reserve_kw': min(reserve_kw),
        'peak_quarter_kw': peak_kw,
        'peak_utilization_pct': round(peak_kw / limit_kw * 100, 2),
    }
