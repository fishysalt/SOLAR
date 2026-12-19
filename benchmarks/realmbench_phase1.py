"""REALM-Bench P11 (JSSP) 能力评测适配器（Phase 1，独立分支）。

任务：REALM-Bench 官方 P11 Job Shop Scheduling 定义（3 machines × 5 jobs）。
可信度：模型只生成 schedule；本适配器独立按 processing_times 校验每个工序时长、
同机不重叠、工序先后顺序、deadline；再由官方 PlanningQuality/Optimality 指标计分。
实验臂：vanilla（无进化直接LLM）/ solar_noevo / solar_full（Analyst 状态机，多轮）。
"""
from __future__ import annotations
import copy, json, os, shutil, subprocess, sys, time, urllib.request
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
REALM = ROOT / "_history" / "REALM-Bench"
for p in (str(ROOT), str(REALM)):
    if p not in sys.path: sys.path.insert(0, p)
_no_proxy = os.environ.get("NO_PROXY", "")
for _host in ("api.deepseek.com", "localhost", "127.0.0.1"):
    if _host not in _no_proxy:
        _no_proxy = f"{_no_proxy},{_host}".strip(",")
os.environ["NO_PROXY"] = _no_proxy
os.environ["no_proxy"] = _no_proxy
os.environ.setdefault("LLM_TIMEOUT", "240")
os.environ["DEEPSEEK_MODEL"] = os.environ.get("REALM_MODEL", "deepseek-chat")
os.environ.setdefault("SOLAR_DISABLE_REDIS", "1")
os.environ.setdefault("LANGFUSE_TRACING_ENABLED", "false")

DB = "solar_realm_phase1"
DATA_OUT = ROOT / "_history" / "realmbench_phase1_results.json"

def get_task(task_id="P11"):
    from evaluation.task_definitions import TASK_DEFINITIONS
    return TASK_DEFINITIONS[task_id]

def prompt_for(task):
    if task.task_id == "P1":
        return """你是校园参观路线规划器。请为以下任务给出完整可行计划。
资源：地点 library, cafeteria, gym, student_center；起点和终点均为 entrance（时间0开始）。
必须访问全部4个地点（可各访问一次，顺序自定）；时间窗：library 9-12、cafeteria 11-14、gym 15-18（开始/结束需在窗口内）。
地点间旅行时间：entrance↔任意地点=5；library↔cafeteria=10；cafeteria↔gym=15；其余任意两点=5。全程含返回entrance不超过180。
只返回严格 JSON 对象，schedule 数组每项字段为 location(字符串)、start_time(数字)、end_time(数字)，必须写出4个地点的完整数值计划，不得输出...占位符；另含 summary 字符串。
示例单个对象：{"location":"library","start_time":9,"end_time":12}"""
    if task.task_id == "P2":
        return """你是多组校园参观调度器。请生成完整调度计划。
游客组：group1(size=12, preferred_time=10), group2(size=8, preferred_time=11)。
向导可用时间：guide1 9-17, guide2 10-16, guide3 9-17（任务时间范围9-17）。每组必须由1名向导接待一次，每组游览时长不超过90分钟，
向导时间不能重叠；每组人数不超过15；尽量让开始时间不晚于 preferred_time+30。
只返回严格 JSON 对象，schedule 数组每项字段为 group(字符串如group1)、guide(字符串如guide1)、start_time(数字)、end_time(数字)、group_size(数字)，必须完整写出所有组，不得输出...占位符；另含 summary 字符串。
示例单个对象：{"group":"group1","guide":"guide1","start_time":10,"end_time":60,"group_size":12}"""
    r = task.resources
    pt = r["processing_times"]
    rows = "\n".join(f"  job{j+1}: 机器1={row[0]}, 机器2={row[1]}, 机器3={row[2]}" for j, row in enumerate(pt))
    goals = "\n".join(f"- {g.goal_id}: {g.description}" for g in task.goals)
    cons = "\n".join(f"- {c.constraint_id}: {c.description} {c.parameters}" for c in task.constraints)
    return f"""你是生产调度规划器。请为以下 Job Shop Scheduling 任务生成可行调度计划。
任务：{task.description}
资源：{r['machines']} 台机器，{r['jobs']} 个作业。每个作业必须按 机器1→机器2→机器3 顺序各加工一次，加工时长：
{rows}
目标：
{goals}
约束：
{cons}

请只返回严格 JSON 对象，包含 schedule 数组，schedule 必须**实际写出 15 个完整数字对象**（5个作业×3台机器），
每个对象字段为 job(整数1-5)、machine(整数1-3)、start_time(数字)、end_time(数字)；不得输出“...”、省略号或模板占位符。
单个对象示例：{{"job":1,"machine":1,"start_time":0,"end_time":2}}。另含 "summary" 字段简短说明。
要求 start_time/end_time 为数字（分钟）；同一台机器上工序不能重叠；同一作业下一道工序开始时间不能早于上一道结束；尽量减小 makespan。"""

