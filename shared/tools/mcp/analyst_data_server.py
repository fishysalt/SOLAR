"""Analyst 配套本地 MCP Server（stdio JSON-RPC，只读数据分析工具）。

工具：analyze_table_csv / calculate_expression / text_metrics / regex_extract / json_extract。
由 Engineer 通过 attach_local_mcp 工具挂载给功能子 Agent（如 Analyst）。
"""

from __future__ import annotations

import ast
import csv
import io
import json
import operator
import re
import sys
from collections import Counter
from typing import Any, Dict, List


def _calc(expression: str) -> str:
    expr = str(expression or "").strip()
    if not expr or len(expr) > 300:
        raise ValueError("表达式为空或过长")
    ops = {
        ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
        ast.Mod: operator.mod, ast.Pow: operator.pow,
        ast.USub: operator.neg, ast.UAdd: operator.pos,
    }

    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in ops:
            left, right = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Pow) and abs(float(right)) > 100:
                raise ValueError("指数过大")
            return ops[type(node.op)](left, right)
        if isinstance(node, ast.UnaryOp) and type(node.op) in ops:
            return ops[type(node.op)](ev(node.operand))
        raise ValueError("仅支持数字与 + - * / // % ** 运算")
    tree = ast.parse(expr, mode="eval")
    val = ev(tree)
    if isinstance(val, float) and val.is_integer():
        val = int(val)
    return str(val)


def _analyze_csv(csv_text: str, delimiter: str = ",", max_rows: int = 1000) -> str:
    text = str(csv_text or "")
    if not text.strip():
        raise ValueError("csv_text 为空")
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter or ","))
    if not rows:
        raise ValueError("无法解析 CSV")
    header = rows[0]
    body = rows[1:1 + max(1, min(5000, int(max_rows or 1000)))]
    columns: Dict[str, Any] = {}
    for i, name in enumerate(header):
        vals = [(r[i] if i < len(r) else "") for r in body]
        missing = sum(1 for v in vals if str(v).strip() == "")
        nums = []
        for v in vals:
            try:
                if str(v).strip() != "":
                    nums.append(float(str(v).strip()))
            except Exception:
                pass
        info: Dict[str, Any] = {"count": len(vals), "missing": missing, "unique": len(set(vals))}
        if nums:
            info["numeric_count"] = len(nums)
            info["sum"] = round(sum(nums), 4)
            info["mean"] = round(sum(nums) / len(nums), 4)
            info["min"] = min(nums)
            info["max"] = max(nums)
        else:
            info["top_values"] = Counter(vals).most_common(3)
        columns[str(name or f"col_{i + 1}")] = info
    return json.dumps({
        "row_count": len(body), "truncated": len(rows) - 1 > len(body),
        "columns": columns, "header": header, "sample_rows": body[:3],
    }, ensure_ascii=False, indent=2)


def _text_metrics(text: str) -> str:
    s = str(text or "")
    lines = s.splitlines()
    words = re.findall(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]", s)
    cjk = [w for w in words if "\u4e00" <= w <= "\u9fff"]
    latin = [w.lower() for w in words if w.isascii() and len(w) >= 2]
    top = Counter(latin + cjk).most_common(10)
    return json.dumps({
        "chars": len(s), "chars_no_space": len(re.sub(r"\s+", "", s)),
        "lines": len(lines), "non_empty_lines": sum(1 for l in lines if l.strip()),
        "word_like_count": len(words), "cjk_char_count": len(cjk),
        "top_terms": top,
    }, ensure_ascii=False, indent=2)


def _regex_extract(text: str, pattern: str, group: int = 0, limit: int = 50) -> str:
    if not pattern:
        raise ValueError("pattern 为空")
    if len(pattern) > 500:
        raise ValueError("pattern 过长")
    matches = []
    for m in re.finditer(pattern, str(text or "")):
        try:
            matches.append(m.group(int(group or 0)))
        except Exception:
            matches.append(m.group(0))
        if len(matches) >= max(1, min(200, int(limit or 50))):
            break
    return json.dumps({"count": len(matches), "matches": matches}, ensure_ascii=False)


