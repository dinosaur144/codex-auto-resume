"""Opt-in Windows shutdown checks. Only the UI may request a shutdown."""

import ctypes
import json
import os
import sqlite3
import subprocess as sp
import tempfile
import time
from contextlib import closing
from pathlib import Path

INTERVAL = 20 * 60
COUNTDOWN = 60
WINDOWS = Path(os.environ["SystemRoot"])


def prevent_sleep():
    # Use the standalone monitor's mutex so that two countdowns cannot coexist.
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateMutexW
    create.restype = ctypes.c_void_p
    create.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
    handle = create(None, False, r"Local\CodexTaskShutdownMonitor")
    error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error)
    if error == 183:
        kernel.CloseHandle(ctypes.c_void_p(handle))
        raise OSError("独立关机程序已在运行，请先关闭它。")
    previous = kernel.SetThreadExecutionState(0x80000001)
    if not previous:
        kernel.CloseHandle(ctypes.c_void_p(handle))
        raise OSError("无法阻止电脑自动睡眠，关机选项未启用。")
    return handle, previous


def restore_sleep(settings):
    handle, previous = settings
    ctypes.windll.kernel32.SetThreadExecutionState(previous | 0x80000000)
    ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))


def request_shutdown():
    # Count down in the app. A nonzero Windows timeout would imply /f.
    sp.run(
        [WINDOWS / "System32/shutdown.exe", "/s", "/t", "0"],
        check=True,
        timeout=10,
        creationflags=sp.CREATE_NO_WINDOW,
    )


def desktop_status(session):
    """Build the read-only probe from local source in a private temporary folder."""
    compiler = WINDOWS / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    if not compiler.is_file():
        compiler = WINDOWS / "Microsoft.NET/Framework/v4.0.30319/csc.exe"
    if not compiler.is_file():
        raise OSError("未找到 .NET Framework 编译器")
    source = Path(__file__).resolve().with_name("StatusProbe.cs")
    with tempfile.TemporaryDirectory() as folder:
        exe = Path(folder) / "StatusProbe.exe"
        build = sp.run(
            [
                compiler,
                "/nologo",
                "/codepage:65001",
                "/r:System.Web.Extensions.dll",
                f"/out:{exe}",
                source,
            ],
            cwd=folder,
            check=False,
            timeout=20,
            capture_output=True,
            creationflags=sp.CREATE_NO_WINDOW,
        )
        if build.returncode:
            raise OSError("无法编译任务检查器，请检查 StatusProbe.cs 和 .NET Framework")
        result = sp.run(
            [exe],
            cwd=folder,
            check=False,
            input=json.dumps(session),
            encoding="utf-8",
            timeout=30,
            capture_output=True,
            creationflags=sp.CREATE_NO_WINDOW,
        )
    if result.returncode:
        raise OSError(result.stderr.strip()[:120] or "桌面端任务查询失败")
    info = json.loads(result.stdout)
    if (
        not info["pipe"]
        or not isinstance(info["watched"], list)
        or not isinstance(info["safe"], bool)
        or not info["message"]
        or (session["pipe"] is not None and info["pipe"] != session["pipe"])
        or not set(session["watched"]).issubset(info["watched"])
    ):
        raise ValueError("桌面端状态不一致，请重新勾选关机选项")
    session.update(pipe=info["pipe"], watched=info["watched"])
    return info["safe"], info["message"]


def local_blocker(readonly):
    with closing(readonly("queue_1.sqlite")) as db:
        if db.execute("SELECT 1 FROM queued_items LIMIT 1").fetchone():
            return "还有排队消息"
    with closing(readonly("goals_1.sqlite")) as db:
        if db.execute(
            "SELECT 1 FROM thread_goals WHERE status IS NOT 'complete' LIMIT 1"
        ).fetchone():
            return "还有未完成的目标"
    # A historical inProgress row may have been superseded by a newer turn.
    with closing(readonly("thread_history_1.sqlite")) as db:
        if db.execute("""SELECT 1 FROM thread_turns t
            WHERE t.status NOT IN ('completed', 'failed', 'interrupted')
              AND NOT EXISTS (SELECT 1 FROM thread_turns n
                WHERE n.thread_id=t.thread_id AND n.rollout_ordinal>t.rollout_ordinal)
            LIMIT 1""").fetchone():
            return "还有任务或子任务在运行，或状态未知"
    return None


def pending_reason(rows, jobs, watched):
    if jobs:
        return "还有续跑进程"
    if not rows:
        return "未读取到本机会话"
    for group, _, state, _, i, key in rows:
        old_stop = state in ("已中断", "其他错误") and i not in watched
        if group == 0 or key or (state not in ("已结束", "无任务") and not old_stop):
            return "仍有未完成的会话 · " + state
    return None


class ShutdownWatch:
    """A fresh session for each explicit opt-in. No power operations here."""

    def __init__(self):
        self.session = {"started": int(time.time() * 1000), "watched": [], "pipe": None}
        self.due = 0
        self.deadline = None

    def wait(self, reason):
        self.deadline = None
        self.due = time.monotonic() + INTERVAL
        return "wait", reason

    def check(self, rows, jobs, readonly, scan):
        # Remember work even if it starts and stops between desktop checks.
        watched = set(self.session["watched"])
        watched.update(jobs)
        watched.update(
            i
            for group, _, state, _, i, key in rows
            if (group == 0 and state != "已预约") or key or state == "未见结束记录"
        )
        self.session["watched"] = sorted(watched)
        now = time.monotonic()
        if self.deadline is None and now < self.due:
            return None
        try:
            # During the warning, cancel early if a normal scan finds new work.
            reason = pending_reason(rows, jobs, watched)
            if self.deadline is not None:
                reason = reason or local_blocker(readonly)
                if reason:
                    return self.wait(reason)
                if now < self.deadline:
                    return None
            first = self.session["pipe"] is None
            safe, message = desktop_status(self.session)
            if not safe:
                return self.wait(message)
            if reason:
                return self.wait(reason)
            # The RPC may have taken time. Re-read logs and the entire local queue.
            fresh = [
                (1, title, state, "", i, key) for i, title, _, state, key, _ in scan()
            ]
            reason = pending_reason(
                fresh, jobs, self.session["watched"]
            ) or local_blocker(readonly)
            if reason or first:
                return self.wait(reason or message)
            final = self.deadline is not None
            self.deadline = None
            self.due = time.monotonic() + INTERVAL
            return ("ready" if final else "countdown"), time.monotonic()
        except (
            OSError,
            sqlite3.Error,
            ValueError,
            TypeError,
            KeyError,
            sp.SubprocessError,
        ) as exc:
            return self.wait("无法确认任务完成 · " + str(exc)[:100])
