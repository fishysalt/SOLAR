"""REALM-Bench 确定性计划校验器（不信任模型自报，按 schedule 独立校验）。"""
from __future__ import annotations
import math

def validate_p11(schedule, task):
    pt = task.resources["processing_times"]; jobs, machines = task.resources["jobs"], task.resources["machines"]
    errors, ops, clean = [], {}, []
    for e in schedule or []:
        if not isinstance(e, dict): errors.append("非对象"); continue
        try: j, m = int(e.get("job") or e.get("job_id") or 0), int(e.get("machine") or e.get("machine_id") or 0); s, en = float(e.get("start_time", e.get("start"))), float(e.get("end_time", e.get("end")))
        except Exception: errors.append(f"字段非法:{e}"); continue
        if not (1 <= j <= jobs and 1 <= m <= machines): errors.append("job/machine越界"); continue
        exp = float(pt[j-1][m-1])
        if abs((en-s)-exp) > 1e-6 or s < 0: errors.append(f"job{j} m{m}时长应为{exp}"); continue
        if (j,m) in ops: errors.append("重复工序"); continue
        ops[(j,m)] = (s,en); clean.append({"job":j,"machine":m,"start_time":s,"end_time":en})
    for j in range(1,jobs+1):
        for m in range(1,machines+1):
            if (j,m) not in ops: errors.append(f"缺少job{j}/m{m}")
    prec = all((j,m) not in ops or ops[(j,m)][1] <= ops.get((j,m+1),(math.inf,math.inf))[0] + 1e-9 for j in range(1,jobs+1) for m in range(1,machines))
    if not prec: errors.append("工序顺序违反")
    bym={}
    for (j,m),(s,en) in ops.items(): bym.setdefault(m,[]).append((s,en))
    cap=True
    for m,iv in bym.items():
        iv.sort()
        for i in range(1,len(iv)):
            if iv[i][0] < iv[i-1][1]-1e-9: cap=False; errors.append(f"机器{m}重叠")
    mk = max([v[1] for v in ops.values()], default=0.0)
    valid = not errors and bool(clean)
    achieved = [g.goal_id for g in task.goals if valid and (g.goal_id=="minimize_makespan" or (g.goal_id=="minimize_idle_time" and mk<=20) or (g.goal_id=="balance_workload" and cap))]
    satisfied = [c.constraint_id for c in task.constraints if (c.constraint_id=="job_precedence" and prec) or (c.constraint_id=="machine_capacity" and cap) or (c.constraint_id=="deadline" and valid and mk<=100)]
    return {"valid":valid,"errors":errors[:20],"schedule":clean,"makespan":mk,"achieved_goals":achieved,"satisfied_constraints":satisfied}

_KNOWN_DIST = {"library-cafeteria":10,"cafeteria-library":10,"cafeteria-gym":15,"gym-cafeteria":15}
def _dist(a,b):
    a,b=str(a).lower(),str(b).lower()
    if a==b: return 0
    if a=="entrance" or b=="entrance": return 5
    return _KNOWN_DIST.get(f"{a}-{b}", _KNOWN_DIST.get(f"{b}-{a}",5))

def validate_p1(schedule, task):
    locations = list(task.resources.get("locations") or [])
    windows = {"library":(9,12),"cafeteria":(11,14),"gym":(15,18)}
    errors, clean = [], []
    for e in schedule or []:
        if not isinstance(e, dict): errors.append("非对象"); continue
        loc = str(e.get("location") or e.get("place") or "").lower()
        try: s, en = float(e.get("start_time", e.get("start"))), float(e.get("end_time", e.get("end")))
        except Exception: errors.append(f"时间非法:{e}"); continue
        if not loc or en < s: errors.append(f"无效项:{e}"); continue
        clean.append({"location":loc,"start_time":s,"end_time":en})
    clean.sort(key=lambda x:x["start_time"])
    visited = {x["location"] for x in clean}
    windows_ok = True
    for x in clean:
        w = windows.get(x["location"])
        if w and not (x["start_time"] >= w[0] and x["end_time"] <= w[1]):
            windows_ok = False; errors.append(f"{x['location']}时间窗违反:{x['start_time']}-{x['end_time']}")
    travel_ok = True
    prev="entrance"; prev_end=0.0
    for x in clean:
        if x["start_time"] < prev_end + _dist(prev, x["location"]) - 1e-6:
            travel_ok = False; errors.append(f"旅行时间不足:{prev}->{x['location']}")
        prev, prev_end = x["location"], x["end_time"]
    if clean and (clean[-1]["end_time"] + _dist(clean[-1]["location"], "entrance") > 180): errors.append("回程超出180")
    dur = max([x["end_time"] for x in clean], default=0)
    all_vis = all(loc in visited for loc in locations)
    valid = (not errors) and all_vis and bool(clean)
    achieved = [g.goal_id for g in task.goals if (
        (g.goal_id=="visit_all_locations" and all_vis) or
        (g.goal_id=="respect_time_windows" and windows_ok) or
        (g.goal_id=="minimize_travel_time" and valid and dur<=120))]
    satisfied = [c.constraint_id for c in task.constraints if (
        (c.constraint_id=="time_windows" and windows_ok) or
        (c.constraint_id=="travel_time" and travel_ok) or
        (c.constraint_id=="tour_duration" and valid and dur<=180))]
    return {"valid":valid,"errors":errors[:20],"schedule":clean,"makespan":dur,"achieved_goals":achieved,"satisfied_constraints":satisfied}

