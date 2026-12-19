"""HotpotQA 外部快检（Phase 1）：Vanilla / ReAct(local search) / SOLAR Scavenger(local MCP)。
数据为 HotpotQA distractor validation 的 10 题小样本，本地检索工具无外部付费调用。
"""
from __future__ import annotations
import json, os, re, shutil, string, subprocess, sys, time, urllib.request
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
DB = "solar_hotpot_phase1"
DATA = Path(os.environ.get("BENCH_DATA_FILE", str(ROOT / "_history" / "hotpot_qa_subset.json")))
MAX_ROWS = int(os.environ.get("BENCH_MAX_ROWS", "3"))
BENCH_NAME = os.environ.get("BENCH_NAME", "HotpotQA distractor validation subset")
os.environ.setdefault("SOLAR_MYSQL_DB", DB)
os.environ.setdefault("SOLAR_DISABLE_REDIS", "1")
os.environ.setdefault("LANGFUSE_TRACING_ENABLED", "false")

def norm(s):
    s = str(s or "").lower()
    s = "".join(ch for ch in s if ch not in string.punctuation)
    s = re.sub(r"\b(a|an|the)\b", " ", s)
    return " ".join(s.split())

def em(pred, gold): return float(norm(pred) == norm(gold))
def f1(pred, gold):
    p, g = norm(pred).split(), norm(gold).split()
    if not p or not g: return float(p == g)
    common = {}
    for w in p:
        if w in g: common[w] = min(p.count(w), g.count(w))
    same = sum(common.values())
    if same == 0: return 0.0
    prec, rec = same / len(p), same / len(g)
    return 2 * prec * rec / (prec + rec)

def _search(row, query, top_k=4):
    ctx = row.get("context") or {}
    qwords = set(re.findall(r"[a-z0-9]+", str(query).lower())) or set(re.findall(r"[a-z0-9]+", row["question"].lower()))
    chunks = []
    for title, sents in zip(ctx.get("title") or [], ctx.get("sentences") or []):
        for sent in sents:
            sw = set(re.findall(r"[a-z0-9]+", sent.lower()))
            score = len(qwords & sw) / (1 + len(sw)) ** 0.35 + (0.3 if any(w in str(title).lower() for w in qwords) else 0)
            chunks.append((score, f"[{title}] {sent}"))
    chunks.sort(key=lambda x: -x[0])
    return "\n".join(c[1] for c in chunks[:top_k])

def _llm():
    from evolution.baselines import _make_client
    return _make_client()

def run_vanilla(q):
    client, cfg = _llm()
    r = client.chat.completions.create(model=cfg.model, temperature=0.0, max_tokens=120,
        messages=[{"role": "system", "content": "回答事实问题，只输出简短答案。"},
                  {"role": "user", "content": q["question"]}])
    return (r.choices[0].message.content or "").strip()

def run_react(row):
    client, cfg = _llm()
    total = 0
    msgs = [{"role": "system", "content": '你是 ReAct 助手。可用工具 search_hotpot(question_id, query)。只返回 JSON：调用 {"action":"call_tool","tool":"search_hotpot","args":{"question_id":"...","query":"..."}} 或最终 {"action":"final","answer":"简短答案"}'},
            {"role": "user", "content": f"question_id={row['id']}\n问题：{row['question']}"}]
    from shared.llm_json import extract_json_dict
    ans = ""
    for _ in range(4):
        r = client.chat.completions.create(model=cfg.model, messages=msgs, temperature=0.0, max_tokens=500)
        total += getattr(r.usage, "total_tokens", 0) or 0
        raw = (r.choices[0].message.content or "").strip()
        obj = extract_json_dict(raw) or {}
        if str(obj.get("action", "")).lower() == "final" or "answer" in obj:
            ans = str(obj.get("answer") or raw); break
        args = obj.get("args") or {}
        if isinstance(args, str):
            try: args = json.loads(args)
            except Exception: args = {}
        obs = _search(row, args.get("query") or row["question"])
        msgs += [{"role": "assistant", "content": raw}, {"role": "user", "content": f"检索结果：\n{obs}\n请返回最终答案 JSON。"}]
        ans = obs
    return ans, total

def _http(method, url, payload=None, timeout=180):
    data = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))

