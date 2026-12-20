import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import monitor as m


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        tmp = Path(self.d.name).resolve()
        self.enterContext(
            patch.multiple(
                m,
                data=tmp,
                base=tmp,
                active=m.threading.Event(),
                refresh=m.threading.Event(),
                events=m.queue.Queue(),
            )
        )
        self.calls = []
        self.jobs = {}
        self.row = ("t", "标题", "C:/", "额度耗尽", "turn", (100, None))
        self.current = self.row
        self.queue = False
        self.enterContext(
            patch.multiple(
                m,
                queued=lambda i: self.queue,
                scan=lambda: [self.current],
                launch=lambda i, cwd: self.calls.append(i),
            )
        )
        m.active.set()
        m.refresh.clear()

    def schedule(self, now=4000, windows=None, allowed=None):
        return m.schedule(
            "t",
            "C:/",
            *self.row[3:],
            [] if windows is None else windows,
            now,
            self.jobs,
            allowed,
        )

    def test_disallowed(self):
        self.schedule(allowed=False)
        self.schedule(windows=[{"usedPercent": 100, "resetsAt": 2000}])
        self.schedule(windows=[{"usedPercent": 100, "resetsAt": None}])
        self.assertFalse(self.calls)

    def test_once_hourly(self):
        self.schedule(3699)
        self.assertFalse(self.calls)
        self.schedule(3700)
        self.jobs.clear()
        self.schedule(7299)
        self.assertEqual(self.calls, ["t"])
        self.schedule(7300)
        self.assertEqual(len(self.calls), 2)

    def test_paused(self):
        m.active.clear()
        self.schedule()
        self.assertFalse(self.calls)

    def test_intervening(self):
        self.current = ("t", "标题", "C:/", "已中断", None, None)
        self.schedule()
        self.assertFalse(self.calls)

    def test_already_queued_even_after_restart(self):
        m.mark("t", "turn", "queued", 10)
        self.queue = True
        self.schedule(999999)
        self.assertFalse(self.calls)

    def test_technical(self):
        with patch("time.time", return_value=100):
            for _ in range(3):
                m.failed("t", "turn", "权限不足")
        self.assertEqual(self.schedule()[0], "连续失败已暂停")
        self.assertFalse(self.calls)
        m.mark("t", "turn", "reset", 200)
        self.schedule()
        self.assertEqual(self.calls, ["t"])

    def test_windows(self):
        self.row = (*self.row[:-1], (1, 5000))
        self.schedule(4999, [{"usedPercent": 5}], True)
        self.schedule(5001, [{"usedPercent": 100, "resetsAt": 6000}], True)
        self.assertFalse(self.calls)
        self.schedule(6031, [{"usedPercent": 1}], True)
        self.assertEqual(len(self.calls), 1)

    def test_partial(self):
        f = m.data / "file"
        f.write_text(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "task_complete",
                        "turn_id": "a",
                        "error": {
                            "codex_error_info": "usage_limit_exceeded",
                            "message": "x",
                        },
                    },
                    "timestamp": "2026-12-10T00:00:00Z",
                }
            )
            + '\n{"time'
        )
        self.assertIsNone(m.latest(f, f.stat().st_size, 1)[1])

    def test_fallback(self):
        c = sqlite3.connect(":memory:")
        c.execute(
            "create table thread_turns (thread_id,rollout_ordinal,status,error_json)"
        )
        c.execute(
            "insert into thread_turns values (?,?,?,?)",
            ("t", 1, "failed", json.dumps({"codexErrorInfo": "usageLimitExceeded"})),
        )
        self.assertIn("缺原日志", m.from_history(c, "t"))
        c.execute("insert into thread_turns values ('t',2,'completed',null)")
        self.assertEqual(m.from_history(c, "t"), "已结束")
        c.close()

    def test_exact_quota_error_and_manual_stop(self):
        path = m.data / "rollout.jsonl"

        def event(kind, **fields):
            line = {
                "type": "event_msg",
                "timestamp": "2026-01-01T00:00:00Z",
                "payload": dict(type=kind, **fields),
            }
            with path.open("a", encoding="utf8") as f:
                f.write(json.dumps(line) + "\n")
            return m.latest(path, path.stat().st_size, path.stat().st_mtime_ns)

        self.assertIsNone(
            event(
                "task_complete",
                turn_id="one",
                error={"codex_error_info": "other", "message": "usage_limit_exceeded"},
            )[1]
        )
        self.assertEqual(
            event(
                "task_complete",
                turn_id="two",
                error={
                    "codex_error_info": "usage_limit_exceeded",
                    "message": "unknown",
                },
            )[1],
            "two",
        )
        self.assertIsNone(event("turn_aborted")[1])

    def test_locked_desktop_uses_queue_once(self):
        with (
            patch.object(m, "codex_exe", return_value="codex.exe"),
            patch.object(m.sp, "run", return_value=m.sp.CompletedProcess([], 0)) as run,
        ):
            (m.data / "t.err").write_text("already has an active writer")
            m.finish("t", (m.sp.CompletedProcess([], 1), "turn", str(m.data)))
            self.assertEqual(
                run.call_args.args[0][1:],
                ["queue", "--thread", "t", "--message", "继续"],
            )
            self.assertEqual(m.marker("t")["status"], "queued")
            self.queue = True
            self.schedule(m.time.time() + 7200)
            run.assert_called_once()
            self.assertFalse(self.calls)

    def test_midnight(self):
        start = m.datetime.datetime(2026, 1, 1, 23, 55)
        target = m.datetime.datetime(2026, 1, 2, 0, 15, 30)
        self.assertEqual(
            m.retry_time("try again at 12:15 AM.", start.timestamp()),
            target.timestamp(),
        )


if __name__ == "__main__":
    unittest.main()