def validate_p2(schedule, task):
    groups = {g["id"]:g for g in task.resources.get("groups") or []}
    guides_avail = {"guide1":(9,17),"guide2":(10,16),"guide3":(9,17)}
    errors, clean = [], []
    for e in schedule or []:
        if not isinstance(e, dict): errors.append("非对象"); continue
        g = str(e.get("group") or e.get("group_id") or "").lower()
        gd = str(e.get("guide") or e.get("guide_id") or "").lower()
        try: s, en = float(e.get("start_time", e.get("start"))), float(e.get("end_time", e.get("end")))
        except Exception: errors.append("时间非法"); continue
        size = int(e.get("group_size") or e.get("size") or (groups.get(g,{}).get("size",0)))
        if not g or not gd or en < s: errors.append("字段非法"); continue
        clean.append({"group":g,"guide":gd,"start_time":s,"end_time":en,"group_size":size})
    served = {x["group"] for x in clean}
    all_groups = all(g in served for g in groups)
    cap_ok = all(x["group_size"] <= 15 for x in clean)
    avail_ok = True; no_overlap = True
    for x in clean:
        w = guides_avail.get(x["guide"])
        if w and not (x["start_time"] >= w[0] and x["end_time"] <= w[1]):
            avail_ok = False; errors.append(f"{x['guide']}不可用时间段")
        if x["end_time"] - x["start_time"] > 90: errors.append("时长>90")
    byguide={}
    for x in clean: byguide.setdefault(x["guide"],[]).append((x["start_time"],x["end_time"]))
    for gd,iv in byguide.items():
        iv.sort()
        for i in range(1,len(iv)):
            if iv[i][0] < iv[i-1][1]-1e-9: no_overlap=False; errors.append(f"{gd}重叠")
    wait_ok = all(x["start_time"] <= float(groups.get(x["group"],{}).get("preferred_time", x["start_time"]))+30 for x in clean) if clean else False
    balance_ok = False
    if byguide:
        loads=[sum(en-s for s,en in iv) for iv in byguide.values()]
        balance_ok = max(loads)-min(loads) <= 90
    valid = (not errors) and all_groups and cap_ok and avail_ok and no_overlap
    achieved = [g.goal_id for g in task.goals if (
        (g.goal_id=="serve_all_groups" and all_groups and valid) or
        (g.goal_id=="minimize_wait_time" and valid and wait_ok) or
        (g.goal_id=="balance_guide_workload" and valid and balance_ok))]
    satisfied = [c.constraint_id for c in task.constraints if (
        (c.constraint_id=="guide_availability" and avail_ok and no_overlap) or
        (c.constraint_id=="group_size" and cap_ok) or
        (c.constraint_id=="tour_duration" and valid and all((x["end_time"]-x["start_time"])<=90 for x in clean)))]
    return {"valid":valid,"errors":errors[:20],"schedule":clean,"makespan":max([x["end_time"] for x in clean], default=0),"achieved_goals":achieved,"satisfied_constraints":satisfied}

def validate(task_id, schedule, task):
    return {"P11":validate_p11,"P1":validate_p1,"P2":validate_p2}.get(task_id, validate_p11)(schedule, task)