def main():
    rows = json.loads(DATA.read_text(encoding="utf-8"))[:MAX_ROWS]
    out = {"benchmark": f"{BENCH_NAME}({len(rows)})", "arms": {}}
    # Vanilla
    v_preds, v_tokens = [], 0
    for row in rows:
        p = run_vanilla(row); v_preds.append(p)
    out["arms"]["vanilla"] = {"em": sum(em(p, r["answer"]) for p, r in zip(v_preds, rows)) / len(rows),
                              "f1": sum(f1(p, r["answer"]) for p, r in zip(v_preds, rows)) / len(rows),
                              "sample": [{"q": rows[0]["question"], "pred": v_preds[0], "gold": rows[0]["answer"]}]}
    # ReAct
    rp, rt = [], []
    for row in rows:
        p, t = run_react(row); rp.append(p); rt.append(t)
    out["arms"]["react_search"] = {"em": sum(em(p, r["answer"]) for p, r in zip(rp, rows)) / len(rows),
                                   "f1": sum(f1(p, r["answer"]) for p, r in zip(rp, rows)) / len(rows), "tokens": sum(rt)}
    # SOLAR Scavenger with local MCP search
    import pymysql
    from shared.config import get_mysql_config
    from evolution.seed import ensure_database
    cfg = dict(get_mysql_config()); base = dict(cfg); base["database"] = None
    conn = pymysql.connect(host=base["host"], port=int(base["port"]), user=base["user"], password=str(base["password"]), charset="utf8mb4", autocommit=True)
    cur = conn.cursor(); cur.execute(f"DROP DATABASE IF EXISTS `{DB}`"); cur.close(); conn.close()
    cfg["database"] = DB; ensure_database(cfg)
    ws = ROOT / "evolution_runs" / "hotpot_phase1_ws"; shutil.rmtree(ws, ignore_errors=True); ws.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy(); env.update({"SOLAR_MYSQL_DB": DB, "SOLAR_TOOL_WORKSPACE": str(ws),
        "SOLAR_DISABLE_SELFHEAL": "1", "SOLAR_DISABLE_MCP_BROKER": "1", "SOLAR_DISABLE_ENGINEER_MCP": "1",
        "SOLAR_DISABLE_REDIS": "1", "LANGFUSE_TRACING_ENABLED": "false", "PYTHONUTF8": "1"})
    from engineer.tools.builtin.agent_factory import attach_local_mcp
    att = json.loads(attach_local_mcp("scavenger", command=sys.executable,
        args_json=json.dumps(["-m", "shared.tools.mcp.hotpot_server"]),
        env_json=json.dumps({"HOTPOT_DATA_FILE": str(DATA)}), tool_names="search_hotpot"))
    print("attach:", json.dumps(att, ensure_ascii=False)[:300], flush=True)
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "scavenger.api:app", "--host", "127.0.0.1", "--port", "7862", "--log-level", "warning"],
                            cwd=str(ROOT), env=env, stdout=open(ROOT / "_history" / "hotpot_scavenger.log", "w", encoding="utf-8"), stderr=subprocess.STDOUT)
    log_path = ROOT / "_history" / "hotpot_scavenger.log"
    try:
        for _ in range(80):
            try:
                if _http("GET", "http://127.0.0.1:7862/api/health", None, timeout=3).get("status") == "ok": break
            except Exception: time.sleep(0.5)
        sp, s_tokens = [], 0
        solar_traces = []
        for i, row in enumerate(rows):
            instr = (f"请回答问题。\nquestion_id: {row['id']}\n问题：{row['question']}\n"
                     "调用一次 search_hotpot(question_id, query) 检索资料后，立即用 reply 给出简短最终答案（只输出答案）。")
            before = log_path.stat().st_size if log_path.exists() else 0
            res = _http("POST", "http://127.0.0.1:7862/api/task",
                        {"instruction": instr, "input_files": [], "task_id": f"hotpot_{i}_{row['id']}", "user_id": "hotpot_eval"}, timeout=240)
            sp.append(str(res.get("message") or res.get("error") or "")); s_tokens += 0
            try:
                raw = log_path.read_bytes()[before:].decode("utf-8", errors="replace")
                lines = [re.sub(r"^\[[^\]]+\]\s*", "", l).strip() for l in raw.splitlines()]
                solar_traces.append([l for l in lines if any(k in l for k in ("选择状态", "调用工具", "reply 收到", "任务完成", "工具不存在", "任务失败"))][:20])
            except Exception:
                solar_traces.append([])
        out["arms"]["solar_scavenger"] = {"em": sum(em(p, r["answer"]) for p, r in zip(sp, rows)) / len(rows),
                                          "f1": sum(f1(p, r["answer"]) for p, r in zip(sp, rows)) / len(rows),
                                          "sample": [{"q": rows[0]["question"], "pred": sp[0], "gold": rows[0]["answer"]}]}
        out["questions"] = [
            {"id": row.get("id"), "type": row.get("type", ""), "question": row["question"],
             "gold": row["answer"], "vanilla": vp, "react_search": rp[i], "solar_scavenger": sp[i],
             "vanilla_em": em(vp, row["answer"]), "react_em": em(rp[i], row["answer"]), "solar_em": em(sp[i], row["answer"]),
             "solar_trace": solar_traces[i]}
            for i, (row, vp) in enumerate(zip(rows, v_preds))
        ]
    finally:
        try: proc.terminate(); proc.wait(timeout=5)
        except Exception:
            try: proc.kill()
            except Exception: pass
        try:
            conn = pymysql.connect(host=base["host"], port=int(base["port"]), user=base["user"], password=str(base["password"]), charset="utf8mb4", autocommit=True)
            cur = conn.cursor(); cur.execute(f"DROP DATABASE IF EXISTS `{DB}`"); cur.close(); conn.close()
        except Exception: pass
        shutil.rmtree(ws, ignore_errors=True)
    out_path = Path(os.environ.get("BENCH_OUT_FILE", str(ROOT / "_history" / "hotpotqa_phase1_results.json")))
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: {kk: vv for kk, vv in v.items() if kk != "sample"} for k, v in out["arms"].items()}, ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
