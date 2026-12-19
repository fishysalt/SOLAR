"""工具注册器 - 支持 LLM 驱动的工具调用"""

import re
import inspect
from typing import Dict, List, Callable, Any, Optional
from dataclasses import dataclass


@dataclass
class ToolInfo:
    """工具信息"""
    name: str
    func: Callable
    description: str
    parameters: dict
    
    def to_schema(self) -> dict:
        """转换为 OpenAI 函数格式"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters
            }
        }


class ToolRegistry:
    """工具注册器（单例）"""
    
    _instance = None
    
    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance
    
    def __init__(self):
        if self._initialized:
            return
        self._initialized = True
        self._tools: Dict[str, ToolInfo] = {}
        print("🔧 engineer 工具注册器已初始化")
    
    def register(self, name: str, description: str, func: Callable, parameters: dict):
        """注册工具"""
        tool = ToolInfo(
            name=name,
            func=func,
            description=description,
            parameters=parameters
        )
        self._tools[name] = tool
        print(f"   🔧 注册工具: {name}")
    
    def register_multiple(self, tools: List[dict]):
        """批量注册"""
        for tool in tools:
            self.register(**tool)
    
    def get_tool(self, name: str) -> Optional[ToolInfo]:
        """获取工具"""
        return self._tools.get(name)
    
    def execute(self, name: str, **kwargs) -> str:
        """执行工具"""
        tool = self.get_tool(name)
        if not tool:
            return f"❌ 工具不存在: {name}"
        
        try:
            kwargs = self._normalize_kwargs(tool, kwargs)
            result = tool.func(**kwargs)
            return str(result)
        except Exception as e:
            return f"❌ 工具执行失败: {str(e)}"

    @staticmethod
    def _normalize_kwargs(tool: ToolInfo, kwargs: Dict[str, Any]) -> Dict[str, Any]:
        """把 LLM 常见的近义参数名映射到工具 schema，避免 query/keyword、tool_name/name 这类小错直接失败。"""
        props = {}
        try:
            props = (tool.parameters or {}).get("properties") or {}
        except Exception:
            props = {}
        sig_params = {}
        has_var_kw = False
        try:
            sig = inspect.signature(tool.func)
            for pname, p in sig.parameters.items():
                if p.kind == inspect.Parameter.VAR_KEYWORD:
                    has_var_kw = True
                elif p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
                    sig_params[pname] = p
        except Exception:
            pass
        allowed = set(props.keys()) | set(sig_params.keys())
        if not allowed and not has_var_kw:
            return kwargs
        if has_var_kw and not props:
            return kwargs
        # 仅在目标参数确实存在时使用近义映射
        alias_groups = [
            ("name", {"name", "tool_name", "tool", "func_name", "function_name"}),
            ("keyword", {"keyword", "query", "q", "search", "search_query", "term"}),
            ("text", {"text", "content", "input", "raw_text"}),
            ("message", {"message", "error", "error_message", "err"}),
            ("path", {"path", "file_path", "filename", "file"}),
            ("description", {"description", "desc"}),
            ("parameters", {"parameters", "params", "schema", "args_schema"}),
            ("target_agents", {"target_agents", "targets", "agent", "agents", "target_agent"}),
            ("category", {"category", "cat", "kind"}),
            ("code", {"code", "source", "implementation"}),
        ]
        alias_for = {}
        for canonical, aliases in alias_groups:
            if canonical in allowed:
                for a in aliases:
                    alias_for.setdefault(a, canonical)
        out = {}
        unknown = {}
        for k, v in kwargs.items():
            key = str(k)
            if key in allowed:
                out[key] = v
                continue
            canonical = alias_for.get(key)
            if canonical and canonical not in out:
                out[canonical] = v
                continue
            unknown[key] = v
        # 若仍缺必填参数且只剩一个未知值，尝试补到唯一缺失的必填参数
        required = []
        try:
            required = list((tool.parameters or {}).get("required") or [])
        except Exception:
            required = []
        if not required and len(sig_params) == 1:
            required = list(sig_params.keys())
        missing = [r for r in required if r not in out and r in allowed]
        if len(missing) == 1 and len(unknown) == 1:
            out[missing[0]] = next(iter(unknown.values()))
            unknown = {}
        # 多余参数：仅在函数不接受 **kwargs 时丢弃，避免 LLM 误填字段导致整个调用失败
        if not has_var_kw:
            return out
        out.update(unknown)
        return out
    
    def get_schemas(self) -> List[dict]:
        """获取所有工具的 schema"""
        return [tool.to_schema() for tool in self._tools.values()]
    
    def list_tools(self) -> List[str]:
        """列出所有工具名称"""
        return list(self._tools.keys())
    
    def get_tools_summary(self) -> str:
        """获取工具摘要"""
        if not self._tools:
            return "暂无可用工具"
        
        lines = ["## 可用工具列表\n"]
        for tool in self._tools.values():
            desc = str(tool.description or "")
            if len(desc) > 400:
                desc = desc[:400] + "…"
            lines.append(f"- **{tool.name}**: {desc}")
        return "\n".join(lines)

    def get_wait_time(self, tool_name: str) -> float:
        return 0.05

    def reload_agent_tools(self, agent_name: str = None) -> int:
        return len(self._tools)


# 全局单例
_tool_registry = None

def get_tool_registry() -> ToolRegistry:
    global _tool_registry
    if _tool_registry is None:
        _tool_registry = ToolRegistry()
    return _tool_registry
