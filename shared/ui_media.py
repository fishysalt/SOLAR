"""前端多模态辅助：从文本/任务结果中提取图片与视频并生成安全 HTML 预览。"""

from __future__ import annotations

import html
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, quote, unquote, urlparse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"}
VIDEO_EXTS = {".mp4", ".webm", ".mov", ".m4v"}
MEDIA_ROOTS = [
    PROJECT_ROOT / "creator" / "data",
    PROJECT_ROOT / "scavenger" / "data",
    PROJECT_ROOT / "engineer" / "data",
    PROJECT_ROOT / "conductor" / "data",
]
_URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)
_LOCAL_RE = re.compile(
    r"(?:[A-Za-z]:[\\/]|(?:creator|scavenger|engineer|conductor)[\\/]data[\\/])"
    r"[^\s\"'<>|]+?\.(?:png|jpe?g|gif|webp|bmp|mp4|webm|mov|m4v)",
    re.IGNORECASE,
)
_TRAILING = ".,;:!?，。；：！？、）】》>"


def _kind_by_ext(ext: str) -> Optional[str]:
    ext = (ext or "").lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    return None


def _kind_from_url(url: str) -> Optional[str]:
    try:
        parsed = urlparse(url)
        ext = Path(unquote(parsed.path)).suffix.lower()
        kind = _kind_by_ext(ext)
        if kind:
            return kind
        # 部分签名 URL 不在路径扩展名上，扫描路径/查询中的媒体后缀
        low = (parsed.path + "?" + parsed.query).lower()
        for e in list(IMAGE_EXTS) + list(VIDEO_EXTS):
            if e in low:
                return _kind_by_ext(e)
    except Exception:
        pass
    return None


def _safe_local_path(raw: str) -> Optional[Path]:
    try:
        text = raw.strip().strip('"').strip("'")
        p = Path(text)
        cands = [p] if p.is_absolute() else [PROJECT_ROOT / p] + [root / p for root in MEDIA_ROOTS]
        for cand in cands:
            try:
                resolved = cand.resolve()
            except Exception:
                continue
            if not resolved.is_file() or resolved.suffix.lower() not in (IMAGE_EXTS | VIDEO_EXTS):
                continue
            for root in MEDIA_ROOTS:
                try:
                    rr = root.resolve()
                    if os.path.commonpath([str(rr), str(resolved)]) == str(rr):
                        return resolved
                except Exception:
                    continue
    except Exception:
        pass
    return None


def extract_media(text: Any, api_base: Optional[str] = None, max_items: int = 8) -> List[Dict[str, str]]:
    raw = str(text or "")
    if not raw:
        return []
    normalized = raw.replace("\\/", "/").replace("\\u0026", "&").replace("&amp;", "&")
    base = (api_base or os.getenv("CONDUCTOR_API_URL") or "http://localhost:7860").rstrip("/")
    found: List[Dict[str, str]] = []
    seen = set()

    def add(kind: str, src: str, original: str = ""):
        if not kind or not src:
            return
        key = (kind, src)
        if key in seen or len(found) >= max_items:
            return
        seen.add(key)
        found.append({"kind": kind, "src": src, "original": original or src})

    # 1) 远程图片/视频 URL（Markdown 图片、裸链接、JSON 字符串里的 results 链接）
    for m in _URL_RE.finditer(normalized):
        url = m.group(0).rstrip(_TRAILING)
        # 去掉被 Markdown 语法粘连的尾巴
        if url.endswith(")") and "(" not in url:
            url = url[:-1]
        kind = _kind_from_url(url)
        if kind:
            add(kind, url, url)

    # 2) 本地图片/视频文件路径（通过 Conductor API 的 /api/media 安全预览）
    for m in _LOCAL_RE.finditer(normalized):
        path_text = m.group(0).rstrip(_TRAILING)
        resolved = _safe_local_path(path_text)
        if resolved is not None:
            kind = _kind_by_ext(resolved.suffix.lower())
            try:
                rel = resolved.relative_to(PROJECT_ROOT)
                rel_str = str(rel).replace("\\", "/")
            except Exception:
                rel_str = str(resolved)
            src = f"{base}/api/media?path={quote(rel_str, safe='')}"
            add(kind or "image", src, path_text)
    return found


def render_media_html(text: Any, api_base: Optional[str] = None, max_items: int = 8) -> str:
    items = extract_media(text, api_base=api_base, max_items=max_items)
    if not items:
        return ""
    blocks: List[str] = []
    for item in items:
        kind = item["kind"]
        src = html.escape(item["src"], quote=True)
        if kind == "image":
            blocks.append(
                f'<a href="{src}" target="_blank" rel="noopener">'
                f'<img src="{src}" alt="生成图片" loading="lazy" '
                f'style="max-width:280px;max-height:280px;border-radius:10px;'
                f'border:1px solid #e5e7eb;object-fit:contain;background:#fff;"/>'
                f'</a>'
            )
        else:
            blocks.append(
                f'<video controls playsinline preload="metadata" '
                f'style="max-width:520px;max-height:360px;border-radius:10px;background:#000;">'
                f'<source src="{src}" type="video/mp4"/>'
                f'<a href="{src}" target="_blank" rel="noopener">打开视频</a>'
                f'</video>'
            )
    return (
        '<div style="display:flex;flex-wrap:wrap;gap:10px;align-items:flex-start;margin-top:8px;">'
        + "".join(blocks)
        + "</div>"
    )
