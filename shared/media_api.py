"""为各 Agent FastAPI 注册安全的本地图片/视频预览路由 /api/media。"""

from __future__ import annotations

import mimetypes
import os
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MEDIA_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".mp4", ".webm", ".mov", ".m4v"}
MEDIA_ROOTS = [
    PROJECT_ROOT / "creator" / "data",
    PROJECT_ROOT / "scavenger" / "data",
    PROJECT_ROOT / "engineer" / "data",
    PROJECT_ROOT / "conductor" / "data",
]


def safe_media_path(raw_path: str) -> Optional[Path]:
    if not raw_path:
        return None
    try:
        p = Path(raw_path)
        candidates = [p] if p.is_absolute() else [PROJECT_ROOT / p] + [root / p for root in MEDIA_ROOTS]
        for cand in candidates:
            try:
                resolved = cand.resolve()
            except Exception:
                continue
            if resolved.suffix.lower() not in MEDIA_EXTS or not resolved.is_file():
                continue
            for root in MEDIA_ROOTS:
                try:
                    rr = root.resolve()
                    if os.path.commonpath([str(rr), str(resolved)]) == str(rr):
                        return resolved
                except Exception:
                    continue
    except Exception:
        return None
    return None


def register_media_route(app) -> None:
    try:
        from fastapi import HTTPException, Query
        from fastapi.responses import FileResponse
    except Exception:
        return
    if any(getattr(r, "path", "") == "/api/media" for r in getattr(app, "routes", [])):
        return

    @app.get("/api/media")
    async def get_media(path: str = Query(...)):
        resolved = safe_media_path(path)
        if resolved is None:
            raise HTTPException(status_code=404, detail="媒体文件不存在或不在允许目录")
        media_type = mimetypes.guess_type(str(resolved))[0] or "application/octet-stream"
        return FileResponse(str(resolved), media_type=media_type, filename=resolved.name)
