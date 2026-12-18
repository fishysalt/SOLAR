"""MCP Broker 离线测试：百炼/腾讯云适配器策略、注册与回滚、Engineer 内置 broker 工具。"""

import json
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TEST_DB = os.getenv("SOLAR_TEST_MCP_BROKER_DB", "solar_mcp_broker_unit")
os.environ["SOLAR_MYSQL_DB"] = TEST_DB
os.environ["SOLAR_DISABLE_REDIS"] = "1"
os.environ["SOLAR_JUDGE_AUTO_RESTART"] = "0"
os.environ["LANGFUSE_TRACING_ENABLED"] = "false"

from shared.config import get_mysql_config
from evolution.seed import ensure_database
from shared.tools.mcp import broker as broker_mod
from shared.tools.mcp.broker import BailianAdapter, TencentAdapter, MCPBroker, _ensure_broker_tables


def _cfg():
    c = dict(get_mysql_config())
    c["database"] = TEST_DB
    return c


def _query(sql, params=None):
    import pymysql
    cfg = _cfg()
    conn = pymysql.connect(
        host=cfg["host"], port=int(cfg["port"]), user=cfg["user"],
        password=str(cfg["password"]), database=TEST_DB,
        charset="utf8mb4", autocommit=True, cursorclass=pymysql.cursors.DictCursor,
    )
    try:
        cur = conn.cursor()
        cur.execute(sql, params or ())
        rows = cur.fetchall()
        cur.close()
        return rows
    finally:
        conn.close()


class MCPBrokerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import pymysql
        cfg = _cfg()
        conn = pymysql.connect(host=cfg["host"], port=int(cfg["port"]), user=cfg["user"],
                               password=str(cfg["password"]), charset="utf8mb4", autocommit=True)
        cur = conn.cursor()
        cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB}`")
        cur.close()
        conn.close()
        ensure_database(cfg)
        _ensure_broker_tables()
        from shared.tools.registry import ToolRegistry
        tr = ToolRegistry()
        tr.init_mysql(cfg)
        tr._ensure_tables()

    def setUp(self):
        for t in ("mcp_broker_acquisitions", "mcp_server_configs", "mcp_agent_tools"):
            try:
                _query(f"DELETE FROM `{t}`")
            except Exception:
                pass

    def _bailian_env(self):
        return {"BAILIAN_WORKSPACE_ID": "ws_test_123", "DASHSCOPE_API_KEY": "sk-test-secret"}

    def test_bailian_search_acquire_policy_and_redaction(self):
        ad = BailianAdapter(self._bailian_env())
        self.assertTrue(ad.available())
        calls = []

        def fake_req(method, path, *, params=None, body=None, timeout=25.0):
            calls.append((method, path, params))
            if path == "/tools/recommend":
                return {"success": True, "data": [
                    {"mcp_code": "weather1", "tool_name": "maps_weather", "tool_description": "查询天气",
                     "tool_input_schema": {"type": "object", "properties": {"city": {"type": "string"}}}},
                ]}
            if path == "/weather1":
                return {"success": True, "data": {
                    "mcp_code": "weather1", "server_name": "weather-mcp", "server_status": "ACTIVATED",
                    "server_type": "HTTP", "description": "天气查询",
                    "dashscope_endpoint": "https://ws_test_123.cn-beijing.maas.aliyuncs.com/api/v1/mcps/weather1/mcp",
                }}
            return {"success": False, "error_msg": "unexpected"}

        ad._req = fake_req
        cands = ad.search("北京天气", top_n=3)
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["provider"], "bailian")
        self.assertEqual(cands[0]["tool_name"], "maps_weather")
        self.assertTrue(cands[0]["read_only"])
        self.assertEqual(cands[0]["risk"], "low")

        fake_tools = [
            {"name": "maps_weather", "description": "天气查询", "inputSchema": {"type": "object", "properties": {"city": {"type": "string"}}}},
            {"name": "delete_weather", "description": "删除", "inputSchema": {"type": "object", "properties": {}}},
        ]
        with patch.object(broker_mod, "_probe_http_mcp", return_value=(True, fake_tools, "")):
            res = ad.acquire("weather1", tool_names=["maps_weather"], allow_paid=False)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["tools"], ["maps_weather"])
        self.assertEqual(res["config"]["headers"]["Authorization"], "Bearer sk-test-secret")
        safe_view = {k: v for k, v in res.items() if k != "config"}
        self.assertNotIn("sk-test-secret", json.dumps(safe_view, ensure_ascii=False))

        # 未开通 + 禁止自动开通 → 拒绝
        def fake_req_inactive(method, path, *, params=None, body=None, timeout=25.0):
            if path == "/newserver":
                return {"success": True, "data": {"server_name": "new", "server_status": "INACTIVE", "description": "new mcp"}}
            return {"success": False}
        ad._req = fake_req_inactive
        r2 = ad.acquire("newserver", allow_activate=False)
        self.assertFalse(r2["ok"])
        self.assertIn("未开通", r2["error"])

        # 高风险/付费类不允许自动开通
        def fake_req_paid(method, path, *, params=None, body=None, timeout=25.0):
            if path == "/paid":
                return {"success": True, "data": {"server_name": "video generate", "server_status": "INACTIVE", "description": "generate video image"}}
            return {"success": False}
        ad._req = fake_req_paid
        r3 = ad.acquire("paid", allow_paid=False, allow_activate=True)
        self.assertFalse(r3["ok"])
        self.assertIn("高风险", r3["error"])

    def test_tencent_acquire_readonly_filter(self):
        ad = TencentAdapter({"TENCENTCLOUD_SECRET_ID": "sid", "TENCENTCLOUD_SECRET_KEY": "skey", "TENCENTCLOUD_REGION": "ap-guangzhou"})
        self.assertTrue(ad.available())
        fake_tools = [
            {"name": "DescribeInstances", "description": "查询实例", "inputSchema": {"type": "object"}},
            {"name": "TerminateInstances", "description": "销毁实例", "inputSchema": {"type": "object"}},
            {"name": "QueryTask", "description": "查询任务", "inputSchema": {"type": "object"}},
            {"name": "RunCommand", "description": "执行命令", "inputSchema": {"type": "object"}},
        ]
        with patch.object(broker_mod, "_probe_stdio_mcp", return_value=(True, fake_tools, "")):
            r = ad.acquire("tencent-cvm", allow_paid=False)
        self.assertTrue(r["ok"], r)
        self.assertIn("DescribeInstances", r["tools"])
        self.assertNotIn("TerminateInstances", r["tools"])
        self.assertNotIn("RunCommand", r["tools"])
        self.assertEqual(r["config"]["server_type"], "stdio")
        self.assertEqual(r["config"]["env"]["TENCENTCLOUD_REGION"], "ap-guangzhou")
        self.assertIn("mcp<2", r["config"]["args"])
        # 搜索命中
        cs = ad.search("CVM 云服务器 实例")
        self.assertTrue(any(c["server_ref"] == "tencent-cvm" for c in cs))
        # 非白名单包被拒绝
        bad = ad.acquire("evil-mcp")
        self.assertFalse(bad["ok"])

    def test_broker_register_reload_rollback_and_safe_return(self):
        env = {**self._bailian_env(), "TENCENTCLOUD_SECRET_ID": "sid", "TENCENTCLOUD_SECRET_KEY": "skey", "TENCENTCLOUD_REGION": "ap-guangzhou"}
        b = MCPBroker(env)
        fake_res = {
            "ok": True, "provider": "bailian", "server_ref": "weather1", "server_name": "weather-mcp",
            "status": "ACTIVATED", "endpoint": "https://example.invalid/mcp",
            "config": {
                "server_type": "http", "base_url": "https://example.invalid/mcp",
                "headers": {"Authorization": "Bearer secret-token"}, "env": {}, "timeout": 240,
                "tools": [{"name": "maps_weather", "description": "天气", "input_schema": {"type": "object", "properties": {}}}],
                "server_name": "weather-mcp",
            },
            "tools": ["maps_weather"],
        }
        reloaded = []
        b.bailian.acquire = lambda *a, **k: fake_res
        b._reload_agent = lambda agent: (reloaded.append(agent) or True)
        res = b.acquire("bailian", "weather1", target_agent="creator", register=True)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["registration"]["ok"])
        self.assertEqual(res["registration"]["reloaded"], True)
        self.assertEqual(reloaded, ["creator"])
        self.assertNotIn("secret-token", json.dumps({k: v for k, v in res.items() if k not in ("config",)}, ensure_ascii=False))
        cfg_rows = _query("SELECT * FROM mcp_server_configs WHERE agent_name='creator'")
        self.assertEqual(len(cfg_rows), 1)
        self.assertEqual(cfg_rows[0]["server_name"], "BL_weather1")
        tool_rows = _query("SELECT * FROM mcp_agent_tools WHERE agent_name='creator' AND server_name='BL_weather1'")
        self.assertEqual([t["tool_name"] for t in tool_rows], ["maps_weather"])
        acq = _query("SELECT * FROM mcp_broker_acquisitions WHERE target_agent='creator'")
        self.assertEqual(acq[0]["status"], "active")
        # 回滚
        rb = b.rollback("creator", "bailian", "weather1")
        self.assertTrue(rb["ok"], rb)
        self.assertEqual(_query("SELECT COUNT(*) c FROM mcp_server_configs WHERE agent_name='creator'")[0]["c"], 0)
        self.assertEqual(_query("SELECT COUNT(*) c FROM mcp_agent_tools WHERE agent_name='creator'")[0]["c"], 0)
        self.assertEqual(_query("SELECT status FROM mcp_broker_acquisitions")[0]["status"], "rolled_back")

    def test_engineer_mcp_market_tools_registered_and_guard_policy(self):
        from engineer.tools.builtin.mcp_market import MCP_MARKET_TOOLS, mcp_market_search
        names = {t["name"] for t in MCP_MARKET_TOOLS}
        self.assertEqual(names, {"mcp_market_search", "mcp_market_acquire", "mcp_market_call", "mcp_market_rollback"})
        fake_broker = SimpleNamespace(search=lambda q, provider="", top_n=6: [{
            "provider": "bailian", "server_ref": "weather1", "server_name": "weather",
            "tool_name": "maps_weather", "description": "天气", "server_status": "ACTIVATED",
            "risk": "low", "read_only": True,
        }])
        with patch("shared.tools.mcp.broker.get_broker", return_value=fake_broker):
            out = json.loads(mcp_market_search("查询天气", top_n=3))
        self.assertTrue(out["ok"])
        self.assertEqual(out["candidates"][0]["server_ref"], "weather1")
        # 危险工具名直接被 Broker 拦截
        self.assertFalse(broker_mod.allow_call_tool_name("delete_file"))
        self.assertFalse(broker_mod.allow_call_tool_name("RunCommand"))
        self.assertTrue(broker_mod.allow_call_tool_name("DescribeInstances"))
        self.assertTrue(broker_mod.allow_call_tool_name("maps_weather"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