def _json_extract(json_text: str, path: str = "") -> str:
    try:
        obj = json.loads(str(json_text or ""))
    except Exception as e:
        raise ValueError(f"JSON 解析失败: {e}")
    if path:
        cur = obj
        for part in re.split(r"\.(?![^\[]*\])", path):
            if part == "":
                continue
            m = re.match(r"^([^\[\]]+)(?:\[(\d+)\])?$", part)
            if not m:
                raise ValueError(f"路径非法: {part}")
            key, idx = m.group(1), m.group(2)
            if isinstance(cur, dict):
                cur = cur.get(key)
            elif isinstance(cur, list) and key.isdigit():
                cur = cur[int(key)]
            else:
                cur = None
            if idx is not None and isinstance(cur, list) and int(idx) < len(cur):
                cur = cur[int(idx)]
            if cur is None:
                break
        obj = cur
    text = json.dumps(obj, ensure_ascii=False, indent=2)
    return text[:12000]


TOOLS = [
    {
        "name": "analyze_table_csv",
        "description": "分析 CSV 表格文本：返回行数、列数、缺失值、数值列统计（和/均值/最小/最大）与样例数据。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "csv_text": {"type": "string", "description": "CSV 文本内容"},
                "delimiter": {"type": "string", "description": "分隔符，默认逗号"},
                "max_rows": {"type": "integer", "description": "最多分析行数，默认1000"},
            },
            "required": ["csv_text"],
        },
    },
    {
        "name": "calculate_expression",
        "description": "安全计算数学表达式（仅数字与 + - * / // % ** 括号）。",
        "inputSchema": {
            "type": "object",
            "properties": {"expression": {"type": "string", "description": "数学表达式，如 (12+3)*4/2"}},
            "required": ["expression"],
        },
    },
    {
        "name": "text_metrics",
        "description": "统计文本字符数、行数、词数、中文字数和高频词。",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "待统计文本"}},
            "required": ["text"],
        },
    },
    {
        "name": "regex_extract",
        "description": "从文本中按正则表达式提取匹配内容。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"}, "pattern": {"type": "string"},
                "group": {"type": "integer"}, "limit": {"type": "integer"},
            },
            "required": ["text", "pattern"],
        },
    },
    {
        "name": "json_extract",
        "description": "解析 JSON 文本并按点号路径提取字段（如 data.items[0].name）。",
        "inputSchema": {
            "type": "object",
            "properties": {"json_text": {"type": "string"}, "path": {"type": "string"}},
            "required": ["json_text"],
        },
    },
]

_TOOL_MAP = {t["name"]: t for t in TOOLS}


def _dispatch(name: str, args: Dict[str, Any]) -> str:
    args = args if isinstance(args, dict) else {}
    if name == "analyze_table_csv":
        return _analyze_csv(args.get("csv_text", ""), args.get("delimiter", ","), args.get("max_rows", 1000))
    if name == "calculate_expression":
        return _calc(args.get("expression", ""))
    if name == "text_metrics":
        return _text_metrics(args.get("text", ""))
    if name == "regex_extract":
        return _regex_extract(args.get("text", ""), args.get("pattern", ""), args.get("group", 0), args.get("limit", 50))
    if name == "json_extract":
        return _json_extract(args.get("json_text", ""), args.get("path", ""))
    raise ValueError(f"未知工具: {name}")


def _send(obj: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        method = str(req.get("method") or "")
        rid = req.get("id")
        if method.startswith("notifications/"):
            continue
        try:
            if method == "initialize":
                result = {
                    "protocolVersion": (req.get("params") or {}).get("protocolVersion", "2024-11-05"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "AnalystDataMCP", "version": "1.0.0"},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                params = req.get("params") or {}
                output = _dispatch(str(params.get("name") or ""), params.get("arguments") or {})
                result = {"content": [{"type": "text", "text": output}], "isError": False}
            else:
                if rid is not None:
                    _send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {method}"}})
                continue
            if rid is not None:
                _send({"jsonrpc": "2.0", "id": rid, "result": result})
        except Exception as e:
            if rid is not None:
                if method == "tools/call":
                    _send({"jsonrpc": "2.0", "id": rid,
                           "result": {"content": [{"type": "text", "text": f"工具执行失败: {e}"}], "isError": True}})
                else:
                    _send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": str(e)}})


if __name__ == "__main__":
    main()
