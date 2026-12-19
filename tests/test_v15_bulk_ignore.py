"""批量忽略必须覆盖全量积压，保持终态和历史，且不发送回复。"""
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from localagent.config import Config
from localagent.db import DB, now
from localagent.notify import Notifier
from localagent.pipeline import Pipeline
from localagent.webapp import build_app


class NoSend:
    def reply(self, *args, **kwargs):
        raise AssertionError("忽略不能发送钉钉消息")

    reply_private = reply


class BulkIgnoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Config(self.tmp.name)
        self.cfg.agent = {"notify": {"ignore_cooldown_hours": 2}}
        self.db = DB(os.path.join(self.tmp.name, "test.sqlite"))
        self.addCleanup(self.db.conn.close)
        self.notifier = Notifier(self.cfg, self.db)
        self.pipeline = Pipeline(self.cfg, self.db, self.notifier, NoSend())
        self.web = build_app(SimpleNamespace(cfg=self.cfg, db=self.db,
                                            notifier=self.notifier, pipeline=self.pipeline))
        self.routes = {r.path: r.endpoint for r in self.web.routes}

    def alert(self, name, status="pending", trigger="group"):
        self.db.insert("runs", run_id=name, trigger_type=trigger, source_text="",
                       started_at=now())
        self.db.insert("alerts", alert_id=name, run_id=name, status=status,
                       severity="P1", source_group="测试群", summary=name,
                       created_at="2020-01-01T00:00:00+08:00", reopen_at=now())

    def draft(self, status="pending_reply"):
        self.db.insert("auth_exec", run_id="run", exec_result=status,
                       payload='{"markdown":"保留草稿"}', ts=now())

    def test_alerts_clear_old_backlog_and_preserve_terminal_and_simulated(self):
        for i in range(305):
            self.alert(str(i))
        self.alert("acked", "acked")
        self.alert("ignored", "ignored")
        self.alert("simulated", trigger="simulate")
        endpoint = self.routes.get("/api/alerts/ignore_all")
        self.assertIsNotNone(endpoint, "缺少报警一键忽略接口")
        self.assertEqual(endpoint()["count"], 305)
        self.assertEqual(endpoint()["count"], 0)
        self.assertEqual(self.db.one("SELECT status FROM alerts WHERE alert_id='acked'")[0], "acked")
        self.assertEqual(self.db.one("SELECT status FROM alerts WHERE alert_id='simulated'")[0], "pending")
        row = self.db.one("SELECT * FROM alerts WHERE alert_id='0'")
        self.assertEqual(row["status"], "ignored")
        self.assertIsNone(row["reopen_at"])
        from datetime import datetime
        cooldown = datetime.fromisoformat(row["ignore_until"]) - datetime.fromisoformat(now())
        self.assertGreater(cooldown.total_seconds(), 7190)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM alerts")[0], 308)
        self.assertIsNotNone(self.db.one("SELECT 1 FROM audit_logs WHERE action='alerts_ignored_all'"))

    def test_replies_clear_beyond_page_limit_without_sending_or_deleting(self):
        for _ in range(205):
            self.draft()
        self.draft("sent")
        self.draft("pending_confirm")
        endpoint = self.routes.get("/api/replies/ignore_all")
        self.assertIsNotNone(endpoint, "缺少待回复一键忽略接口")
        self.assertEqual(endpoint()["count"], 205)
        self.assertEqual(endpoint()["count"], 0)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM auth_exec WHERE exec_result='rejected'")[0], 205)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM auth_exec WHERE exec_result='sent'")[0], 1)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM auth_exec WHERE exec_result='pending_confirm'")[0], 1)
        self.assertEqual(self.db.one("SELECT COUNT(*) FROM auth_exec WHERE payload LIKE '%保留草稿%'")[0], 207)
        self.assertIsNotNone(self.db.one("SELECT 1 FROM audit_logs WHERE action='replies_ignored_all'"))

    def test_pages_offer_all_pending_count_even_when_list_is_limited(self):
        for i in range(205):
            self.draft()
        self.alert("old")
        html = self.routes["/replies"]().body.decode()
        self.assertTrue("205 条待确认" in html, "工作台应显示全量待回复数")
        self.assertTrue("忽略全部待回复" in html, "工作台应有一键忽略按钮")
        html = self.routes["/alerts"]().body.decode()
        self.assertTrue("忽略全部待确认报警（1）" in html, "报警中心应可忽略时间窗口之外的积压")

    def test_failed_inflight_send_cannot_restore_bulk_ignored_reply(self):
        self.db.insert("auth_exec", run_id="inflight", exec_result="pending_reply",
                       payload='{"group":"test","markdown":"draft"}', ts=now())
        exec_id = self.db.one("SELECT id FROM auth_exec")[0]
        pipeline = self.pipeline

        class FailingDing:
            def reply(self, *args):
                pipeline.reject_all_replies()
                return False

        pipeline.ding = FailingDing()
        pipeline.send_reply(exec_id)
        self.assertEqual(self.db.one("SELECT exec_result FROM auth_exec")[0], "rejected")


if __name__ == "__main__":
    unittest.main()
