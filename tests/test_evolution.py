"""自进化核心组件离线测试（使用独立 MySQL 库，不依赖外部 LLM/HTTP 服务）。"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TEST_DB = os.getenv("SOLAR_TEST_DB", "solar_evo_unit")
os.environ["SOLAR_MYSQL_DB"] = TEST_DB
os.environ["SOLAR_DISABLE_REDIS"] = "1"
os.environ["SOLAR_DISABLE_AUTO_REPAIR"] = "1"
os.environ["SOLAR_EVOLUTION_ENABLED"] = "1"

from shared.config import get_mysql_config
from shared.tools.builtin.bench_tools import calculator, text_stats
from evolution.seed import ensure_database


class FakeEngineer:
    class _Client:
        class chat:
            class completions:
                @staticmethod
                def create(**kwargs):
                    raise RuntimeError("offline test: LLM disabled")

    def __init__(self):
        self.client = self._Client()
        self.model = "offline"


class EvolutionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="solar_evo_test_"))
        cls.workspace = cls.tmp / "workspace"
        cls.workspace.mkdir(parents=True, exist_ok=True)
        cls.error_dir = cls.tmp / "errors"
        os.environ["SOLAR_TOOL_WORKSPACE"] = str(cls.workspace)
        os.environ["SOLAR_ERROR_DIR"] = str(cls.error_dir)
        (cls.workspace / "secret_test.txt").write_text("UNIT-TOKEN-777", encoding="utf-8")
        cls.cfg = dict(get_mysql_config())
        cls.cfg["database"] = TEST_DB
        # 重建测试库
        import pymysql

        conn = pymysql.connect(
            host=cls.cfg["host"], port=int(cls.cfg["port"]), user=cls.cfg["user"],
            password=str(cls.cfg["password"]), charset="utf8mb4", autocommit=True,
        )
        cur = conn.cursor()
        cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB}`")
        cur.close()
        conn.close()
        ensure_database(cls.cfg)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)
        # 清理单元测试生成的工具文件
        gen_dir = ROOT / "shared" / "tools" / "generated"
        for p in gen_dir.glob("unit_*.py"):
            try:
                p.unlink()
            except Exception:
                pass

    def test_bench_tools(self):
        self.assertEqual(calculator("128*37+19"), "4755")
        self.assertIn("words=4", text_stats("alpha beta gamma delta"))
        self.assertIn("chars=22", text_stats("alpha beta gamma delta"))
        self.assertIn("失败", calculator("__import__('os').system('echo x')"))

    def test_tool_registry_seed_and_execute(self):
        from shared.tools.registry import ToolRegistry

        reg = ToolRegistry()
        reg.init_mysql(self.cfg)
        self.assertGreaterEqual(reg.load_tools_for_agent("creator"), 4)
        self.assertIn("calculator", reg.list_tools("creator"))
        res = asyncio.run(reg.execute("calculator", expression="21*2"))
        self.assertEqual(res[0], "42")

    def test_generate_and_rollback_tool(self):
        from shared.tools.factory import generate_local_tool, rollback_generated_tool

        code = '''
def run(**kwargs):
    return f"unit-echo:{kwargs.get('text','')}"
'''
        params = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}
        out = generate_local_tool(
            "unit_echo", "unit test echo tool", code, params, ["creator"], {"text": "hi"}, mysql_config=self.cfg
        )
        data = json.loads(out)
        self.assertEqual(data["status"], "ok", data)
        self.assertEqual(data["smoke"]["output"], "unit-echo:hi")
        from shared.tools.registry import ToolRegistry

        reg = ToolRegistry()
        reg.init_mysql(self.cfg)
        reg.load_tools_for_agent("creator")
        self.assertIn("unit_echo", reg.list_tools("creator"))
        rb = json.loads(rollback_generated_tool("unit_echo", ["creator"], mysql_config=self.cfg))
        self.assertTrue(rb["removed_file"])
        reg.load_tools_for_agent("creator")
        self.assertNotIn("unit_echo", reg.list_tools("creator"))

    def test_repair_loop_offline_fallback(self):
        import pymysql
        from evolution.recorder import record_error
        from engineer.repair import repair_error
        from shared.error_logger import get_error_logger

        # 清空历史 errors 记录，避免 error_id 冲突
        if self.error_dir.exists():
            shutil.rmtree(self.error_dir)
        import shared.error_logger as el

        el._error_logger = None
        eid = record_error(
            agent="creator",
            original_task="请读取工作区文件 secret_test.txt 并返回 token",
            error_type="tool_execution_error",
            message="❌ 工具不存在: unit_read_file",
            tool_name="unit_read_file",
            args={"file_path": "secret_test.txt"},
            task_id="unit_task_1",
            user_id="unit_user",
            auto_dispatch=False,
        )
        res = asyncio.run(repair_error(FakeEngineer(), eid))
        self.assertEqual(res["status"], "fixed", res)
        self.assertEqual(get_error_logger().get_error(eid)["status"], "fixed")
        from shared.tools.registry import ToolRegistry

        reg = ToolRegistry()
        reg.init_mysql(self.cfg)
        reg.load_tools_for_agent("creator")
        self.assertIn("unit_read_file", reg.list_tools("creator"))
        out, _ = asyncio.run(reg.execute("unit_read_file", file_path="secret_test.txt"))
        self.assertIn("UNIT-TOKEN-777", out)
        # 经验已写入并可按查询召回
        from evolution.experience import get_lessons

        lessons = get_lessons("creator", "读取工作区文件 secret_test.txt", mysql_config=self.cfg)
        self.assertTrue(lessons)
        self.assertTrue(any("unit_read_file" in l["lesson"] for l in lessons))
        # 清理生成的 unit_read_file
        from shared.tools.factory import rollback_generated_tool

        rollback_generated_tool("unit_read_file", ["creator"], mysql_config=self.cfg)


if __name__ == "__main__":
    unittest.main(verbosity=2)
