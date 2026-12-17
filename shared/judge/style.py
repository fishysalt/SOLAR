"""Judge 汇报口癖约束：每句句尾在标点前加“的说”。"""

from __future__ import annotations

import re


def enforce_de_style(text: str) -> str:
    """仅用于向用户/Conductor 的汇报文本；内部 JSON、代码与工具数据不要调用。"""
    if not text:
        return "汇报已完成的说。"
    lines = str(text).splitlines()
    out_lines = []
    for line in lines:
        if not line.strip():
            out_lines.append(line)
            continue
        # 按句子标点切分，保留标点
        parts = re.split(r"(?<=[。！？!?])", line)
        new_line = []
        for part in parts:
            if not part.strip():
                new_line.append(part)
                continue
            m = re.match(r"^(.*?)([。！？!?]+)$", part, re.S)
            if m:
                body, punct = m.group(1), m.group(2)
                if not body.rstrip().endswith("的说"):
                    body = body.rstrip() + "的说"
                new_line.append(body + punct)
            else:
                body = part.rstrip()
                if not body.endswith("的说"):
                    body += "的说"
                new_line.append(body + "。")
        out_lines.append("".join(new_line))
    result = "\n".join(out_lines).strip()
    return result or "汇报已完成的说。"