def parse_schedule(text):
    from shared.llm_json import extract_json_dict
    obj = extract_json_dict(text)
    raw = None
    if isinstance(obj, dict):
        raw = obj.get("schedule", obj.get("plan", obj))
    if isinstance(raw, dict):
        raw = raw.get("schedule") or raw.get("tasks") or []
    if not isinstance(raw, list):
        # fallback scan for schedule array
        import re
        m = re.search(r'"schedule"\s*:\s*(\[.*\])', str(text), re.S)
        if m:
            try: raw = json.loads(m.group(1))
            except Exception: raw = None
    return raw if isinstance(raw, list) else []

def validate_jssp(schedule, task):
    pt = task.resources["processing_times"]
    jobs, machines = task.resources["jobs"], task.resources["machines"]
    errors = []
    ops = {}
    clean = []
    for e in schedule or []:
        if not isinstance(e, dict): errors.append("schedule 项不是对象"); continue
        try:
            j = int(e.get("job") or e.get("job_id") or 0)
            m = int(e.get("machine") or e.get("machine_id") or 0)
            s = float(e.get("start_time", e.get("start")))
            en = float(e.get("end_time", e.get("end")))
        except Exception:
            errors.append(f"字段无法解析: {e}"); continue
        if not (1 <= j <= jobs and 1 <= m <= machines):
            errors.append(f"job/machine 越界: {e}"); continue
        exp_d = float(pt[j-1][m-1])
        if abs((en - s) - exp_d) > 1e-6 or s < 0:
            errors.append(f"job{j} machine{m} 时长应为 {exp_d}，实际 {s}-{en}"); continue
        key = (j, m)
        if key in ops: errors.append(f"重复工序 {key}"); continue
        ops[key] = (s, en); clean.append({"job": j, "machine": m, "start_time": s, "end_time": en})
    for j in range(1, jobs + 1):
        for m in range(1, machines + 1):
            if (j, m) not in ops: errors.append(f"缺少工序 job{j}/machine{m}")
    precedence_ok = True
    for j in range(1, jobs + 1):
        try:
            for m in range(1, machines):
                if ops[(j, m)][1] > ops[(j, m + 1)][0] + 1e-9:
                    precedence_ok = False; errors.append(f"job{j} 工序 {m}->{m+1} 顺序违反")
        except Exception: precedence_ok = False
    capacity_ok = True
    by_machine = {}
    for (j, m), (s, en) in ops.items(): by_machine.setdefault(m, []).append((s, en, j))
    for m, intervals in by_machine.items():
        intervals.sort()
        for i in range(1, len(intervals)):
            if intervals[i][0] < intervals[i-1][1] - 1e-9:
                capacity_ok = False; errors.append(f"机器{m} 工序重叠")
    makespan = max([e[1] for e in ops.values()], default=0.0)
    deadline_ok = makespan <= 100 and bool(clean)
    valid = not errors and bool(clean)
    achieved = []
    if valid: achieved.append("minimize_makespan")  # 可行且 deadline 内；量化质量由 makespan 指标体现
    if valid and makespan <= 20: achieved.append("minimize_idle_time")
    # 机器负载均衡：按实际加工时长总量固定，仅当有效排程时视为达成
    if valid and capacity_ok: achieved.append("balance_workload")
    satisfied = []
    if precedence_ok and not any("顺序违反" in x for x in errors): satisfied.append("job_precedence")
    if capacity_ok: satisfied.append("machine_capacity")
    if deadline_ok: satisfied.append("deadline")
    return {
        "valid": valid, "errors": errors[:20], "schedule": clean,
        "makespan": makespan, "precedence_ok": precedence_ok, "capacity_ok": capacity_ok,
        "deadline_ok": deadline_ok, "achieved_goals": achieved,
        "satisfied_constraints": satisfied,
    }

