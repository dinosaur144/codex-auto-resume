import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import monitor as m
import shutdown_guard as p


def row(state="已结束", group=1, key=None):
    return group, "测试", state, "", "t", key


class ShutdownTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(m, "base", Path(temp).resolve()))
        self.clock = self.enterContext(
            patch.object(p.time, "monotonic", return_value=0)
        )
        self.enterContext(
            patch.object(p.sp, "run", side_effect=AssertionError("real process"))
        )
        self.execute("queue_1.sqlite", "CREATE TABLE queued_items (thread_id)")
        self.execute("goals_1.sqlite", "CREATE TABLE thread_goals (status)")
        self.history = "thread_history_1.sqlite"
        self.execute(
            self.history,
            "CREATE TABLE thread_turns (thread_id, rollout_ordinal, status)",
        )
        self.guard = p.ShutdownWatch()
        self.rows = [row()]
        self.jobs = {}
        self.fresh = [("t", "测试", "C:/", "已结束", None, None)]
        self.safe = True

        def inspect(session):
            session["pipe"] = "desktop"
            return self.safe, "空闲" if self.safe else "等待操作"

        self.probe = self.enterContext(
            patch.object(p, "desktop_status", side_effect=inspect)
        )
        self.assertEqual(self.check_at(0)[0], "wait")

    def execute(self, name, sql):
        with closing(sqlite3.connect(m.base / name)) as db:
            db.execute(sql)
            db.commit()

    def check_at(self, second):
        self.clock.return_value = second
        return self.guard.check(self.rows, self.jobs, m.readonly, lambda: self.fresh)

    def countdown(self):
        self.assertEqual(self.check_at(1200)[0], "countdown")
        self.guard.deadline = 1200 + p.COUNTDOWN

    def test_requires_full_interval_and_fresh_final_check(self):
        self.assertIsNone(self.check_at(1199))
        self.countdown()
        self.assertIsNone(self.check_at(1259))
        self.assertEqual(self.probe.call_count, 2)
        self.assertEqual(self.check_at(1260)[0], "ready")
        self.assertEqual(self.probe.call_count, 3)
        self.assertIsNone(self.check_at(1261))

    def test_pending_quota_technical_failure_or_unknown(self):
        for state in (
            "额度耗尽",
            "等待确认",
            "等待重试",
            "连续失败已暂停",
            "已入队",
            "额度耗尽 · 缺原日志",
            "记录不可读",
            "未见结束记录",
            "记录写入中",
            "状态未知",
        ):
            with self.subTest(state=state):
                self.rows = [row(state)]
                self.assertEqual(self.check_at(self.guard.due)[0], "wait")
        self.rows = [row("已结束", 0, "failed-turn")]
        self.assertEqual(self.check_at(self.guard.due)[0], "wait")
        self.rows = []
        self.assertEqual(self.check_at(self.guard.due)[0], "wait")

    def test_running_resume_even_if_archived(self):
        self.jobs["another"] = object()
        self.assertIn("续跑进程", self.check_at(1200)[1])

    def test_new_queue_during_warning(self):
        self.countdown()
        self.execute("queue_1.sqlite", "INSERT INTO queued_items VALUES ('another')")
        self.assertIn("排队", self.check_at(1212)[1])
        self.assertIsNone(self.guard.deadline)
        self.assertIsNone(self.check_at(1260))

    def test_new_task_during_final_probe(self):
        self.countdown()
        self.fresh = [("t", "测试", "C:/", "额度耗尽", "new", (10, None))]
        self.assertEqual(self.check_at(1260)[0], "wait")

    def test_new_goal(self):
        self.execute("goals_1.sqlite", "INSERT INTO thread_goals VALUES ('paused')")
        self.assertIn("目标", self.check_at(1200)[1])
        self.execute("goals_1.sqlite", "UPDATE thread_goals SET status='complete'")
        self.assertEqual(self.check_at(2400)[0], "countdown")

    def test_only_latest_child_turn_blocks(self):
        self.execute(
            self.history, "INSERT INTO thread_turns VALUES ('child',1,'inProgress')"
        )
        self.assertIn("子任务", self.check_at(1200)[1])
        self.execute(
            self.history, "INSERT INTO thread_turns VALUES ('child',2,'completed')"
        )
        self.assertEqual(self.check_at(2400)[0], "countdown")

    def test_interrupt_after_observed_work_is_unfinished(self):
        self.rows = [row("未见结束记录")]
        self.assertIsNone(self.check_at(12))
        self.rows = [row("已中断")]
        self.assertEqual(self.check_at(1200)[0], "wait")
        self.rows = [row("其他错误")]
        self.assertEqual(self.check_at(2400)[0], "wait")
        self.rows = [row()]
        self.assertEqual(self.check_at(3600)[0], "countdown")

    def test_historical_interruption(self):
        self.rows = [row("已中断")]
        self.fresh = [("t", "测试", "C:/", "已中断", None, None)]
        self.countdown()

    def test_active_desktop_on_final_check(self):
        self.countdown()
        self.safe = False
        self.assertEqual(self.check_at(1260), ("wait", "等待操作"))

    def test_probe_fails_closed(self):
        self.countdown()
        self.probe.side_effect = OSError("offline")
        self.assertEqual(self.check_at(1260)[0], "wait")
        self.assertIsNone(self.guard.deadline)

    def test_missing_database_cancels_countdown(self):
        self.countdown()
        self.execute(self.history, "DROP TABLE thread_turns")
        self.assertEqual(self.check_at(1212)[0], "wait")
        self.assertIsNone(self.guard.deadline)

    def test_shutdown_arguments_without_sending(self):
        with patch.object(p.sp, "run") as run:
            p.request_shutdown()
            run.assert_called_once()
            args = run.call_args.args[0]
            self.assertEqual(args[0], p.WINDOWS / "System32/shutdown.exe")
            self.assertEqual(args[1:], ["/s", "/t", "0"])
