import json
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from test_five_hour import sample

import monitor as m


def stopped(i, turn):
    return i, "同名会话", "C:/", "已中断", None, turn


class ManualTests(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = 100
        self.rows = [stopped("a", "old"), stopped("b", "second")]
        self.calls = []
        self.queue = set()
        self.jobs = {}
        self.response = sample(100, used=79, offset=100)
        self.original = m.five_hour.inspect(self.response)
        self.plan = m.ManualResume("old", self.original[0], 200)

        def record(args, **kwargs):
            self.calls.append(args)
            return Mock(args=args, returncode=0, poll=Mock(return_value=0))

        self.enterContext(patch.object(m.sp, "Popen", side_effect=record))
        self.enterContext(patch.object(m.sp, "run", side_effect=AssertionError))
        self.enterContext(patch.object(m.time, "time", side_effect=lambda: self.now))
        self.enterContext(
            patch.multiple(
                m,
                data=tmp,
                active=threading.Event(),
                refresh=threading.Event(),
                events=queue.Queue(),
                plans={"a": self.plan},
                starter=None,
                watch=None,
                scan=lambda: iter(self.rows),
                queued=lambda i: i in self.queue,
                codex_exe=lambda: "fake",
                quota=lambda: self.response,
            )
        )
        m.active.set()

    def schedule(self, now, snapshot):
        self.now = now
        return m.schedule_manual("a", "C:/", self.plan, snapshot, now, self.jobs)

    def cycle(self):
        class EndScan(Exception):
            pass

        with (
            patch.object(m.refresh, "wait", side_effect=EndScan),
            self.assertRaises(EndScan),
        ):
            m.worker()
        rows = []
        while not m.events.empty():
            kind, value = m.events.get_nowait()
            if kind == "rows":
                rows = value
        return rows

    def test_realistic_stop_event_has_no_auto_resume_key(self):
        f = m.data / "log"
        for n, (reason, expected) in enumerate(
            [("interrupted", "old"), ("superseded", None)]
        ):
            f.write_text(
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "turn_aborted",
                            "reason": reason,
                            "turn_id": "old",
                        },
                    }
                )
            )
            self.assertEqual(
                m.latest(f, f.stat().st_size, n), ("已中断", None, expected)
            )

    def test_idle_floating_deadline_is_not_an_active_window(self):
        self.assertIsNone(m.manual_window(m.five_hour.inspect(sample(100)), 100))
        self.assertEqual(m.manual_window(self.original, 100), 200)
        self.assertIsNone(m.manual_window(self.original, 205))

    def test_only_selected_turn_once_after_confirmed_refresh(self):
        rows = self.cycle()
        self.assertEqual(rows[0][0:3], (0, "同名会话", "已预约"))
        self.assertEqual(rows[1][0:3], (1, "同名会话", "已中断"))
        self.now = 150
        self.response = sample(150, used=100, offset=50, allowed=False)
        self.cycle()
        self.now = 215
        self.response = sample(215)
        self.cycle()
        self.assertFalse(self.calls)
        self.now = 230
        self.cycle()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][-2:], ["a", "继续"])
        self.assertNotIn("a", m.plans)
        self.now += 3601
        self.cycle()
        self.assertEqual(len(self.calls), 1)

    def test_two_selected_threads_are_independent(self):
        m.plans["b"] = m.ManualResume("second", self.original[0], 200)
        m.drop_plan("a", self.plan, "用户取消")
        self.now = 250
        self.response = sample(250)
        self.cycle()
        self.assertEqual([args[-2] for args in self.calls], ["b"])

    def test_continuous_worker_checks_reset_and_sends_only_once(self):
        class Done(Exception):
            pass

        reads = []

        def limits():
            reads.append(self.now)
            if self.now < 200:
                return sample(self.now, used=91, offset=200 - self.now)
            return sample(self.now)

        def advance(delay):
            if self.now >= 410:
                raise Done
            self.now += max(delay, 0.1)

        with (
            patch.object(m, "quota", limits),
            patch.object(m.refresh, "wait", side_effect=advance),
            self.assertRaises(Done),
        ):
            m.worker()
        self.assertIn(200, reads)
        self.assertIn(230, reads)
        self.assertEqual([a[-2:] for a in self.calls], [["a", "继续"]])
        self.assertFalse(m.plans)

    def test_bad_quota_and_stale_reset_block_until_verified(self):
        for kwargs in (
            {"week": 100},
            {"used": 100},
            {"allowed": False},
            {"allowed": None},
            {"offset": 1},
        ):
            self.schedule(230, m.five_hour.inspect(sample(230, **kwargs)))
        self.schedule(230, None)
        self.schedule(230, self.original)
        self.assertFalse(self.calls)
        self.schedule(240, m.five_hour.inspect(sample(240, used=17)))
        self.assertEqual(len(self.calls), 1)

    def test_offline_even_after_an_hour(self):
        self.now = 4000
        with patch.object(m, "quota", side_effect=RuntimeError("offline")):
            rows = self.cycle()
        self.assertEqual(rows[0][2], "已预约")
        self.assertFalse(self.calls)
        self.response = sample(self.now)
        self.cycle()
        self.assertEqual(len(self.calls), 1)

    def test_account_change_and_existing_queue_cancel(self):
        self.schedule(250, m.five_hour.inspect(sample(250, account="other")))
        self.assertNotIn("a", m.plans)
        m.plans["a"] = self.plan
        self.queue.add("a")
        self.schedule(250, m.five_hour.inspect(sample(250)))
        self.assertNotIn("a", m.plans)
        self.queue.clear()
        self.cycle()
        self.assertFalse(self.calls)

    def test_new_turn_new_interruption_and_archive_cancel(self):
        self.now = 230
        self.response = sample(230)
        for updated in (
            [],
            [stopped("a", "later")],
            [("a", "a", "C:/", "已结束", None, None)],
            [("a", "a", "C:/", "未见结束记录", None, None)],
        ):
            m.plans["a"] = self.plan
            self.rows = updated
            self.cycle()
            self.assertFalse(m.plans)
            self.assertFalse(self.calls)

    def test_pause_cancel_and_changed_turn_at_dispatch(self):
        refreshed = m.five_hour.inspect(sample(230))
        m.active.clear()
        self.schedule(230, refreshed)
        m.active.set()
        self.rows = [stopped("a", "new")]
        self.schedule(230, refreshed)
        self.rows = [stopped("a", "old")]
        m.plans.clear()
        self.schedule(230, refreshed)
        self.assertFalse(self.calls)

    def test_locked_writer_queues_once_after_recheck(self):
        self.response = sample(230)
        self.schedule(230, m.five_hour.inspect(self.response))
        proc, plan, cwd = self.jobs["a"]
        proc.returncode = 1
        rejection = "already has an active writer"
        self.assertIsNone(m.finish_manual("a", proc, plan, cwd, "timeout"))
        self.rows = [stopped("a", "new")]
        self.assertIsNone(m.finish_manual("a", proc, plan, cwd, rejection))
        self.rows = [stopped("a", "old")]
        self.queue.add("a")
        self.assertIsNone(m.finish_manual("a", proc, plan, cwd, rejection))
        self.queue.clear()
        (m.data / "a.err").write_text(rejection)
        followup = m.finish("a", self.jobs.pop("a"))
        self.assertEqual(
            self.calls[-1][1:],
            ["queue", "--thread", "a", "--message", "继续", "--resume"],
        )
        self.assertIsNone(m.finish("a", followup))
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(m.plans)

    def test_booking_blocks_shutdown_only_while_pending(self):
        rows = self.cycle()
        guard = m.power.ShutdownWatch()
        guard.deadline = m.time.monotonic() + 40
        self.assertEqual(guard.check(rows, {}, m.readonly, m.scan)[0], "wait")
        self.assertIsNone(guard.deadline)
        self.assertNotIn("a", guard.session["watched"])
        m.drop_plan("a", self.plan, "取消")
        self.assertIsNone(m.power.pending_reason(self.cycle(), {}, set()))

    def test_has_priority_over_extra_opening_message(self):
        owner = Mock(thread="b", observe=Mock(return_value=False))
        m.starter = owner
        m.opening_sample(owner, self.response, self.rows, {})
        self.assertTrue(owner.observe.call_args.args[2])
        self.assertFalse(self.calls)
