import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from test_five_hour import sample

import monitor as m


class OpeningTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        folder = self.data / str(uuid4())
        folder.mkdir()
        self.owner = m.five_hour.Starter(
            folder, self.enterContext(m.five_hour.acquire(folder))
        )
        self.i = folder.name
        self.now = 100
        self.rows = [(self.i, "quota", str(folder), "已结束", None, None)]
        self.jobs = {}
        self.processes = []

        def command(args, **kwargs):
            job = Mock(args=args, returncode=0)
            job.poll.return_value = 0
            self.processes.append(job)
            return job

        self.enterContext(patch.object(m.sp, "Popen", side_effect=command))
        self.enterContext(patch.object(m.time, "time", side_effect=lambda: self.now))
        self.enterContext(
            patch.multiple(
                m,
                data=self.data,
                starter=self.owner,
                watch=None,
                refresh=threading.Event(),
                active=threading.Event(),
                events=queue.Queue(),
                codex_exe=lambda: "fake",
                scan=lambda: iter(self.rows),
                quota=lambda: sample(self.now),
                queued=lambda i: False,
            )
        )

    def observe(self, now):
        self.now = now
        m.opening_sample(self.owner, sample(now), self.rows, self.jobs)

    def test_start_then_resume_occupied_thread_via_queue(self):
        self.observe(100)
        self.observe(115)
        proc, owner, cwd = self.jobs[self.i]
        self.assertEqual(proc.args[-2:], [self.i, "1日8时开启5小时额度"])
        self.assertEqual(
            m.schedule(self.i, cwd, "已结束", None, None, [], 115, self.jobs)[0],
            "发送开启消息中",
        )
        self.assertIn("续跑进程", m.power.pending_reason([], self.jobs, []))
        proc.returncode = 1
        (m.data / (self.i + ".err")).write_text("already has an active writer")
        queued = m.finish(self.i, (proc, owner, cwd))
        self.assertEqual(
            queued[0].args,
            ["fake", "queue", "--thread", self.i, "--message", owner.text, "--resume"],
        )
        self.assertIsNone(m.finish(self.i, queued))
        self.jobs.clear()
        self.observe(130)
        self.observe(145)
        self.assertEqual(len(self.processes), 2)

    def test_no_fallback_for_unknown_error(self):
        self.observe(100)
        self.observe(115)
        self.processes[0].returncode = 2
        self.assertIsNone(m.finish(self.i, self.jobs.pop(self.i)))
        self.observe(130)
        self.observe(145)
        self.assertEqual(len(self.processes), 1)

    def test_new_resume_or_shutdown_or_queue_has_priority(self):
        self.observe(100)
        m.active.set()
        self.rows.append(("other", "job", "C:/", "额度耗尽", "id", (20, None)))
        self.observe(115)
        self.rows.pop()
        self.observe(130)
        m.watch = Mock(deadline=200)
        self.observe(145)
        m.watch = None
        self.observe(160)
        with patch.object(m, "queued", return_value=True):
            self.observe(175)
        self.assertFalse(self.processes)

    def test_cancel_between_checks_or_during_final_scan(self):
        self.observe(100)
        m.starter = None
        self.observe(115)
        m.starter = self.owner

        def cancel():
            m.starter = None
            return iter(self.rows)

        with patch.object(m, "scan", cancel):
            self.observe(130)
        self.assertFalse(self.processes)

    def test_worker_notifies_even_with_sending_disabled(self):
        class EndTest(Exception):
            pass

        def advance(delay):
            if self.now > 125:
                raise EndTest
            self.now += delay

        def limits():
            if self.now < 110:
                return sample(self.now, used=45, offset=110 - self.now)
            return sample(self.now)

        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                self.now = 100
                m.starter = self.owner if enabled else None
                with (
                    patch.object(m.refresh, "wait", side_effect=advance),
                    patch.object(m, "quota", limits),
                    self.assertRaises(EndTest),
                ):
                    m.worker()
                seen = []
                while not m.events.empty():
                    kind, value = m.events.get_nowait()
                    if kind == "notice":
                        seen.append(value)
                self.assertEqual(len(seen), 1)
                self.assertEqual(len(self.processes), int(enabled))
