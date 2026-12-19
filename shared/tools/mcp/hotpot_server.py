"""HotpotQA 本地只读检索 MCP Server（stdio JSON-RPC，无外部工具/无费用）。"""
from __future__ import annotations
import json, os, re, sys
from pathlib import Path
from typing import Any, Dict, List

_DATA = None
_BY_ID = {}

def _load():
    global _DATA, _BY_ID
    if _DATA is None:
        path = os.environ.get("HOTPOT_DATA_FILE", "")
        rows = json.loads(Path(path).read_text(encoding="utf-8")) if path and Path(path).exists() else []
        _DATA = rows
        _BY_ID = {str(r.get("id")): r for r in rows}
    return _BY_ID

def _tok(s: str) -> List[str]:
    return re.findall(r"[a-z0-9]+", str(s).lower())

def search_hotpot(question_id: str = "", query: str = "", top_k: int = 4) -> str:
    row = _load().get(str(question_id))
    if not row:
        return "未找到 question_id 对应的资料"
    ctx = row.get("context") or {}
    titles = ctx.get("title") or []
    sentences = ctx.get("sentences") or []
    qwords = set(_tok(query) or _tok(row.get("question", "")))
    chunks = []
    for title, sents in zip(titles, sentences):
        for i, sent in enumerate(sents):
            sw = set(_tok(sent))
            overlap = len(qwords & sw)
            score = overlap / (1 + len(sw)) ** 0.35 + (0.3 if any(w in str(title).lower() for w in qwords) else 0)
            chunks.append((score, f"[{title}] {sent}"))
    chunks.sort(key=lambda x: -x[0])
    k = max(1, min(8, int(top_k or 4)))
    return "\n".join(c[1] for c in chunks[:k])

TOOLS = [{
    "name": "search_hotpot",
    "description": "在 HotpotQA 本题的候选段落中检索与 query 相关的句子。",
    "inputSchema": {"type": "object", "properties": {
        "question_id": {"type": "string"}, "query": {"type": "string"},
        "top_k": {"type": "integer"}}, "required": ["question_id", "query"]},
}]

def _send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n"); sys.stdout.flush()

def main():
    for line in sys.stdin:
        line = line.strip()
        if not line: continue
        try: req = json.loads(line)
        except Exception: continue
        method, rid = str(req.get("method") or ""), req.get("id")
        if method.startswith("notifications/"): continue
        try:
            if method == "initialize":
                res = {"protocolVersion": (req.get("params") or {}).get("protocolVersion", "2024-11-05"),
                       "capabilities": {"tools": {}}, "serverInfo": {"name": "HotpotSearchMCP", "version": "1.0"}}
            elif method == "ping": res = {}
            elif method == "tools/list": res = {"tools": TOOLS}
            elif method == "tools/call":
                p = req.get("params") or {}
                out = search_hotpot(**(p.get("arguments") or {}))
                res = {"content": [{"type": "text", "text": out}], "isError": False}
            else:
                if rid is not None: _send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Method not found"}})
                continue
            if rid is not None: _send({"jsonrpc": "2.0", "id": rid, "result": res})
        except Exception as e:
            if rid is not None: _send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": str(e)}})

if __name__ == "__main__":
    main()
