"""经验/知识线（算法驱动 RAG + Lessons）离线自测与回归测试。

不调用任何 LLM / HTTP 服务，使用独立 MySQL 数据库（SOLAR_TEST_DB）。
"""

import json
import os
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TEST_DB = os.getenv("SOLAR_TEST_EXP_DB", "solar_exp_unit")
os.environ["SOLAR_MYSQL_DB"] = TEST_DB
os.environ["SOLAR_DISABLE_REDIS"] = "1"
os.environ["SOLAR_EVOLUTION_ENABLED"] = "0"
os.environ["SOLAR_DISABLE_AUTO_REPAIR"] = "1"

import pymysql
from shared.config import get_mysql_config
from shared.experience import (
    AGENTS,
    categories_for_tool,
    ensure_agent_experience_schema,
    extract_used_categories,
    finalize_injection_outcomes,
    get_tool_categories,
    match_categories,
    record_experience,
    record_injection,
    record_task_experience,
    register_tool_category,
    reset_schema_cache,
    retrieve_experience_context,
    safe_append_experience_context,
    safe_finalize_task_experience,
)
from shared.experience.store import _tables


def _cfg():
    cfg = dict(get_mysql_config())
    cfg["database"] = TEST_DB
    return cfg


def _query(sql, params=None):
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


class FakeAgent:
    def __init__(self, name):
        self.name = name


class FakeTask(SimpleNamespace):
    pass


class ExperienceKnowledgeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cfg = _cfg()
        conn = pymysql.connect(
            host=cfg["host"], port=int(cfg["port"]), user=cfg["user"],
            password=str(cfg["password"]), charset="utf8mb4", autocommit=True,
        )
        cur = conn.cursor()
        cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB}`")
        cur.execute(f"CREATE DATABASE `{TEST_DB}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        cur.close()
        conn.close()
        reset_schema_cache()
        for a in AGENTS:
            ensure_agent_experience_schema(a, cfg)

    def setUp(self):
        # 每个用例清空各 Agent 自己的经验/使用/工具映射表，类别表保留默认
        for a in AGENTS:
            t = _tables(a)
            _query(f"DELETE FROM `{t['experiences']}`")
            _query(f"DELETE FROM `{t['usage']}`")
            _query(f"DELETE FROM `{t['tool_categories']}`")
        # 清理自定义新类别
        _query("DELETE FROM `rag_categories_creator` WHERE name IN ('vr_generate')")
        _query("DELETE FROM `rag_categories_conductor` WHERE name IN ('vr_generate')")
        _query("DELETE FROM `rag_tool_categories_creator` WHERE tool_name='unit_vr_tool'")

    # ---------- 类别 / 工具映射 ----------
    def test_agent_tables_isolated(self):
        for a in AGENTS:
            t = _tables(a)
            _query(f"SELECT 1 FROM `{t['categories']}` LIMIT 1")
            _query(f"SELECT 1 FROM `{t['experiences']}` LIMIT 1")
            _query(f"SELECT 1 FROM `{t['usage']}` LIMIT 1")
        # 每个 Agent 有独立默认类别；scavenger 不应拥有 video_generate
        creator_cats = {r["name"] for r in _query("SELECT name FROM `rag_categories_creator`")}
        scav_cats = {r["name"] for r in _query("SELECT name FROM `rag_categories_scavenger`")}
        cond_cats = {r["name"] for r in _query("SELECT name FROM `rag_categories_conductor`")}
        self.assertIn("video_generate", creator_cats)
        self.assertNotIn("video_generate", scav_cats)
        self.assertIn("video_generate", cond_cats)
        self.assertIn("web_scrape", cond_cats)

    def test_tool_category_mapping_and_onboarding(self):
        # 现有工具规则映射（image_to_video 必须归 video 而非 image）
        self.assertEqual(get_tool_categories("creator", "modelstudio_wanx26_image_generation")[0], "image_generate")
        self.assertEqual(get_tool_categories("creator", "modelstudio_image_to_video_wan26_submit_task")[0], "video_generate")
        self.assertEqual(get_tool_categories("creator", "text_to_image")[0], "image_generate")
        self.assertEqual(get_tool_categories("creator", "text_to_audio")[0], "audio_generate")
        self.assertEqual(get_tool_categories("scavenger", "BaiduWebSearch")[0], "web_search")
        self.assertEqual(get_tool_categories("scavenger", "Douyin")[0], "web_scrape")
        self.assertEqual(get_tool_categories("engineer", "diagnose_error")[0], "error_fix")
        self.assertEqual(get_tool_categories("engineer", "generate_local_tool")[0], "tool_generate")

        # 新工具录入时可分配已有类别或创建新类别，并镜像到 conductor
        cat = register_tool_category("creator", "unit_vr_tool", category="vr_generate",
                                     keywords=["vr", "虚拟现实"], description="VR 生成")
        self.assertEqual(cat, "vr_generate")
        self.assertEqual(categories_for_tool("creator", "unit_vr_tool"), ["vr_generate"])
        self.assertIn("vr_generate", match_categories("creator", "用 VR 做一个场景"))
        # conductor 已被镜像同一类别，可匹配
        self.assertIn("vr_generate", match_categories("conductor", "用 VR 做一个场景"))

    def test_deterministic_category_matching(self):
        instr = "先生成一张哈基米的图片，然后根据这张图片生成那只猫到处乱跑的十五秒视频"
        mc = match_categories("creator", instr)
        self.assertIn("image_generate", mc)
        self.assertIn("video_generate", mc)
        mcond = match_categories("conductor", instr)
        self.assertIn("image_generate", mcond)
        self.assertIn("video_generate", mcond)
        # 无类别命中（简单问答）返回 []
        self.assertEqual(match_categories("conductor", "今天心情不错聊聊天"), [])
        self.assertEqual(match_categories("creator", "把它翻译成英文"), [])

    # ---------- 经验写入（多类别 / 多 Agent / 错误经验） ----------
    def test_record_multi_category_and_agent_isolation(self):
        task = FakeTask(
            task_id="seg_creator_1", instruction="先生成图片再生成15秒视频", user_id="u1",
            created_at=datetime.now() - timedelta(seconds=12), completed_at=datetime.now(),
            tool_events=[
                {"tool": "modelstudio_wanx26_image_generation", "args": {"prompt": "cat"},
                 "result": "img_url", "success": True, "error": "", "elapsed": 2.0,
                 "categories": ["image_generate"]},
                {"tool": "modelstudio_image_to_video_wan26_submit_task", "args": {"image": "img_url"},
                 "result": "video_task", "success": True, "error": "", "elapsed": 3.0,
                 "categories": ["video_generate"]},
            ],
            error="",
        )
        ids = record_task_experience("creator", task, True)
        self.assertEqual(len(ids), 2)
        rows = _query("SELECT id, category, success, is_error, events_json, instruction FROM `rag_experiences_creator` ORDER BY id")
        self.assertEqual({r["category"] for r in rows}, {"image_generate", "video_generate"})
        for r in rows:
            self.assertEqual(int(r["success"]), 1)
            self.assertEqual(int(r["is_error"]), 0)
            evs = json.loads(r["events_json"])
            self.assertEqual(len(evs), 1)
        # creator 表独立：conductor 表无记录
        self.assertEqual(_query("SELECT COUNT(*) c FROM `rag_experiences_conductor`")[0]["c"], 0)
        self.assertEqual(extract_used_categories("creator", task), ["image_generate", "video_generate"])

        # Conductor 把子 Agent 当复合工具：按子 Agent 返回的 used_categories 写入自己的经验
        ctask = FakeTask(
            task_id="seg_cond_1", instruction="先生成一张哈基米的图片，再生成猫乱跑视频", user_id="u1",
            created_at=datetime.now() - timedelta(seconds=5), completed_at=datetime.now(),
            tool_events=[{
                "tool": "call_agent:creator",
                "args": {"agent_name": "creator", "instruction": "生成图片再生成视频"},
                "result": "已完成", "success": True, "error": "", "elapsed": 4.0,
                "categories": ["image_generate", "video_generate"],
            }],
            error="",
        )
        cids = record_task_experience("conductor", ctask, True)
        self.assertEqual(len(cids), 2)
        cond_rows = _query("SELECT category FROM `rag_experiences_conductor`")
        self.assertEqual({r["category"] for r in cond_rows}, {"image_generate", "video_generate"})
        # creator 表未被 conductor 写入影响
        self.assertEqual(_query("SELECT COUNT(*) c FROM `rag_experiences_creator`")[0]["c"], 2)

    def test_error_experience_recorded_same_pattern(self):
        task = FakeTask(
            task_id="seg_err_1", instruction="生成一段15秒视频", user_id="u1",
            created_at=datetime.now() - timedelta(seconds=4), completed_at=datetime.now(),
            tool_events=[{
                "tool": "generate_video", "args": {"duration": 15},
                "result": "", "success": False, "error": "quota exceeded", "elapsed": 1.0,
                "categories": ["video_generate"],
            }],
            error="工具执行失败: quota exceeded",
        )
        ids = record_task_experience("creator", task, False)
        self.assertEqual(len(ids), 1)
        row = _query("SELECT category, success, is_error, error FROM `rag_experiences_creator` WHERE id=%s", (ids[0],))[0]
        self.assertEqual(row["category"], "video_generate")
        self.assertEqual(int(row["success"]), 0)
        self.assertEqual(int(row["is_error"]), 1)
        self.assertIn("quota exceeded", row["error"])

        # 无工具调用的失败任务落入 general 兜底且不会被检索命中
        empty_fail = FakeTask(task_id="seg_err_2", instruction="聊聊天", user_id="u1",
                              created_at=datetime.now(), completed_at=datetime.now(),
                              tool_events=[], error="LLM故障")
        ids2 = record_task_experience("creator", empty_fail, False)
        self.assertEqual(len(ids2), 1)
        row2 = _query("SELECT category FROM `rag_experiences_creator` WHERE id=%s", (ids2[0],))[0]
        self.assertEqual(row2["category"], "general")
        # 成功但无工具调用不写经验
        ok_no_tool = FakeTask(task_id="seg_ok_0", instruction="你好", user_id="u1",
                              created_at=datetime.now(), completed_at=datetime.now(),
                              tool_events=[], error="")
        self.assertEqual(record_task_experience("creator", ok_no_tool, True), [])

    # ---------- 检索 / 注入 / 战绩回填 / 价值排序 ----------
    def test_retrieval_multi_category_and_no_match(self):
        record_experience("creator", "s_img", "image_generate", "生成猫图片",
                          [{"tool": "text_to_image", "args": {"prompt": "cat"}, "result": "url", "success": True}],
                          True)
        record_experience("creator", "s_vid", "video_generate", "生成猫视频",
                          [{"tool": "generate_video", "args": {"duration": 15}, "result": "video", "success": True}],
                          True)
        instr = "先生成一张猫的图片，然后根据这张图片生成15秒视频"
        text, ids = retrieve_experience_context("creator", instr, "consume_1")
        self.assertEqual(len(ids), 2)
        self.assertIn("image_generate", text)
        self.assertIn("video_generate", text)
        self.assertIn("【历史经验参考", text)
        usages = _query("SELECT experience_id, segment_id, outcome FROM `rag_experience_usage_creator` WHERE segment_id='consume_1'")
        self.assertEqual(len(usages), 2)
        self.assertTrue(all(u["outcome"] is None for u in usages))
        # 无类别命中：不注入、不登记使用
        text2, ids2 = retrieve_experience_context("creator", "今天天气如何", "consume_2")
        self.assertEqual(text2, "")
        self.assertEqual(ids2, [])
        self.assertEqual(_query("SELECT COUNT(*) c FROM `rag_experience_usage_creator` WHERE segment_id='consume_2'")[0]["c"], 0)
        # 跨 Agent 隔离：conductor 没有这些经验
        t3, ids3 = retrieve_experience_context("conductor", instr, "consume_c1")
        self.assertEqual(ids3, [])

    def test_usage_outcome_and_value_ranking(self):
        # 两条同类别同文本经验：e_bad 最近10次全失败；e_good 最近10次9次成功
        bad_id = record_experience("creator", "s_bad", "video_generate", "生成视频",
                                   [{"tool": "generate_video", "args": {"d": 1}, "result": "v", "success": True}], True)
        good_id = record_experience("creator", "s_good", "video_generate", "生成视频",
                                    [{"tool": "generate_video", "args": {"d": 2}, "result": "v2", "success": True}], True)
        for i in range(10):
            record_injection("creator", [bad_id], f"bad_use_{i}")
            finalize_injection_outcomes("creator", f"bad_use_{i}", False)
            record_injection("creator", [good_id], f"good_use_{i}")
            finalize_injection_outcomes("creator", f"good_use_{i}", i >= 1)  # 9 成功 1 失败
        # 最近10条按 id DESC 取：最后一个胜败不影响多数
        rows = _query("SELECT outcome FROM `rag_experience_usage_creator` WHERE experience_id=%s AND outcome IS NOT NULL ORDER BY id DESC LIMIT 10", (good_id,))
        self.assertEqual(len(rows), 10)
        self.assertEqual(sum(int(r["outcome"]) for r in rows), 9)
        text, ids = retrieve_experience_context("creator", "帮我生成视频", "consume_rank", per_category=1)
        self.assertEqual(ids, [good_id], f"应优先高战绩经验; got ids={ids} text={text}")
        self.assertNotEqual(ids, [bad_id])

    def test_error_experience_can_be_high_value(self):
        err_id = record_experience("creator", "s_errv", "video_generate", "生成视频",
                                   [{"tool": "generate_video", "args": {"d": 3}, "result": "", "success": False,
                                     "error": "quota exceeded"}], False, error="quota exceeded")
        ok_id = record_experience("creator", "s_okv", "video_generate", "生成视频",
                                  [{"tool": "generate_video", "args": {"d": 4}, "result": "ok", "success": True}], True)
        # 让反面经验被使用10次：9次后续任务成功；普通成功经验10次全失败
        for i in range(10):
            record_injection("creator", [err_id], f"err_use_{i}")
            finalize_injection_outcomes("creator", f"err_use_{i}", i >= 1)
            record_injection("creator", [ok_id], f"ok_use_{i}")
            finalize_injection_outcomes("creator", f"ok_use_{i}", False)
        text, ids = retrieve_experience_context("creator", "生成视频", "consume_err", per_category=1)
        self.assertEqual(ids, [err_id])
        self.assertIn("反面经验", text)

    def test_task_hooks_inject_and_finalize_idempotent(self):
        record_experience("creator", "seed_1", "video_generate", "生成猫咪视频",
                          [{"tool": "generate_video", "args": {"duration": 15}, "result": "v", "success": True}], True)
        agent = FakeAgent("creator")
        task = FakeTask(task_id="seg_hook_1", instruction="请生成一段视频", user_id="u1",
                        created_at=datetime.now(), completed_at=datetime.now(),
                        isolated_memory=[
                            {"role": "system", "content": "permanent"},
                            {"role": "user", "content": "请生成一段视频"},
                        ],
                        tool_events=[{"tool": "generate_video", "args": {"duration": 15},
                                      "result": "video_ok", "success": True, "error": "",
                                      "elapsed": 1.0, "categories": ["video_generate"]}],
                        error="")
        ids = safe_append_experience_context(agent, task)
        self.assertEqual(len(ids), 1)
        self.assertEqual(task.isolated_memory[1]["role"], "system")
        self.assertIn("【历史经验参考", task.isolated_memory[1]["content"])
        self.assertEqual(task.isolated_memory[-1]["role"], "user")
        records = safe_finalize_task_experience(agent, task, True)
        self.assertEqual(len(records), 1)
        # 幂等：重复调用不重复写经验
        again = safe_finalize_task_experience(agent, task, True)
        self.assertEqual(again, [])
        rows = _query("SELECT COUNT(*) c FROM `rag_experiences_creator` WHERE segment_id='seg_hook_1'")
        self.assertEqual(rows[0]["c"], 1)
        # 注入经验战绩已回填为 1
        usage = _query("SELECT outcome FROM `rag_experience_usage_creator` WHERE segment_id='seg_hook_1'")
        self.assertTrue(usage and all(int(u["outcome"]) == 1 for u in usage))


if __name__ == "__main__":
    unittest.main(verbosity=2)