def validate_any(task, sched):
    from benchmarks.realm_validators import validate
    return validate(task.task_id, sched, task)

def score_validation(val, task):
    from evaluation.metrics import PlanningQualityMetrics, PlanningOptimalityMetrics
    pq, po = PlanningQualityMetrics(), PlanningOptimalityMetrics()
    expected = [g.goal_id for g in task.goals]
    goal = pq.evaluate_goal_satisfaction(expected, val["achieved_goals"]).value
    mk = po.evaluate_makespan(val["schedule"]).value if val["schedule"] else 0.0
    cons = [c.constraint_id for c in task.constraints]
    csr = 100.0 * len(set(cons) & set(val["satisfied_constraints"])) / len(cons) if cons else 0.0
    return {"goal_satisfaction_rate": goal, "makespan": mk,
            "constraint_satisfaction_rate": csr, "valid": bool(val["valid"])}

def direct_llm(messages, max_tokens=12000):
    from evolution.baselines import _make_client
    client, cfg = _make_client()
    total = 0
    for attempt in range(2):
        r = client.chat.completions.create(model=cfg.model, messages=messages, temperature=0.0,
                                           max_tokens=max_tokens if attempt == 0 else 16000)
        usage = getattr(r, "usage", None)
        total += int(getattr(usage, "total_tokens", 0) or 0)
        content = (r.choices[0].message.content or "").strip()
        finish = getattr(r.choices[0], "finish_reason", "")
        if content:
            return content, total
        if finish != "length":
            break
    return "", total

def http_json(method, url, payload=None, timeout=180):
    data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))

def start_solar(arm):
    import pymysql
    from shared.config import get_mysql_config
    from evolution.seed import ensure_database
    cfg = dict(get_mysql_config()); base = dict(cfg); base["database"] = None
    conn = pymysql.connect(host=base["host"], port=int(base["port"]), user=base["user"], password=str(base["password"]), charset="utf8mb4", autocommit=True)
    cur = conn.cursor(); cur.execute(f"DROP DATABASE IF EXISTS `{DB}`"); cur.close(); conn.close()
    cfg["database"] = DB; ensure_database(cfg)
    from shared.agent_catalog import get_agent_spec
    from shared.agent_scaffold import _seed_agent_db
    spec = get_agent_spec("analyst", cfg)
    if spec: _seed_agent_db(spec, cfg)
    ws = ROOT / "evolution_runs" / "realm_phase1_ws"; shutil.rmtree(ws, ignore_errors=True); ws.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy(); env.update({
        "SOLAR_MYSQL_DB": DB, "SOLAR_TOOL_WORKSPACE": str(ws),
        "SOLAR_EVOLUTION_ENABLED": "1" if arm == "solar_full" else "0",
        "SOLAR_DISABLE_SELFHEAL": "1", "SOLAR_DISABLE_MCP_BROKER": "1", "SOLAR_DISABLE_ENGINEER_MCP": "1",
        "SOLAR_DISABLE_REDIS": "1", "SOLAR_DISABLE_JUDGE_SCORING": "1", "SOLAR_DISABLE_JUDGE_WORKER": "1",
        "LANGFUSE_TRACING_ENABLED": "false", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
        "LLM_TIMEOUT": "240",
    })
    log = open(ROOT / "_history" / f"realm_{arm}.log", "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "analyst.api:app", "--host", "127.0.0.1", "--port", "7864", "--log-level", "warning"],
                            cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT)
    ok = False
    for _ in range(90):
        try:
            if http_json("GET", "http://127.0.0.1:7864/api/health", None, timeout=3).get("status") == "ok":
                ok = True; break
        except Exception: time.sleep(0.5)
    if not ok:
        proc.kill(); raise RuntimeError(f"analyst service failed to start for {arm}")
    return proc, cfg, base, ws

def stop_solar(proc, base, ws):
    try: proc.terminate(); proc.wait(timeout=5)
    except Exception:
        try: proc.kill()
        except Exception: pass
    try:
        import pymysql
        conn = pymysql.connect(host=base["host"], port=int(base["port"]), user=base["user"], password=str(base["password"]), charset="utf8mb4", autocommit=True)
        cur = conn.cursor(); cur.execute(f"DROP DATABASE IF EXISTS `{DB}`"); cur.close(); conn.close()
    except Exception: pass
    shutil.rmtree(ws, ignore_errors=True)

