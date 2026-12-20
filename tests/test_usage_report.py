# -*- coding: utf-8 -*-
"""回归测试：逐请求 Token 口径、近 7 天边界、缺失数据与 HTML 转义。"""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "usage_report.py"

A = "11111111-1111-1111-1111-111111111111"
B = "22222222-2222-2222-2222-222222222222"
C = "33333333-3333-3333-3333-333333333333"


def _ms(dt):
    return int(dt.timestamp() * 1000)


def _event(event_id, dt, model, inp, out, cached, raw_only=False, session_id=None,
           record_type="model-usage", message_id=None):
    total = inp + out
    provider = {"model": model}
    if message_id is not None:
        provider["messageId"] = message_id
    if raw_only:
        provider["rawUsage"] = {
            "prompt_tokens": inp, "completion_tokens": out,
            "prompt_cache_hit_tokens": cached,
        }
    else:
        provider["rawUsage"] = {
            "prompt_tokens": inp, "completion_tokens": out, "total_tokens": total,
            "prompt_cache_hit_tokens": cached, "prompt_cache_miss_tokens": inp - cached,
        }
        provider["usage"] = {
            "requests": 1, "inputTokens": inp, "outputTokens": out,
            "totalTokens": total, "inputTokensDetails": [{"cached_tokens": cached}],
        }
    record = {
        "id": event_id, "type": record_type,
        "providerData": provider, "_meta": {"baggage": "x=1"},
    }
    if dt is not None:
        record["timestamp"] = _ms(dt)
    if session_id is not None:
        record["sessionId"] = session_id
    return record


class UsageReportTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wb-usage-test-")
        root = Path(self._tmp.name)
        self.base = root / "data"
        project = self.base / "projects" / "project-x"
        project.mkdir(parents=True)
        now = datetime.now()
        self.now = now

        def midday(days_ago):
            d = now - timedelta(days=days_ago)
            return d.replace(hour=12, minute=0, second=0, microsecond=0)

        self.midday = midday
        con = sqlite3.connect(str(self.base / "workbuddy.db"))
        con.execute(
            "create table sessions (id text primary key, title text, custom_title text, "
            "model text, created_at integer, updated_at integer, last_activity_at integer, "
            "context_window integer, deleted_at integer, cwd text)"
        )
        con.execute(
            "create table session_usage (session_id text primary key, used integer, size integer, "
            "updated_at integer, credit_json text)"
        )
        con.execute(
            "insert into sessions values (?,?,?,?,?,?,?,?,?,?)",
            (A, "<script>alert(1)</script>", None, "model-a", _ms(now - timedelta(days=12)),
             _ms(now), _ms(now), 200000, None, "x"),
        )
        con.execute(
            "insert into sessions values (?,?,?,?,?,?,?,?,?,?)",
            (B, "只有上下文快照", None, "model-b", _ms(now - timedelta(days=8)),
             _ms(now), _ms(now - timedelta(hours=1)), 200000, None, "x"),
        )
        con.execute(
            "insert into session_usage values (?,?,?,?,?)",
            (A, 50000, 100000, _ms(now), json.dumps({"r1": 1.25, "r2": 2.0})),
        )
        con.execute(
            "insert into session_usage values (?,?,?,?,?)",
            (B, 900, 1000, _ms(now), json.dumps({"r3": 3.5})),
        )
        con.commit()
        con.close()

        a_lines = [
            json.dumps({"type": "message", "content": "not usage"}),
            json.dumps(_event("ev1", midday(0), "model-a", 1000, 100, 600, session_id=A)),
            json.dumps(_event("ev2", midday(6), "model-a", 400, 100, 200, raw_only=True, session_id=A)),
            json.dumps(_event("ev3", midday(7), "model-b", 200, 100, 50, session_id=A)),
            json.dumps(_event("ev4", midday(10), "model-b", 600, 100, 0, session_id=A)),
            # 国内版格式：usage 内嵌在 message / function_call 记录中。
            json.dumps(_event("msg-embed-1", midday(1), "model-a", 300, 50, 100,
                              session_id=A, record_type="message", message_id="embedded-1")),
            # 同一 messageId 重复出现（例如同时挂在 function_call 上）只计一次。
            json.dumps(_event("fc-dup-1", midday(1), "model-a", 300, 50, 100,
                              session_id=A, record_type="function_call", message_id="embedded-1")),
            json.dumps(_event("fc-2", midday(2), "model-a", 200, 25, 50,
                              session_id=A, record_type="function_call", message_id="embedded-2")),
            json.dumps(_event("ev1", midday(0), "model-a", 1000, 100, 600, session_id=A)),
            '{"type":"model-usage", broken',
        ]
        (project / (A + ".jsonl")).write_text(chr(10).join(a_lines) + chr(10), encoding="utf-8")

        sub = project / C / "subagents"
        sub.mkdir(parents=True)
        # 子代理记录有自己的 sessionId，但仍应通过 subagents 路径归属到父会话；且无 timestamp。
        (sub / "agent-test.jsonl").write_text(
            json.dumps(_event("ev5", None, "model-c", 50, 25, 10,
                              session_id="99999999-9999-9999-9999-999999999999")) + chr(10),
            encoding="utf-8",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, *args):
        env = os.environ.copy()
        env["WB_DATA_DIR"] = str(self.base)
        env["PYTHONIOENCODING"] = "utf-8"
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args],
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def test_aggregations_coverage_and_html(self):
        rep = json.loads(self._run("--json").stdout)
        t = rep["totals"]
        c = rep["coverage"]
        self.assertEqual(rep["schema_version"], 2)
        self.assertEqual(t["tokens"], 3250)
        self.assertEqual(t["input_tokens"], 2750)
        self.assertEqual(t["output_tokens"], 500)
        self.assertEqual(t["cached_tokens"], 1010)
        self.assertEqual(t["uncached_input_tokens"], 1740)
        self.assertEqual(t["requests"], 7)
        # 近 7 天 = 今天在内 7 个自然日：包含 today-6，不包含 today-7。
        self.assertEqual(t["today_tokens"], 1100)
        self.assertEqual(t["week_tokens"], 2175)
        self.assertEqual(t["credits"], 6.75)
        self.assertEqual(t["usage_sessions"], 2)
        self.assertEqual(t["context_sessions"], 2)
        self.assertEqual(t["sessions_without_usage"], 1)

        self.assertEqual(c["transcript_files"], 2)
        self.assertEqual(c["files_with_usage"], 2)
        self.assertEqual(c["usage_event_records"], 9)
        self.assertEqual(c["usage_events"], 7)
        self.assertEqual(c["duplicate_events"], 2)
        self.assertEqual(c["malformed_usage_lines"], 1)
        self.assertEqual(c["events_without_timestamp"], 1)
        self.assertEqual(c["sessions_with_snapshot_but_no_usage_events"], 1)
        self.assertEqual(c["sessions_with_usage_events_but_no_snapshot"], 1)
        self.assertEqual(c["subagent_usage_events"], 1)
        self.assertEqual(c["sessions_with_subagent_usage"], 1)
        self.assertEqual(c["usage_record_types"], {
            "model-usage": 6, "message": 1, "function_call": 2,
        })

        midday = self.midday
        day_map = {d["date"]: d["tokens"] for d in rep["by_day"]}
        self.assertEqual(len(rep["by_day"]), 6)
        self.assertEqual(day_map, {
            midday(10).strftime("%Y-%m-%d"): 700,
            midday(7).strftime("%Y-%m-%d"): 300,
            midday(6).strftime("%Y-%m-%d"): 500,
            midday(2).strftime("%Y-%m-%d"): 225,
            midday(1).strftime("%Y-%m-%d"): 350,
            midday(0).strftime("%Y-%m-%d"): 1100,
        })
        models = [(m["model"], m["tokens"], m["requests"]) for m in rep["by_model"]]
        self.assertEqual(models, [("model-a", 2175, 4), ("model-b", 1000, 2), ("model-c", 75, 1)])

        by_id = {s["session_id"]: s for s in rep["sessions"]}
        self.assertEqual(len(rep["sessions"]), 3)
        self.assertNotIn("99999999-9999-9999-9999-999999999999", by_id)
        a, b, c_row = by_id[A], by_id[B], by_id[C]
        self.assertTrue(a["has_usage_events"])
        self.assertEqual((a["tokens"], a["requests"]), (3175, 6))
        self.assertEqual(a["usage_models"], ["model-a", "model-b"])
        self.assertEqual((a["used"], a["size"], a["percent"]), (50000, 100000, 50.0))
        self.assertEqual(a["credits"], 3.25)
        self.assertFalse(b["has_usage_events"])
        self.assertEqual((b["tokens"], b["requests"]), (0, 0))
        self.assertEqual((b["used"], b["percent"], b["credits"]), (900, 90.0, 3.5))
        self.assertTrue(c_row["has_usage_events"])
        self.assertEqual((c_row["tokens"], c_row["requests"]), (75, 1))
        self.assertIsNone(c_row["last_usage_at"])
        self.assertIsNone(c_row["credits"])
        self.assertEqual(c_row["title"], "(未命名会话)")
        # 主会话与子代理分项：A 全部来自主会话，C 的用量来自子代理文件。
        self.assertEqual(a["main"]["tokens"], 3175)
        self.assertEqual(a["subagent"]["tokens"], 0)
        self.assertEqual(a["main"]["requests"], 6)
        self.assertEqual(c_row["main"]["tokens"], 0)
        self.assertEqual(c_row["subagent"]["tokens"], 75)
        self.assertEqual(c_row["subagent"]["requests"], 1)
        self.assertEqual(c_row["requests"], 1)

        out = Path(self._tmp.name) / "report.html"
        self._run("-o", str(out))
        page = out.read_text(encoding="utf-8")
        self.assertTrue(page.startswith("<!DOCTYPE html>"))
        import re
        self.assertEqual(re.findall(r"__[A-Z_]+__", page), [])
        for token in ("__GEN__", "__NOTICE__", "__T_TOKENS__", "__BARS__", "__SESSION_ROWS__"):
            self.assertNotIn(token, page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("3,250", page)
        self.assertIn("1,100", page)
        self.assertIn("2,175", page)
        self.assertIn("识别到 7 条去重后的 usage 记录", page)
        self.assertIn("model-usage 6", page)
        self.assertIn("function_call 2", page)
        self.assertIn("有 1 个没有逐请求记录", page)
        self.assertIn("没有带 usage 的记录", page)
        # 只有子代理会话 C 应出现拆分卡片：主会话 / 子代理 / 合计。
        self.assertEqual(page.count('class="tok-split"'), 1)
        self.assertIn('<span class="tok-label">主会话</span>', page)
        self.assertIn('<span class="tok-label">子代理</span>', page)
        self.assertIn("合计 75 tokens", page)
        self.assertIn("主会话 0 tokens（0 次） / 子代理 75 tokens（1 次）", page)
        self.assertNotIn("http://", page)
        self.assertNotIn("https://", page)


if __name__ == "__main__":
    unittest.main()
