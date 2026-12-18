"""SOLAR_MA Conductor UI（NiceGUI 纯前端 API 客户端）。

性能设计原则：
- 不在 UI 事件循环做同步网络/数据库访问：所有 HTTP 调用在后台线程执行；
- 不在 UI 进程实例化 Conductor（通过 Conductor API 读写），避免双 Conductor 状态分裂与重初始化；
- 页面容器常驻，切换只改变可见性并懒加载数据，不整页 clear/重建；
- 任务列表/信息流/系统情况按数据指纹局部刷新，无变化不重建 DOM；
- 过程消息节流汇总，避免每条过程日志触发整页重绘。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from nicegui import ui

from conductor.ui.components.avatar import get_avatar_html, DEFAULT_EMOTION, EMOTION_MAPPING
from conductor.ui.components.task_list import create_task_list
from conductor.ui.components.task_detail import create_task_detail
from shared.ui_media import render_media_html

import logging
logging.getLogger("nicegui").setLevel(logging.ERROR)


class IgnoreNiceGUIErrorFilter(logging.Filter):
    def filter(self, record):
        msg = record.getMessage()
        if "The parent slot of the element has been deleted." in msg:
            return False
        return True


logging.getLogger().addFilter(IgnoreNiceGUIErrorFilter())

API_BASE = (os.getenv("CONDUCTOR_API_URL") or "http://localhost:7860").rstrip("/")
USER_ID = "末"
REFRESH_INTERVAL = 2.0  # 秒
MAX_TASKS_DISPLAY = 50
MAX_MESSAGES = 400


# ========== 异步 API（后台线程执行，绝不阻塞 NiceGUI 事件循环） ==========

def _sync_request(method: str, path: str, payload: Optional[Dict[str, Any]] = None, timeout: float = 3.0) -> Dict[str, Any]:
    import requests
    url = API_BASE + path
    try:
        if method == "GET":
            resp = requests.get(url, timeout=timeout)
        else:
            resp = requests.post(url, json=payload or {}, timeout=timeout)
        if resp.status_code != 200:
            return {"_error": f"HTTP {resp.status_code}", "_status": resp.status_code}
        return resp.json()
    except Exception as e:
        return {"_error": f"{type(e).__name__}: {e}"}


async def api_get(path: str, timeout: float = 3.0) -> Dict[str, Any]:
    return await asyncio.to_thread(_sync_request, "GET", path, None, timeout)


async def api_post(path: str, payload: Optional[Dict[str, Any]] = None, timeout: float = 5.0) -> Dict[str, Any]:
    return await asyncio.to_thread(_sync_request, "POST", path, payload or {}, timeout)


def _fingerprint(obj: Any, length: int = 16) -> str:
    try:
        raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        return hashlib.md5(raw).hexdigest()[:length]
    except Exception:
        return str(hash(str(obj)))


def schedule(coro):
    try:
        asyncio.create_task(coro)
    except RuntimeError:
        pass


# ========== 状态与 UI 引用 ==========

class UIState:
    def __init__(self):
        self.current_page: str = "chat"  # chat | memory | control | stream | system
        self.current_task_id: Optional[str] = None
        self.current_view: str = "chat"  # chat | detail

        self.tasks: List[Dict[str, Any]] = []
        self.messages: List[Dict[str, str]] = []
        self.emotion: str = DEFAULT_EMOTION
        self.is_loading: bool = False
        self.error: Optional[str] = None

        self.task_status_cache: Dict[str, str] = {}
        self.tasks_fingerprint: Optional[str] = None
        self.rendered_message_count: int = 0
        self.last_activity_id: int = 0
        self.activity_ready: bool = False

        self.agent_status: Dict[str, Any] = {}
        self.memory_loaded: bool = False
        self.detail_fingerprint: Optional[str] = None
        self.detail_state_fingerprint: Optional[str] = None
        self.stream_fingerprint: Optional[str] = None
        self.system_fingerprint: Optional[str] = None
        self.is_polling: bool = False
        self.is_loading_memory: bool = False
        self.is_loading_control: bool = False
        self.is_loading_detail: bool = False
        self.is_loading_stream: bool = False
        self.is_loading_system: bool = False

    def set_task_detail(self, task_id: str):
        self.current_task_id = task_id
        self.current_view = "detail"
        self.detail_fingerprint = None
        self.detail_state_fingerprint = None

    def go_back(self):
        self.current_view = "chat"
        self.current_task_id = None
        self.detail_fingerprint = None
        self.detail_state_fingerprint = None

    def switch_page(self, page: str):
        self.current_page = page
        self.current_view = "chat"
        self.current_task_id = None
        self.detail_fingerprint = None
        self.detail_state_fingerprint = None


state = UIState()

# NiceGUI 元素引用（每个页面连接重新绑定）
page_buttons: Dict[str, Any] = {}
page_containers: Dict[str, Any] = {}
task_list_container = None
task_count_label = None
page_label = None
status_label = None
emotion_label = None
input_field = None
send_btn = None
chat_interface_box = None
chat_messages_container = None
chat_scroll = None
detail_box = None
detail_content = None
memory_content = None
control_content = None
stream_list_container = None
stream_status_label = None
system_content = None


def append_message(msg: Dict[str, str]) -> None:
    state.messages.append(msg)
    if len(state.messages) > MAX_MESSAGES:
        state.messages = state.messages[-MAX_MESSAGES:]
        state.rendered_message_count = min(state.rendered_message_count, len(state.messages))
    sync_chat_messages()


def sync_chat_messages() -> None:
    """只追加尚未渲染的新消息，不重建整个聊天区。"""
    if chat_messages_container is None:
        return
    try:
        start = max(0, min(state.rendered_message_count, len(state.messages)))
        with chat_messages_container:
            for idx in range(start, len(state.messages)):
                msg = state.messages[idx]
                role = msg.get("role", "user")
                content = msg.get("content", "")
                if role == "user":
                    ui.chat_message(text=content, sent=True)
                elif role == "process":
                    ui.label(content).classes("text-xs text-gray-400 font-mono w-full text-center py-0.5")
                else:
                    ui.chat_message(text=content, sent=False, avatar=get_avatar_html(state.emotion, 40))
                media_src = msg.get("media_text") or content
                media_html = render_media_html(media_src, api_base=API_BASE)
                if media_html:
                    ui.html(media_html).classes("w-full")
        state.rendered_message_count = len(state.messages)
        if chat_scroll is not None:
            try:
                chat_scroll.scroll_to(percent=100)
            except Exception:
                pass
    except Exception:
        pass


# ========== 任务与活动刷新 ==========

def _task_fp(tasks: List[Dict[str, Any]]) -> str:
    slim = []
    for t in tasks[-MAX_TASKS_DISPLAY:]:
        slim.append({
            "task_id": t.get("task_id"), "status": t.get("status"), "progress": t.get("progress"),
            "instruction": str(t.get("instruction", ""))[:80], "final_result": str(t.get("final_result", ""))[:80],
            "error": str(t.get("error", ""))[:80],
        })
    return _fingerprint(slim)


def rebuild_task_list_if_needed(force: bool = False) -> None:
    global task_list_container
    fp = _task_fp(state.tasks)
    if not force and fp == state.tasks_fingerprint:
        return
    state.tasks_fingerprint = fp
    if task_list_container is None:
        return
    try:
        task_list_container.clear()
        with task_list_container:
            create_task_list(
                tasks=state.tasks[-MAX_TASKS_DISPLAY:],
                on_task_click=show_task_detail,
                on_task_cancel=cancel_task,
                empty_message="暂无任务，发送消息开始吧",
            )
    except Exception:
        pass


def _update_status_footer() -> None:
    try:
        if task_count_label is not None:
            task_count_label.set_text(f"任务数: {len(state.tasks)}")
        if page_label is not None:
            page_label.set_text(f"页面: {state.current_page}")
        if emotion_label is not None:
            emotion_name = EMOTION_MAPPING.get(state.emotion, {}).get("name", "未知")
            emotion_label.set_text(f"情绪: {emotion_name}")
        if status_label is not None:
            if state.is_loading:
                status_label.set_text("⏳ 处理中...")
            elif state.error:
                status_label.set_text(f"❌ {str(state.error)[:30]}")
            else:
                status_label.set_text("🟢 就绪")
    except Exception:
        pass


def _handle_task_transitions(old_cache: Dict[str, str]) -> bool:
    """检测任务状态变化并追加聊天提示；返回是否刷新了任务详情。"""
    changed_detail = False
    for t in state.tasks:
        tid = t.get("task_id")
        status = t.get("status")
        if not tid:
            continue
        prev = state.task_status_cache.get(tid)
        state.task_status_cache[tid] = status
        if prev == status:
            continue
        if not state.activity_ready:
            # 首次加载基线，不为历史任务刷屏
            continue
        if status == "awaiting_confirmation":
            append_message({"role": "assistant", "content": f"💬 任务等待确认：{str(t.get('final_result') or '')[:500]}\n（可在任务详情点击「确认结束任务」，无操作将自动结束，或输入修改要求继续）",
                            "media_text": str(t.get('final_result') or '')})
        elif status == "completed":
            append_message({"role": "assistant", "content": f"✅ 任务已完成：{str(t.get('final_result') or '')[:500]}",
                            "media_text": str(t.get('final_result') or '')})
        elif status == "failed":
            append_message({"role": "assistant", "content": f"❌ 任务失败：{str(t.get('error') or '')[:500]}"})
        if state.current_view == "detail" and state.current_task_id == tid:
            changed_detail = True
    return changed_detail


def _consume_new_activity(activities: List[Dict[str, Any]]) -> None:
    if not activities:
        if not state.activity_ready:
            state.activity_ready = True
        return
    max_id = max(int(a.get("id") or 0) for a in activities)
    if not state.activity_ready:
        state.last_activity_id = max_id
        state.activity_ready = True
        return
    fresh = [a for a in activities if int(a.get("id") or 0) > state.last_activity_id]
    if not fresh:
        return
    state.last_activity_id = max_id
    show_categories = {"process", "decision", "call_agent", "callback", "judge_report", "task_done"}
    for a in fresh[-30:]:
        cat = a.get("category", "")
        if cat not in show_categories:
            continue
        ts = str(a.get("created_at", ""))[11:19]
        try:
            append_message({"role": "process", "content": f"─── {ts} [{cat}] {str(a.get('message', ''))[:360]} ───"})
        except Exception:
            pass


async def refresh_tasks_once(initial: bool = False) -> None:
    tasks_resp, activity_resp = await asyncio.gather(
        api_get(f"/api/tasks/{USER_ID}?limit=100", timeout=2.5),
        api_get("/api/activity?limit=100", timeout=2.5),
    )
    if isinstance(tasks_resp, dict) and not tasks_resp.get("_error"):
        new_tasks = tasks_resp.get("tasks") or []
        old_cache = dict(state.task_status_cache)
        state.tasks = new_tasks
        rebuild_task_list_if_needed()
        _handle_task_transitions(old_cache)
        if not initial and state.current_view == "detail" and state.current_task_id:
            # 仅当详情任务状态变化时刷新详情内容
            cur = next((t for t in state.tasks if t.get("task_id") == state.current_task_id), None)
            if cur is not None:
                new_fp = _fingerprint({"s": cur.get("status"), "r": cur.get("final_result"), "e": cur.get("error")})
                if state.detail_state_fingerprint and new_fp != state.detail_state_fingerprint:
                    schedule(load_task_detail(state.current_task_id))
    if isinstance(activity_resp, dict) and not activity_resp.get("_error"):
        activities = activity_resp.get("activities") or []
        _consume_new_activity(activities)
        if state.current_page == "stream" and state.current_view == "chat":
            render_stream_data(activities)
    _update_status_footer()


async def poll_cycle() -> None:
    if state.is_polling:
        return
    state.is_polling = True
    try:
        await refresh_tasks_once(initial=False)
        if state.current_page == "system" and state.current_view == "chat":
            await load_system()
        if state.current_page == "detail" or (state.current_page == "chat" and state.current_view == "detail"):
            # 详情由状态变化触发刷新，此处不重复请求
            pass
    except Exception as e:
        state.error = str(e)
        _update_status_footer()
    finally:
        state.is_polling = False


# ========== 页面切换 ==========

def update_page_buttons() -> None:
    for pid, btn in page_buttons.items():
        try:
            active = pid == state.current_page
            if active:
                btn.props("color=primary")
                try:
                    btn.props(remove="flat")
                except Exception:
                    pass
            else:
                btn.props("color=grey")
                try:
                    btn.props(add="flat")
                except Exception:
                    pass
        except Exception:
            pass


def _sync_chat_view_visibility() -> None:
    try:
        if state.current_view == "detail" and state.current_task_id:
            if chat_interface_box is not None:
                chat_interface_box.set_visibility(False)
            if detail_box is not None:
                detail_box.set_visibility(True)
        else:
            if chat_interface_box is not None:
                chat_interface_box.set_visibility(True)
            if detail_box is not None:
                detail_box.set_visibility(False)
    except Exception:
        pass


def switch_page(page: str) -> None:
    """同步切页：只切换容器可见性，数据加载异步执行。"""
    if page not in page_containers:
        page = "chat"
    state.switch_page(page)
    for pid, box in page_containers.items():
        try:
            box.set_visibility(pid == page)
        except Exception:
            pass
    update_page_buttons()
    if page == "chat":
        _sync_chat_view_visibility()
        _update_status_footer()
        return
    if page == "memory":
        schedule(load_memory(force=not state.memory_loaded))
    elif page == "control":
        schedule(load_control())
    elif page == "stream":
        schedule(load_stream(force=False))
    elif page == "system":
        schedule(load_system())
    _update_status_footer()


# ========== 对话/任务交互 ==========

def send_message(message: str) -> None:
    if not message.strip() or state.is_loading:
        return
    state.is_loading = True
    state.error = None
    append_message({"role": "user", "content": message})
    _update_status_footer()
    schedule(_send_message_async(message))


async def _send_message_async(message: str) -> None:
    try:
        resp = await api_post("/api/chat", {"user_id": USER_ID, "message": message}, timeout=8.0)
        if resp.get("_error"):
            raise RuntimeError(resp["_error"])
        task_id = resp.get("task_id")
        append_message({"role": "assistant", "content": f"✅ 任务已创建: {task_id}\n\n⏳ 正在后台处理，请查看侧边栏任务状态..."})
        state.emotion = "working"
    except Exception as e:
        state.error = f"发送失败: {e}"
        append_message({"role": "assistant", "content": f"❌ 发送失败: {e}"})
        try:
            ui.notify(state.error, type="negative")
        except Exception:
            pass
    finally:
        state.is_loading = False
        try:
            if input_field is not None:
                input_field.props("enable")
            if send_btn is not None:
                send_btn.enable()
        except Exception:
            pass
        _update_status_footer()
        schedule(refresh_tasks_once())


def cancel_task(task_id: str) -> bool:
    schedule(_cancel_task_async(task_id))
    return True


async def _cancel_task_async(task_id: str) -> None:
    resp = await api_post("/api/task/cancel", {"task_id": task_id, "reason": "user_cancelled"}, timeout=5.0)
    try:
        if resp.get("success"):
            ui.notify(f"✅ 任务 {task_id} 已取消", type="positive")
        else:
            ui.notify(f"取消失败: {resp.get('message') or resp.get('_error') or ''}", type="negative")
    except Exception:
        pass
    await refresh_tasks_once()


def show_task_detail(task_id: str) -> None:
    state.set_task_detail(task_id)
    _sync_chat_view_visibility()
    if detail_content is not None:
        try:
            detail_content.clear()
            with detail_content:
                ui.label("⏳ 加载任务详情...").classes("text-gray-400 p-4")
        except Exception:
            pass
    schedule(load_task_detail(task_id))


def go_back_to_chat() -> None:
    state.go_back()
    _sync_chat_view_visibility()
    _update_status_footer()


async def load_task_detail(task_id: str) -> None:
    if state.is_loading_detail:
        return
    state.is_loading_detail = True
    try:
        data = await api_get(f"/api/task/{task_id}", timeout=4.0)
        if state.current_view != "detail" or state.current_task_id != task_id:
            return
        if data.get("_error"):
            data = {"error": data.get("_error")}
        state.detail_state_fingerprint = _fingerprint({
            "s": data.get("status"), "r": data.get("final_result"), "e": data.get("error"),
        })
        state.detail_fingerprint = _fingerprint({
            "s": data.get("status"), "r": data.get("final_result"),
            "e": data.get("error"), "st": data.get("subtasks"),
        })
        _render_detail_content(task_id, data)
    except Exception as e:
        if state.current_view == "detail" and state.current_task_id == task_id and detail_content is not None:
            try:
                detail_content.clear()
                with detail_content:
                    ui.label(f"加载任务详情失败: {e}").classes("text-red-500 p-4")
            except Exception:
                pass
    finally:
        state.is_loading_detail = False


def _render_detail_content(task_id: str, task_data: Dict[str, Any]) -> None:
    if detail_content is None:
        return
    try:
        detail_content.clear()
        with detail_content:
            if "error" in task_data and task_data.get("error"):
                if "task_id" not in task_data:
                    ui.label(f"任务不存在或已被删除: {task_data.get('error', '')}").classes("text-gray-500 text-center w-full py-8")
                    ui.button("返回", on_click=go_back_to_chat).props("flat size=sm")
                    return
            create_task_detail(task_data=task_data, on_back=go_back_to_chat, on_cancel=cancel_task)
            status = task_data.get("status")
            if status in ("awaiting_confirmation", "running"):
                ui.separator().classes("mt-4")
                status_label_txt = "等待确认" if status == "awaiting_confirmation" else "执行中"
                ui.label(f"📝 回复当前任务 ({status_label_txt})").classes("font-bold text-sm text-gray-600")
                if status == "awaiting_confirmation":
                    with ui.row().classes("w-full items-center gap-3 mt-1"):
                        ui.button(
                            "✅ 确认结束任务",
                            on_click=lambda tid=task_id: schedule(_confirm_task_async(tid)),
                            color="positive",
                        )
                        timeout_s = int(task_data.get("awaiting_timeout_s") or 0)
                        if timeout_s > 0:
                            ui.label(f"⏱️ 无操作 {timeout_s} 秒后自动结束").classes("text-xs text-gray-500")
                with ui.row().classes("w-full items-end gap-2 mt-1"):
                    reply_input = ui.input(placeholder="输入指令... (回复'确认'结束任务，或输入修改要求)", value="").classes("flex-1")
                    reply_btn = ui.button("发送", color="primary")

                    async def do_reply():
                        msg = reply_input.value
                        if not msg:
                            return
                        reply_input.value = ""
                        reply_input.props("disable")
                        reply_btn.disable()
                        try:
                            resp = await api_post(f"/api/task/{task_id}/reply", {"message": msg}, timeout=8.0)
                            if resp.get("_error"):
                                ui.notify(f"回复失败: {resp['_error']}", type="negative")
                            else:
                                try:
                                    ui.notify(str(resp.get("message") or "已回复")[:200],
                                              type="positive" if "✅" in str(resp.get("message")) else "warning")
                                except Exception:
                                    pass
                            await refresh_tasks_once()
                            await load_task_detail(task_id)
                        finally:
                            try:
                                reply_input.props("enable")
                                reply_btn.enable()
                            except Exception:
                                pass

                    reply_input.on("keydown.enter", do_reply)
                    reply_btn.on_click(do_reply)
                if status == "awaiting_confirmation":
                    ui.label("💡 点击上方按钮结束，或输入 '确认' / 输入修改要求继续").classes("text-xs text-gray-400 mt-1")
                else:
                    ui.label("💡 输入修改要求，任务将继续处理").classes("text-xs text-gray-400 mt-1")
    except Exception:
        pass


async def _confirm_task_async(task_id: str) -> None:
    try:
        resp = await api_post(f"/api/task/{task_id}/confirm", {}, timeout=15.0)
        if resp.get("_error"):
            ui.notify(f"确认结束失败: {resp['_error']}", type="negative")
        elif resp.get("status") == "ok":
            ui.notify("✅ 任务已确认结束", type="positive")
        else:
            ui.notify(str(resp.get("message") or resp.get("error") or "确认结束返回未知状态"), type="warning")
    except Exception as e:
        try:
            ui.notify(f"确认结束异常: {e}", type="negative")
        except Exception:
            pass
    try:
        await refresh_tasks_once()
        await load_task_detail(task_id)
    except Exception:
        pass

# ========== 记忆页 ==========

async def load_memory(force: bool = False) -> None:
    if memory_content is None or state.is_loading_memory:
        return
    state.is_loading_memory = True
    try:
        try:
            memory_content.clear()
            with memory_content:
                ui.label("⏳ 加载记忆...").classes("text-gray-400 p-4")
        except Exception:
            pass
        perm, mems, docs, hot = await asyncio.gather(
            api_get("/api/memory/permanent", timeout=4.0),
            api_get("/api/memory/long-term?limit=50", timeout=4.0),
            api_get("/api/memory/rag-documents", timeout=4.0),
            api_get("/api/memory/rag-hot?limit=12", timeout=4.0),
        )
        state.memory_loaded = True
        _render_memory(perm, mems, docs, hot)
    except Exception as e:
        if memory_content is not None:
            try:
                memory_content.clear()
                with memory_content:
                    ui.label(f"加载记忆失败: {e}").classes("text-red-500 p-4")
            except Exception:
                pass
    finally:
        state.is_loading_memory = False


async def _delete_memory_async(memory_id: Any) -> None:
    resp = await api_post("/api/memory/long-term/delete", {"id": memory_id})
    try:
        ui.notify("✅ 已删除记忆" if resp.get("success") else f"❌ 删除失败: {resp.get('error', '')}",
                  type="positive" if resp.get("success") else "negative")
    except Exception:
        pass
    await load_memory(force=True)


async def _delete_rag_async(filename: str) -> None:
    resp = await api_post("/api/memory/rag-documents/delete", {"filename": filename})
    try:
        ui.notify("✅ 已删除文档" if resp.get("success") else f"❌ 删除失败: {resp.get('error', '')}",
                  type="positive" if resp.get("success") else "negative")
    except Exception:
        pass
    await load_memory(force=True)


def _render_memory(perm_resp: Dict[str, Any], mem_resp: Dict[str, Any], docs_resp: Dict[str, Any], hot_resp: Optional[Dict[str, Any]] = None) -> None:
    if memory_content is None:
        return
    try:
        memory_content.clear()
        with memory_content:
            ui.label("📝 记忆管理").classes("text-2xl font-bold")
            permanent = (perm_resp or {}).get("permanent") or {}
            with ui.expansion("📌 固定记忆 (permanent.yaml)", icon="pin_drop").classes("w-full"):
                if permanent:
                    for key, value in permanent.items():
                        ui.label(str(key)).classes("font-bold text-sm")
                        ui.label(str(value)[:500] + ("..." if len(str(value)) > 500 else "")).classes("text-sm text-gray-600 whitespace-pre-wrap")
                        ui.separator()
                else:
                    ui.label("固定记忆为空，请配置 conductor/memory/permanent.yaml").classes("text-gray-400")
            with ui.expansion("💾 长期记忆 (SQLite)", icon="storage").classes("w-full"):
                with ui.row().classes("w-full justify-between items-center"):
                    ui.label("所有已保存的长期记忆").classes("text-sm text-gray-500")
                    ui.button("刷新", on_click=lambda: schedule(load_memory(force=True))).props("flat size=sm")
                memories = (mem_resp or {}).get("memories") or []
                if not memories:
                    ui.label("暂无长期记忆").classes("text-gray-400 py-4")
                else:
                    for m in memories:
                        with ui.row().classes("w-full justify-between items-center border-b border-gray-100 py-2"):
                            with ui.column().classes("flex-1"):
                                ui.label(str(m.get("content", ""))[:200]).classes("text-sm")
                                with ui.row().classes("gap-4 text-xs text-gray-400"):
                                    ui.label(f"ID: {m.get('id')}")
                                    ui.label(f"分类: {m.get('category', 'general')}")
                                    ui.label(f"重要性: {m.get('importance', 0.5)}")
                                    ui.label(f"创建: {str(m.get('created_at', ''))[:16]}")
                            ui.button("删除", on_click=lambda mid=m.get("id"): schedule(_delete_memory_async(mid)), color="red").props("flat dense size=sm")
            with ui.expansion("📚 RAG 知识库", icon="book").classes("w-full"):
                with ui.row().classes("w-full justify-between items-center"):
                    ui.label("知识文档列表").classes("text-sm text-gray-500")
                    ui.button("刷新", on_click=lambda: schedule(load_memory(force=True))).props("flat size=sm")
                # 热门 RAG 经验条目（跨 Agent，带价值分数）
                hot_entries = (hot_resp or {}).get("entries") or []
                ui.label("🔥 热门 RAG 条目（按价值分数排序，跨 Agent 汇总）").classes("font-bold text-sm text-gray-600 mt-2")
                if not hot_entries:
                    ui.label("暂无 RAG 经验条目").classes("text-gray-400 py-2")
                else:
                    for entry in hot_entries:
                        with ui.row().classes("w-full justify-between items-start border-b border-gray-100 py-2 gap-3"):
                            with ui.column().classes("flex-1 gap-1"):
                                with ui.row().classes("items-center gap-2 flex-wrap"):
                                    score_val = float(entry.get("score") or 0.0)
                                    score_color = "green" if score_val >= 0.6 else ("orange" if score_val >= 0.35 else "grey")
                                    ui.badge(f"分数 {score_val:.3f}", color=score_color)
                                    ui.label(f"{entry.get('agent')} / {entry.get('category')}").classes("text-xs font-mono text-gray-500")
                                    if entry.get("is_hint"):
                                        ui.badge("hint", color="blue")
                                    ui.label(f"# {entry.get('id')}").classes("text-xs text-gray-400")
                                ui.label(str(entry.get("preview", ""))[:240]).classes("text-sm text-gray-800 whitespace-pre-wrap")
                                meta_parts = [
                                    f"帮助率 {float(entry.get('help_score') or 0):.2f}",
                                    f"时效 {float(entry.get('recency') or 0):.2f}",
                                    f"吸收 {float(entry.get('absorption_credit') or 0):.2f}",
                                    f"使用 {entry.get('usage_count', 0)} 次",
                                ]
                                if entry.get("tools"):
                                    meta_parts.append("工具: " + ", ".join(str(x) for x in entry.get("tools", [])[:3]))
                                ui.label(" · ".join(meta_parts)).classes("text-xs text-gray-400")
                                ui.label(f"创建: {str(entry.get('created_at', ''))[:16]}").classes("text-xs text-gray-400")
                ui.separator().classes("my-2")
                ui.label("📄 知识文档列表").classes("text-sm text-gray-500")
                docs = (docs_resp or {}).get("documents") or []
                if not docs:
                    ui.label("暂无知识文档").classes("text-gray-400 py-4")
                else:
                    for doc in docs:
                        with ui.row().classes("w-full justify-between items-center border-b border-gray-100 py-2"):
                            with ui.column().classes("flex-1"):
                                filename = doc.get("filename", "未知")
                                ui.label(str(filename)).classes("text-sm font-mono")
                                preview = doc.get("content_preview", "")
                                if preview:
                                    ui.label(str(preview)[:100] + ("..." if len(str(preview)) > 100 else "")).classes("text-xs text-gray-400")
                                ui.label(f"创建: {doc.get('created_at', '未知')}").classes("text-xs text-gray-400")
                            ui.button("删除", on_click=lambda f=filename: schedule(_delete_rag_async(f)), color="red").props("flat dense size=sm")
    except Exception:
        pass


# ========== 控制页 ==========

async def load_control() -> None:
    if control_content is None or state.is_loading_control:
        return
    state.is_loading_control = True
    try:
        try:
            control_content.clear()
            with control_content:
                ui.label("⏳ 探测子 Agent 状态...").classes("text-gray-400 p-4")
        except Exception:
            pass
        resp = await api_get("/api/agents/status", timeout=6.0)
        state.agent_status = (resp or {}).get("agents") or {}
        _render_control()
    except Exception as e:
        if control_content is not None:
            try:
                control_content.clear()
                with control_content:
                    ui.label(f"获取状态失败: {e}").classes("text-red-500 p-4")
            except Exception:
                pass
    finally:
        state.is_loading_control = False


def _render_control() -> None:
    if control_content is None:
        return
    try:
        control_content.clear()
        with control_content:
            ui.label("🤖 子Agent 控制").classes("text-2xl font-bold")
            ui.label("服务状态由 Conductor 后端并发探测（不阻塞前端切换）").classes("text-sm text-gray-500")
            with ui.row().classes("w-full justify-end"):
                ui.button("🔄 刷新状态", on_click=lambda: schedule(load_control())).props("flat size=sm")
            agent_display = {
                "creator": {"icon": "✨", "label": "Creator", "desc": "内容生成"},
                "scavenger": {"icon": "🔍", "label": "Scavenger", "desc": "信息收集"},
                "engineer": {"icon": "🔧", "label": "Engineer", "desc": "自进化引擎"},
                "judge": {"icon": "⚖️", "label": "Judge", "desc": "评估者"},
            }
            status_config = {
                "running": {"icon": "🟢", "color": "green", "label": "运行中"},
                "stopped": {"icon": "⚫", "color": "gray", "label": "已停止"},
                "error": {"icon": "🔴", "color": "red", "label": "异常"},
                "unknown": {"icon": "❓", "color": "gray", "label": "未知"},
            }
            for name, display in agent_display.items():
                st = state.agent_status.get(name, {"status": "unknown", "api_url": ""})
                st_txt = st.get("status", "unknown")
                cfg = status_config.get(st_txt, status_config["unknown"])
                with ui.card().classes("w-full"):
                    with ui.row().classes("w-full justify-between items-center"):
                        with ui.row().classes("items-center gap-4"):
                            ui.label(display["icon"]).classes("text-2xl")
                            ui.label(display["label"]).classes("font-bold text-lg font-mono")
                            ui.badge(cfg["label"], color=cfg["color"])
                            ui.label(f"API: {st.get('api_url', '未知')}").classes("text-xs text-gray-400")
                        with ui.row().classes("gap-2"):
                            ui.button("启动/停止请用 launch.py", on_click=lambda: ui.notify("请通过 launch.py 启动/停止服务", type="info")).props("flat dense size=sm")
                    ui.label(display["desc"]).classes("text-xs text-gray-400 mt-1")
            ui.button("← 返回对话", on_click=lambda: switch_page("chat")).props("flat size=sm")
    except Exception:
        pass


# ========== 信息流页 ==========

def _activity_fp(activities: List[Dict[str, Any]]) -> str:
    slim = [{"id": a.get("id"), "c": a.get("category"), "m": str(a.get("message", ""))[:120]} for a in activities]
    return _fingerprint(slim)


def render_stream_data(activities: List[Dict[str, Any]], force: bool = False) -> None:
    if stream_list_container is None:
        return
    fp = _activity_fp(activities)
    if not force and fp == state.stream_fingerprint:
        return
    state.stream_fingerprint = fp
    try:
        stream_list_container.clear()
        with stream_list_container:
            if not activities:
                ui.label("暂无信息流记录").classes("text-gray-400 text-sm")
            else:
                for item in reversed(activities):
                    cat = item.get("category", "info")
                    ts = str(item.get("created_at", ""))[:19]
                    with ui.row().classes("w-full items-start gap-2 border-b border-gray-100 py-1"):
                        ui.label(ts).classes("text-xs text-gray-400 font-mono whitespace-nowrap")
                        ui.label(f"[{cat}]").classes("text-xs text-blue-500 whitespace-nowrap")
                        ui.label(str(item.get("message", ""))).classes("text-sm text-gray-700 break-all")
        if stream_status_label is not None:
            stream_status_label.set_text(f"共 {len(activities)} 条（自动刷新，不阻塞切页）")
    except Exception:
        pass


async def load_stream(force: bool = False) -> None:
    if state.is_loading_stream:
        return
    state.is_loading_stream = True
    try:
        resp = await api_get("/api/activity?limit=100", timeout=3.0)
        if not resp.get("_error"):
            render_stream_data(resp.get("activities") or [], force=force)
        elif stream_status_label is not None:
            stream_status_label.set_text(f"暂时无法连接后端，保留旧数据: {resp.get('_error', '')[:60]}")
    finally:
        state.is_loading_stream = False


# ========== 系统情况页 ==========

def _system_fp(data: Dict[str, Any]) -> str:
    evals = data.get("evaluations") or []
    latest = evals[0] if evals else {}
    return _fingerprint({
        "latest": {"id": latest.get("id"), "status": latest.get("status"), "rt": str(latest.get("report_text", ""))[:120]},
        "n": len(evals),
        "overview": data.get("overview"),
        "pending": data.get("pending_triggers"),
    })


async def load_system(force: bool = False) -> None:
    if state.is_loading_system or system_content is None:
        return
    state.is_loading_system = True
    try:
        data = await api_get("/api/system/status", timeout=3.5)
        if data.get("_error"):
            return
        fp = _system_fp(data)
        if not force and fp == state.system_fingerprint:
            return
        state.system_fingerprint = fp
        _render_system(data)
    finally:
        state.is_loading_system = False


def _render_system(data: Dict[str, Any]) -> None:
    if system_content is None:
        return
    try:
        system_content.clear()
        with system_content:
            ui.label("🩺 系统情况（Judge 评估汇报）").classes("font-bold text-lg")
            evals = data.get("evaluations") or []
            if not evals:
                ui.label("Judge 尚未完成评估").classes("text-gray-400 text-sm")
            else:
                latest = evals[0]
                with ui.card().classes("w-full"):
                    ui.label(f"第 {latest.get('id')} 次评估 · {latest.get('status')}").classes("font-bold text-base")
                    reason = (
                        f"某 Agent 近期评分不健康（{latest.get('trigger_target')}）"
                        if latest.get("trigger_type") == "agent_unhealthy"
                        else "每 20 个 Conductor 主任务自动巡检"
                    )
                    ui.label(f"触发原因：{reason}").classes("text-sm text-gray-600")
                    ui.label(f"完成时间：{str(latest.get('finished_at') or latest.get('created_at') or '')[:19]}").classes("text-xs text-gray-400")
                    ui.label(str(latest.get("report_text") or "")).classes("text-sm text-gray-800 whitespace-pre-wrap")
                    acts = latest.get("actions") if isinstance(latest.get("actions"), dict) else {}
                    for r in (acts.get("results") if isinstance(acts, dict) else []) or []:
                        if not isinstance(r, dict):
                            continue
                        status = "成功" if r.get("ok") else "失败"
                        detail = r.get("error") or r.get("target_key") or ""
                        ui.label(f"· 处理 {r.get('action_type')}：{status} {str(detail)[:200]}").classes("text-xs text-gray-600")
            if evals:
                ui.label("历史评估").classes("font-bold text-sm mt-2")
                with ui.column().classes("w-full gap-1 overflow-y-auto").style("max-height: 260px;"):
                    for e in evals:
                        ui.label(f"第 {e.get('id')} 次 · {e.get('trigger_type')} · {str(e.get('created_at') or '')[:19]} · {e.get('status')}").classes("text-xs text-gray-500")
            overview = data.get("overview") or {}
            if overview:
                ui.label("近期评分/效率概览").classes("font-bold text-sm mt-2")
                scores = overview.get("scores") or {}
                metric_rows = overview.get("metrics") or {}
                with ui.row().classes("w-full gap-3 flex-wrap"):
                    for agent in sorted(set(scores.keys()) | set(metric_rows.keys())):
                        s = scores.get(agent) or {}
                        m = metric_rows.get(agent) or {}
                        if not s and not m:
                            continue
                        with ui.card().classes("min-w-[150px]"):
                            ui.label(agent).classes("font-bold text-sm")
                            if s:
                                ui.label(f"平均分: {s.get('avg_score')} ({s.get('count')}次)").classes("text-xs")
                            if m:
                                ui.label(f"tokens/task: {m.get('avg_tokens_per_task')}").classes("text-xs")
                                ui.label(f"约耗时/任务: {int((m.get('avg_duration_ms') or 0)/1000)}s").classes("text-xs")
    except Exception:
        pass


# ========== 主页面 ==========

def _build_chat_interface(parent) -> None:
    global input_field, send_btn, chat_scroll, chat_messages_container
    with parent:
        with ui.column().classes("w-full h-full gap-0 justify-between"):
            chat_scroll = ui.scroll_area().classes("w-full flex-1")
            with chat_scroll:
                chat_messages_container = ui.column().classes("w-full gap-2 p-4")
                if not state.messages:
                    with chat_messages_container:
                        ui.label("👋 你好！我是 Conductor，有什么可以帮你的？").classes("text-gray-400 text-center w-full py-8")
                state.rendered_message_count = 0
                sync_chat_messages()
            with ui.row().classes("w-full items-end gap-2 p-2 border-t border-gray-200 bg-white"):
                input_field = ui.input(placeholder="输入消息...").classes("flex-1")
                send_btn = ui.button("发送", color="primary")

                async def do_send_message():
                    if state.is_loading:
                        return
                    msg = input_field.value
                    if not msg:
                        return
                    input_field.value = ""
                    input_field.props("disable")
                    send_btn.disable()
                    send_message(msg)

                input_field.on("keydown.enter", do_send_message)
                send_btn.on_click(do_send_message)


def _build_detail_area(parent) -> None:
    global detail_content
    with parent:
        detail_content = ui.column().classes("w-full h-full overflow-y-auto")


def _build_memory_page(parent) -> None:
    global memory_content
    with parent:
        with ui.column().classes("w-full gap-4 p-4"):
            memory_content = ui.column().classes("w-full gap-4")
            ui.button("← 返回对话", on_click=lambda: switch_page("chat")).props("flat size=sm")


def _build_control_page(parent) -> None:
    global control_content
    with parent:
        with ui.column().classes("w-full gap-4 p-4"):
            control_content = ui.column().classes("w-full gap-4")
            ui.button("← 返回对话", on_click=lambda: switch_page("chat")).props("flat size=sm")


def _build_stream_page(parent) -> None:
    global stream_list_container, stream_status_label
    with parent:
        with ui.column().classes("w-full gap-2 p-4"):
            with ui.row().classes("w-full justify-between items-center"):
                ui.label("📡 Conductor 经手信息流（最近 100 条）").classes("font-bold text-lg")
                stream_status_label = ui.label("").classes("text-xs text-gray-400")
                ui.button("🔄 刷新", on_click=lambda: schedule(load_stream(force=True))).props("flat dense size=sm")
            with ui.column().classes("w-full gap-1 overflow-y-auto").style("max-height: calc(100vh - 280px);"):
                stream_list_container = ui.column().classes("w-full gap-1")
            ui.button("← 返回对话", on_click=lambda: switch_page("chat")).props("flat size=sm")


def _build_system_page(parent) -> None:
    global system_content
    with parent:
        with ui.column().classes("w-full gap-3 p-4"):
            with ui.row().classes("w-full justify-between items-center"):
                ui.label("🩺 系统情况").classes("font-bold text-lg")
                ui.button("🔄 刷新", on_click=lambda: schedule(load_system(force=True))).props("flat dense size=sm")
            system_content = ui.column().classes("w-full gap-3 overflow-y-auto").style("max-height: calc(100vh - 280px);")
            ui.button("← 返回对话", on_click=lambda: switch_page("chat")).props("flat size=sm")


@ui.page("/")
def main_page():
    global task_list_container, task_count_label, page_label, status_label, emotion_label
    global page_buttons, page_containers, chat_interface_box, detail_box

    # 每个页面连接重置元素引用与指纹缓存
    page_buttons = {}
    page_containers = {}
    state.current_page = "chat"
    state.current_view = "chat"
    state.current_task_id = None
    task_list_container = None
    task_count_label = None
    page_label = None
    status_label = None
    emotion_label = None
    chat_interface_box = None
    detail_box = None
    state.tasks_fingerprint = None
    state.stream_fingerprint = None
    state.system_fingerprint = None
    state.activity_ready = False
    state.last_activity_id = 0
    state.task_status_cache = {}
    state.rendered_message_count = 0
    state.is_polling = False
    state.is_loading_detail = False

    bg_path = Path(__file__).parent.parent / "backgrounds" / "background.gif"
    if bg_path.exists():
        ui.add_body_html(f"""
        <style>
            body {{
                background-image: url('file:///{bg_path}');
                background-size: cover;
                background-position: center;
                background-attachment: fixed;
            }}
            .nicegui-content {{
                background: rgba(255, 255, 255, 0.92);
                border-radius: 16px;
                margin: 20px;
                padding: 20px;
                min-height: calc(100vh - 40px);
                backdrop-filter: blur(8px);
            }}
        </style>
        """)

    with ui.column().classes("nicegui-content w-full"):
        # 标题栏
        with ui.row().classes("w-full justify-between items-center p-2 border-b border-gray-200"):
            with ui.row().classes("items-center gap-4"):
                ui.html(get_avatar_html(state.emotion, 50))
                ui.label("🎵 SOLAR_MA Conductor").classes("text-2xl font-bold")
                ui.label("v2.1").classes("text-sm text-gray-400")
            with ui.row().classes("items-center gap-2"):
                ui.label(f"用户: {USER_ID}").classes("text-sm text-gray-500")
                ui.button("🔄", on_click=lambda: schedule(refresh_tasks_once())).props("flat dense size=sm")

        # 页面切换按钮
        with ui.row().classes("w-full gap-2 p-2 border-b border-gray-200 bg-gray-50/50"):
            page_config = [
                {"id": "chat", "icon": "💬", "label": "对话"},
                {"id": "memory", "icon": "📝", "label": "记忆"},
                {"id": "control", "icon": "🤖", "label": "控制"},
                {"id": "stream", "icon": "📡", "label": "信息流"},
                {"id": "system", "icon": "🩺", "label": "系统情况"},
            ]
            for p in page_config:
                is_active = p["id"] == state.current_page
                btn = ui.button(
                    f"{p['icon']} {p['label']}",
                    on_click=lambda pid=p["id"]: switch_page(pid),
                    color="primary" if is_active else "grey",
                )
                btn.props("size=sm")
                if not is_active:
                    btn.props("flat")
                page_buttons[p["id"]] = btn

        # 主体：侧边栏 + 常驻主容器
        with ui.row().classes("w-full gap-4 mt-4 h-[calc(100vh-220px)]"):
            with ui.column().classes("w-80 h-full border-r border-gray-200 pr-4"):
                ui.label("📋 任务列表").classes("font-bold text-lg")
                task_list_container = ui.column().classes("w-full flex-1 overflow-y-auto gap-2")
            with ui.column().classes("flex-1 h-full overflow-hidden"):
                # 对话页：聊天区 + 详情区常驻
                page_containers["chat"] = ui.column().classes("w-full h-full")
                with page_containers["chat"]:
                    chat_interface_box = ui.column().classes("w-full h-full")
                    _build_chat_interface(chat_interface_box)
                    detail_box = ui.column().classes("w-full h-full")
                    _build_detail_area(detail_box)
                    detail_box.set_visibility(False)
                # 其他页面容器按需显示
                for pid, builder in (
                    ("memory", _build_memory_page),
                    ("control", _build_control_page),
                    ("stream", _build_stream_page),
                    ("system", _build_system_page),
                ):
                    box = ui.column().classes("w-full h-full overflow-y-auto")
                    page_containers[pid] = box
                    builder(box)
                    box.set_visibility(False)

        # 状态栏
        with ui.row().classes("w-full justify-between items-center p-2 border-t border-gray-200 text-xs text-gray-400"):
            task_count_label = ui.label("任务数: 0")
            page_label = ui.label(f"页面: {state.current_page}")
            emotion_label = ui.label(f"情绪: {EMOTION_MAPPING.get(state.emotion, {}).get('name', '未知')}")
            status_label = ui.label("🟢 就绪")
            ui.label("Conductor v2.1 | NiceGUI Async")

    # 后台异步初始化（不阻塞首次渲染）
    async def _bootstrap():
        try:
            await refresh_tasks_once(initial=True)
            rebuild_task_list_if_needed(force=True)
        except Exception:
            pass

    ui.timer(0.15, _bootstrap, once=True)
    ui.timer(REFRESH_INTERVAL, poll_cycle)


# ========== 启动 ==========

if __name__ in {"__main__", "__mp_main__"}:
    print("=" * 50)
    print("🎵 SOLAR_MA Conductor UI (NiceGUI 异步纯前端)")
    print("=" * 50)
    print(f"🔗 后端 API: {API_BASE}")
    print("🖥️  UI 地址: http://localhost:7960")
    print("=" * 50)

    ui.run(
        host="0.0.0.0",
        port=7960,
        title="SOLAR_MA Conductor",
        favicon="🎵",
        dark=False,
        show=False,
        reload=False,
    )