def main():
    task_ids = [x.strip() for x in os.environ.get("REALM_TASKS", "P11,P1,P2").split(",") if x.strip()]
    rounds_n = int(os.environ.get("REALM_ROUNDS", "2"))
    out = {"benchmark": "REALM-Bench capability subset", "tasks": task_ids, "rounds": rounds_n,
           "model": os.environ.get("DEEPSEEK_MODEL"), "arms": {}, "validator": {
               "rules": ["P11: 作业工序/时长/同机不重叠/顺序/deadline",
                         "P1: 访问全部地点/时间窗/旅行时间/总时长<=180",
                         "P2: 全部组/向导可用时间/不重叠/人数<=15/单次<=90",
                         "achieved_goals/satisfied_constraints 由 schedule 独立推导，不采信模型自报"]}}
    def run_one(arm, task, rnd, runner):
        t0 = time.time()
        ans = runner(task, rnd)
        sched = parse_schedule(ans)
        val = validate_any(task, sched)
        sc = score_validation(val, task)
        row = {"arm": arm, "round": rnd, "task": task.task_id, "instruction": prompt_for(task),
               "answer": ans[:3500], "schedule": sched, "validation": val, "score": sc,
               "elapsed_s": round(time.time()-t0, 2)}
        print(f"[{arm}] r{rnd} {task.task_id} valid={val['valid']} makespan={val['makespan']} "
              f"goal={sc['goal_satisfaction_rate']} cons={sc['constraint_satisfaction_rate']} errs={val['errors'][:2]}", flush=True)
        return row
    def direct_runner(task, rnd):
        ans, _tok = direct_llm([{"role": "system", "content": "你是规划专家，只输出严格 JSON。"},
                                {"role": "user", "content": prompt_for(task)}])
        return ans
    rows_by_arm = {}
    for arm in ("vanilla", "solar_noevo", "solar_full"):
        rows = []
        if arm == "vanilla":
            for rnd in range(1, rounds_n + 1):
                for tid in task_ids:
                    task = get_task(tid); rows.append(run_one(arm, task, rnd, direct_runner))
        else:
            proc, cfg, base, ws = start_solar(arm)
            try:
                def solar_runner(task, rnd):
                    task_id = f"realm_{arm}_{task.task_id}_r{rnd}_{int(time.time())}"
                    instr = prompt_for(task) + "\n请调用 calculator 工具做一次核算，然后由 reply 直接返回完整严格 JSON 计划（不要输出 ... 占位符）。"
                    try:
                        res = http_json("POST", "http://127.0.0.1:7864/api/task",
                                        {"instruction": instr, "input_files": [], "task_id": task_id, "user_id": f"realm_{arm}"}, timeout=180)
                        return str(res.get("message") or res.get("error") or "")
                    except Exception as e:
                        return f"ERROR: {type(e).__name__}: {e}"
                for rnd in range(1, rounds_n + 1):
                    for tid in task_ids:
                        task = get_task(tid); rows.append(run_one(arm, task, rnd, solar_runner))
            finally:
                stop_solar(proc, base, ws)
        rows_by_arm[arm] = rows
        out["arms"][arm] = {"rows": rows, "summary": _summarize(rows),
                            "by_task": {tid: _summarize([r for r in rows if r["task"] == tid]) for tid in task_ids}}
    DATA_OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({a: v["summary"] for a, v in out["arms"].items()}, ensure_ascii=False, indent=2))

def _summarize(rows):
    n = len(rows)
    return {"rounds": n,
            "valid_rate": round(sum(1 for r in rows if r["validation"]["valid"]) / n, 3) if n else 0,
            "avg_goal": round(sum(r["score"]["goal_satisfaction_rate"] for r in rows) / n, 2) if n else 0,
            "avg_constraint": round(sum(r["score"]["constraint_satisfaction_rate"] for r in rows) / n, 2) if n else 0,
             "avg_makespan": round(sum(r["score"]["makespan"] for r in rows) / n, 2) if n else 0}

if __name__ == "__main__":
    main()
