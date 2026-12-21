"""Windows desktop monitor for quota-interrupted Codex sessions."""

import datetime
import functools
import json
import msvcrt
import os
import queue
import re
import sqlite3
import subprocess as sp
import threading
import time
import tkinter as tk
from contextlib import closing
from pathlib import Path
from tkinter import messagebox, ttk

import five_hour
import shutdown_guard as power
from reset_notice import ResetNotice

home = Path.home()
base = Path(os.environ.get("CODEX_HOME", home / ".codex")).expanduser().resolve()
local = Path(os.environ.get("LOCALAPPDATA", home / "AppData/Local"))
data = local / "CodexResumeMonitor"


@functools.lru_cache(maxsize=1)
def codex_exe():
    """Use the desktop installation, never an executable in the monitored project."""
    installs = (local / "OpenAI/Codex/bin").glob("*/codex.exe")
    path = max(installs, key=lambda p: p.stat().st_mtime, default=None)
    if path is None:
        raise FileNotFoundError("未找到 Codex 桌面端，请先安装、登录并启动一次 Codex。")
    return path


def quota():
    msgs = [
        {
            "id": 1,
            "method": "initialize",
            "params": {"clientInfo": {"name": "resume_monitor", "version": "1.5"}},
        },
        {"method": "initialized", "params": {}},
        {"id": 2, "method": "account/rateLimits/read", "params": {}},
    ]
    with sp.Popen(
        [codex_exe(), "app-server"],
        stdin=sp.PIPE,
        stdout=sp.PIPE,
        stderr=sp.DEVNULL,
        creationflags=sp.CREATE_NO_WINDOW,
    ) as p:
        timer = threading.Timer(20, p.kill)
        timer.start()
        try:

            def send(m):
                p.stdin.write(json.dumps(m).encode() + b"\n")
                p.stdin.flush()

            send(msgs[0])
            for line in p.stdout:
                r = json.loads(line)
                if r.get("id") == 1:
                    send(msgs[1])
                    send(msgs[2])
                if r.get("id") == 2:
                    if "error" in r:
                        raise RuntimeError(str(r["error"]["code"]))
                    return r["result"]
            raise RuntimeError("无额度响应")
        finally:
            timer.cancel()
            p.terminate()


def retry_time(message, stamp):
    m = re.search(r"try again at (\d{1,2}):(\d\d) (AM|PM)", message, re.IGNORECASE)
    if not m:
        return None
    h, minute, part = m.groups()
    start = datetime.datetime.fromtimestamp(stamp)
    reset = start.replace(
        hour=int(h) % 12 + 12 * (part.upper() == "PM"),
        minute=int(minute),
        second=0,
        microsecond=0,
    )
    if reset < start - datetime.timedelta(minutes=1):
        reset += datetime.timedelta(days=1)
    return reset.timestamp() + 30


@functools.lru_cache(256)
def latest(path, size, mtime):
    """Read backwards to the newest turn event. Size and mtime invalidate the cache."""
    with open(path, "rb") as f:
        tail = b""
        while size:
            n = min(size, 65536)
            size -= n
            f.seek(size)
            lines = (f.read(n) + tail).split(b"\n")
            tail = lines.pop(0) if size else b""
            for line in reversed(lines):
                if not line.strip():
                    continue
                if not line.rstrip().endswith(b"}"):
                    return "记录写入中", None, None
                if b"event_msg" not in line[:160]:
                    continue
                e = json.loads(line)
                if e["type"] != "event_msg":
                    continue
                p = e["payload"]
                t = p["type"]
                if t == "task_complete":
                    err = p.get("error")
                    if err and err.get("codex_error_info") == "usage_limit_exceeded":
                        stamp = datetime.datetime.fromisoformat(
                            e["timestamp"]
                        ).timestamp()
                        return (
                            "额度耗尽",
                            p["turn_id"],
                            (stamp, retry_time(err["message"], stamp)),
                        )
                    return ("其他错误" if err else "已结束"), None, None
                if t in (
                    "task_started",
                    "user_message",
                    "turn_aborted",
                    "turn_started",
                ):
                    return (
                        ("已中断" if t == "turn_aborted" else "未见结束记录"),
                        None,
                        None,
                    )
    return "无任务", None, None


def readonly(name):
    return sqlite3.connect((base / name).as_uri() + "?mode=ro", uri=True, timeout=2)


def from_history(db, i):
    """History-only records can be displayed but never authorize a resume."""
    record = db.execute(
        "select status,error_json from thread_turns where thread_id=? order by rollout_ordinal desc limit 1",
        (i,),
    ).fetchone()
    if not record:
        return "无本地记录"
    status, err = record
    if (
        status == "failed"
        and err
        and json.loads(err).get("codexErrorInfo") == "usageLimitExceeded"
    ):
        return "额度耗尽 · 缺原日志"
    return {
        "completed": "已结束",
        "interrupted": "已中断",
        "inProgress": "未见结束记录",
        "failed": "其他错误",
    }.get(status, "状态未知")


def scan():
    with closing(readonly("state_5.sqlite")) as db:
        records = db.execute("""select id,coalesce(nullif(name,''),title),rollout_path,cwd from threads
            where archived=0 and source='vscode' and originator in ('Codex Desktop','codex_work_desktop')
            and thread_source in ('user','chatgpt_handoff') and model_provider='openai' order by updated_at desc""").fetchall()
    history = None
    try:
        for i, title, path, cwd in records:
            try:
                try:
                    st = os.stat(path)
                except FileNotFoundError:
                    if history is None:
                        history = readonly("thread_history_1.sqlite")
                    state, key, stamp = from_history(history, i), None, None
                else:
                    state, key, stamp = latest(path, st.st_size, st.st_mtime_ns)
            except (OSError, ValueError, KeyError, sqlite3.Error):
                state, key, stamp = "记录不可读", None, None
            yield i, " ".join(title.split())[:64], cwd, state, key, stamp
    finally:
        if history is not None:
            history.close()


def deadline(windows, stamp):
    stopped, hint = stamp
    blocked = [w for w in windows if w["usedPercent"] >= 100]
    known = [w["resetsAt"] + 30 for w in blocked if w.get("resetsAt")]
    if hint:
        known.append(hint)
    if not known and (not windows or blocked):
        return stopped + 3600
    return max(known, default=0)


def fmt(t):
    return time.strftime("%m-%d %H:%M", time.localtime(t))


events = queue.Queue()
active = threading.Event()
refresh = threading.Event()
watch = None
starter = None
send_lock = threading.Lock()


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S  ") + msg
    events.put(("log", line))
    with (data / "history.txt").open("a", encoding="utf8") as f:
        f.write(line + "\n")


def launch(i, cwd, message="继续"):
    with (data / (i + ".err")).open("wb") as err:
        return sp.Popen(
            [
                codex_exe(),
                "exec",
                "resume",
                "--json",
                "--skip-git-repo-check",
                i,
                message,
            ],
            cwd=cwd,
            stdin=sp.DEVNULL,
            stdout=sp.DEVNULL,
            stderr=err,
            creationflags=sp.CREATE_NO_WINDOW,
        )


def queued(i):
    db = readonly("queue_1.sqlite")
    try:
        return (
            db.execute(
                "select 1 from queued_items where thread_id=? limit 1", (i,)
            ).fetchone()
            is not None
        )
    finally:
        db.close()


def marker(i):
    path = data / (i + ".json")
    return json.loads(path.read_text(encoding="utf8")) if path.exists() else None


def mark(i, key, status, at):
    last = marker(i)
    failures = last.get("failures", 0) if last and last["key"] == key else 0
    if status == "failed":
        failures += 1
    if status in ("queued", "changed", "reset"):
        failures = 0
    tmp = data / (i + ".tmp")
    tmp.write_text(
        json.dumps({"key": key, "at": at, "status": status, "failures": failures}),
        encoding="utf8",
    )
    tmp.replace(data / (i + ".json"))


def eligible(i, key):
    """Recheck the exact failed turn immediately before either delivery path."""
    return (
        active.is_set()
        and not refresh.is_set()
        and not queued(i)
        and any(r[0] == i and r[4] == key for r in scan())
        and active.is_set()
    )


def failed(i, key, reason):
    last = marker(i)
    started = last["at"] if last and last["key"] == key else time.time()
    mark(i, key, "failed", started)
    count = marker(i)["failures"]
    action = "已暂停，选中后可解除" if count >= 3 else "一小时后复查"
    log(f"{i[-8:]} {reason}  ·  {count}/3  ·  {action}")


def enqueue(i, key, cwd):
    if not eligible(i, key):
        log(i[-8:] + " 会话或监控状态发生变化，取消入队")
        return
    mark(i, key, "pending", time.time())
    try:
        result = sp.run(
            [codex_exe(), "queue", "--thread", i, "--message", "继续"],
            cwd=cwd,
            stdin=sp.DEVNULL,
            capture_output=True,
            check=False,
            timeout=25,
            creationflags=sp.CREATE_NO_WINDOW,
        )
    except OSError as ex:
        failed(i, key, "队列不可用 " + str(ex)[:80])
        return
    except sp.TimeoutExpired:
        log(i[-8:] + " 队列命令超时，等待核对，不重复入队")
        return
    if result.returncode:
        failed(i, key, f"入队失败，退出码 {result.returncode}")
    else:
        mark(i, key, "queued", time.time())
        log(i[-8:] + " 原会话正被占用，已入队，等待新轮次")


def finish(i, job):
    proc, key, cwd = job
    path = data / (i + ".err")
    text = ""
    if path.exists():
        with path.open("rb") as f:
            f.seek(max(0, path.stat().st_size - 16384))
            text = f.read().decode("utf8", "replace").lower()
        try:
            path.unlink()
        except PermissionError:
            log(i[-8:] + " 诊断文件被占用，将在下次尝试时覆盖")
    if isinstance(key, five_hour.Starter):
        if proc.args[1] == "queue":
            log(
                "开启消息已入队，等待确认"
                if proc.returncode == 0
                else f"开启消息入队失败，退出码 {proc.returncode}"
            )
        elif proc.returncode and "already has an active writer" in text:
            return queue_opening(key, cwd)
        else:
            log(
                f"{i[-8:]} 开启消息进程退出码 {proc.returncode}，将复查额度，5 小时内不重复发"
            )
        return
    current = next((r for r in scan() if r[0] == i), None)
    if not current or current[4] != key:
        state = current[3] if current else "已移出监控范围"
        log(f"{i[-8:]} 进程退出码 {proc.returncode}，原会话 {state}")
    elif proc.returncode and "already has an active writer" in text:
        enqueue(i, key, cwd)
    else:
        reason = next(
            (
                v
                for t, v in [
                    ("usage limit", "额度耗尽"),
                    ("unauthorized", "登录失效"),
                    ("not found", "找不到资源"),
                    ("timeout", "超时"),
                    ("denied", "权限不足"),
                    ("connection", "连接异常"),
                    ("locked", "文件锁定"),
                ]
                if t in text
            ),
            "未确认新轮次",
        )
        if proc.returncode and reason != "额度耗尽":
            failed(i, key, f"退出码 {proc.returncode}，{reason}")
        else:
            log(f"{i[-8:]} {reason}，一小时后复查")


def schedule(i, cwd, state, key, stamp, windows, now, jobs, allowed=None):
    """Return the visible status and next step, starting at most one job per thread."""
    if i in jobs:
        if isinstance(jobs[i][1], five_hour.Starter):
            return "发送开启消息中", ""
        return ("尝试连接" if key else "正在续跑"), ""
    last = marker(i)
    pending = last and last["status"] in ("queued", "pending")
    if (
        pending
        and key != last["key"]
        and state not in ("记录不可读", "记录写入中", "无本地记录")
        and not queued(i)
    ):
        mark(i, last["key"], "changed", last["at"])
        log(i[-8:] + " 队列已清空，原会话状态为 " + state)
    if not key:
        return state, ""
    if queued(i):
        if pending and now - last["at"] > 120:
            return "请打开原会话", "已入队，未取走"
        return ("已入队" if pending else "已有排队消息"), "等待处理"
    if last and last["key"] == key and last.get("failures", 0) >= 3:
        return "连续失败已暂停", "选中后可解除"
    due = deadline(windows, stamp)
    if allowed is None and not stamp[1] and not due:
        due = stamp[0] + 3600
    if last and last["status"] != "reset":
        if (
            last["key"] == key
            or not stamp[1]
            or stamp[1] <= last["at"] + 60
            or not windows
        ):
            due = max(due, last["at"] + 3600)
            state = "等待确认" if pending else "等待重试"
        else:
            due = max(due, last["at"] + 60)
    if due > now:
        return state, fmt(due)
    if allowed is False or any(w["usedPercent"] >= 100 for w in windows):
        return "额度仍受限", "等待下次查询"
    if not eligible(i, key):
        return state, ("监控未开启" if not active.is_set() else "复查中")
    mark(i, key, "attempt", now)
    try:
        jobs[i] = (launch(i, cwd), key, cwd)
    except OSError as ex:
        failed(i, key, "启动失败 " + str(ex)[:90])
        return "启动失败", fmt(now + 3600)
    log(i[-8:] + " 正在尝试恢复原会话")
    return "尝试连接", ""


def opening_allowed(owner):
    current_watch = watch
    return (
        owner is starter
        and not refresh.is_set()
        and (current_watch is None or current_watch.deadline is None)
        and not queued(owner.thread)
    )


def queue_opening(owner, cwd):
    """Only retry an explicit writer-lock rejection, never an ambiguous exit."""
    if not opening_allowed(owner):
        log("开启消息已取消或目标已有排队消息")
        return
    account, used, reset, allowed = five_hour.inspect(quota())
    if (
        account != owner.state["account"]
        or used
        or not allowed
        or abs(reset - time.time() - five_hour.WINDOW) > 90
    ):
        log("额度状态已变化，跳过开启消息")
        return
    if not opening_allowed(owner):
        return
    with send_lock:
        if owner is not starter:
            return
        proc = sp.Popen(
            [
                codex_exe(),
                "queue",
                "--thread",
                owner.thread,
                "--message",
                owner.text,
                "--resume",
            ],
            cwd=cwd,
            stdin=sp.DEVNULL,
            stdout=sp.DEVNULL,
            stderr=sp.DEVNULL,
            creationflags=sp.CREATE_NO_WINDOW,
        )
    return proc, owner, cwd


def opening_sample(owner, response, rows, jobs):
    now = int(time.time())
    target = next((r for r in rows if r[0] == owner.thread), None)
    busy = (
        not target
        or target[4]
        or jobs
        or (active.is_set() and any(r[4] for r in rows))
        or not opening_allowed(owner)
    )
    with send_lock:
        if owner is not starter or not owner.observe(response, now, busy):
            return
    fresh = next((r for r in scan() if r[0] == owner.thread), None)
    if (
        fresh is None
        or fresh[4]
        or fresh[3] not in ("已结束", "未见结束记录", "已中断")
        or not opening_allowed(owner)
        or time.time() - now > 5
    ):
        owner.status = "目标状态变化，暂不发送"
        return
    with send_lock:
        if owner is not starter:
            return
        owner.reserve(int(time.time()))
        proc = launch(owner.thread, fresh[2], owner.text)
        jobs[owner.thread] = (proc, owner, fresh[2])
        log(f"{owner.thread[-8:]} 已启动提交 · {owner.text}")


def worker():
    windows = []
    allowed = None
    checked = nextcheck = 0
    jobs = {}
    offline = False
    notice = ResetNotice()
    while True:
        current_watch = watch
        owner = starter
        try:
            for i, job in list(jobs.items()):
                if job[0].poll() is not None:
                    del jobs[i]
                    if isinstance(job[1], five_hour.Starter):
                        try:
                            followup = finish(i, job)
                            if followup is not None:
                                jobs[i] = followup
                        except (
                            OSError,
                            RuntimeError,
                            sqlite3.Error,
                            KeyError,
                            TypeError,
                            ValueError,
                            sp.SubprocessError,
                        ) as exc:
                            log(
                                "开启消息结果待确认，5 小时内不重发 · " + str(exc)[:100]
                            )
                    else:
                        finish(i, job)
                    nextcheck = 0
            records = list(scan())
            now = time.time()
            if not checked:
                events.put(
                    (
                        "rows",
                        [
                            (0 if r[4] else 1, r[1], r[3], "", r[0], r[4])
                            for r in records
                        ],
                    )
                )
            pending = [r for r in records if r[4] and r[0] not in jobs]
            if pending and active.is_set():
                for row in pending:
                    stopped, hint = row[5]
                    if stopped > checked or (hint and checked < hint <= now):
                        nextcheck = 0
                if any(
                    w.get("resetsAt") and checked < w["resetsAt"] + 30 <= now
                    for w in windows
                ):
                    nextcheck = 0
                nextcheck = min(nextcheck, checked + 120)
            if owner is not None:
                nextcheck = min(nextcheck, owner.due)
            response = None
            if now >= nextcheck or refresh.is_set():
                refresh.clear()
                checked = now
                try:
                    response = quota()
                    q = response["rateLimits"]
                    current = [q[k] for k in ("primary", "secondary") if q.get(k)]
                    if not current:
                        raise ValueError("无额度窗口")
                    for w in current:
                        if not isinstance(
                            w["usedPercent"], (float, int)
                        ) or not isinstance(w["windowDurationMins"], int):
                            raise TypeError("额度窗口不完整")
                    windows = current
                    allowed = response.get("ordinaryUsageAllowed")
                    if offline:
                        log("已恢复实时额度查询")
                    offline = False
                except (RuntimeError, OSError, ValueError, KeyError, TypeError) as ex:
                    windows = [
                        w
                        for w in windows
                        if w["usedPercent"] >= 100
                        and w.get("resetsAt")
                        and w["resetsAt"] + 30 > time.time()
                    ]
                    allowed = None
                    response = None
                    if owner is not None:
                        owner.sample, owner.due = None, time.time() + 60
                        events.put(("opening", (owner, "额度暂不可读，等待复查")))
                    if not offline:
                        log(
                            "额度查询失败，保留重置时间，未知时每小时重试  "
                            + str(ex)[:65]
                        )
                    offline = True
                events.put(("quota", (windows, allowed, offline)))
                nextcheck = time.time() + (120 if pending and active.is_set() else 600)
                records = list(scan())
                now = time.time()
                if response is not None:
                    alert = notice.observe(response, now)
                    if alert:
                        events.put(("notice", alert))
                    if notice.due is not None:
                        nextcheck = min(nextcheck, notice.due)
                else:
                    nextcheck = min(nextcheck, now + 60)
            rows = []
            for i, title, cwd, state, key, stamp in records:
                try:
                    if key and stamp[0] > checked and active.is_set():
                        nextcheck = 0
                        when = "复查额度"
                    else:
                        state, when = schedule(
                            i, cwd, state, key, stamp, windows, now, jobs, allowed
                        )
                except (OSError, ValueError, KeyError, sqlite3.Error) as ex:
                    state, when = "暂未发送", "请查看日志"
                    log(i[-8:] + " 读取或发送失败 " + str(ex)[:110])
                group = (
                    0
                    if key
                    or i in jobs
                    or state in ("暂未发送", "记录不可读", "额度耗尽 · 缺原日志")
                    else 1
                )
                rows.append((group, title, state, when, i, key))
            if owner is not None and owner is starter and response is not None:
                try:
                    opening_sample(owner, response, records, jobs)
                except (
                    OSError,
                    sqlite3.Error,
                    ValueError,
                    KeyError,
                    TypeError,
                    sp.SubprocessError,
                ) as exc:
                    owner.status = "暂不发送，请查看记录"
                    owner.due = time.time() + 60
                    log("开启消息检查失败 · " + str(exc)[:100])
                events.put(("opening", (owner, owner.status)))
                nextcheck = min(nextcheck, owner.due)
            rows.sort(key=lambda r: r[0])
            events.put(("rows", rows))
            if current_watch is not None and current_watch is watch and active.is_set():
                result = current_watch.check(rows, jobs, readonly, scan)
                if result:
                    events.put(("power", (current_watch, *result)))
        except (
            OSError,
            sqlite3.Error,
            ValueError,
            KeyError,
            TypeError,
            sp.SubprocessError,
        ) as ex:
            if current_watch is not None:
                events.put(
                    ("power", (current_watch, *current_watch.wait("会话扫描失败")))
                )
            events.put(("error", "扫描失败，等待重试"))
            log("扫描异常 " + str(ex)[:140])
        delay = 12
        if nextcheck > time.time():
            delay = min(delay, nextcheck - time.time())
        if current_watch is not None and current_watch.deadline is not None:
            delay = min(delay, max(0, current_watch.deadline - time.monotonic()))
        refresh.wait(delay)


def main():
    try:
        codex_exe()
        if not (base / "state_5.sqlite").is_file():
            raise FileNotFoundError(
                "未找到支持的会话库 state_5.sqlite，请检查 Codex 版本和 CODEX_HOME。"
            )
        data.mkdir(exist_ok=True, parents=True)
    except OSError as exc:
        messagebox.showerror("Codex 自动续跑助手", str(exc))
        return
    lock = (data / "lock").open("a+b")
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        messagebox.showinfo("续跑助手", "已有一个窗口正在运行")
        return
    root = tk.Tk()
    root.title("Codex 自动续跑助手 1.5")
    root.geometry("968x728")
    root.minsize(810, 620)
    ink, muted, blue, warning = "#15243a", "#52647d", "#155bd5", "#ad461b"
    root.configure(bg="white")
    font = ("Microsoft YaHei UI", 10)

    def panel(parent, color="white"):
        return tk.Frame(parent, bg=color)

    def label(parent, text, size=10, color=ink, bold=False):
        return tk.Label(
            parent,
            text=text,
            bg=parent["bg"],
            fg=color,
            anchor="w",
            bd=0,
            font=(font[0], size, "bold" if bold else "normal"),
        )

    def button(parent, text, action, primary=False):
        btn = tk.Button(
            parent,
            text=text,
            command=action,
            relief="flat",
            bd=0,
            font=font,
            bg=blue if primary else "#edf2fa",
            fg="white" if primary else ink,
            activebackground="#1045a3" if primary else "#dce8fa",
            activeforeground="white" if primary else blue,
            padx=16,
            pady=8,
            cursor="hand2",
        )
        return btn

    header = panel(root)
    header.pack(fill="x", padx=24, pady=(19, 8))
    label(header, "Codex 自动续跑", 17, ink, True).pack(side="left")
    label(header, "  1.5", 10, muted).pack(side="left")
    mode = label(header, "续跑未开启", 11, warning, True)
    mode.pack(side="left", padx=16)

    def toggle():
        if active.is_set():
            active.clear()
            cancel_power()
            stop_opening()
            mode.config(text="续跑未开启", fg=warning)
            btn.config(text="开始监控")
            note.config(text="续跑已暂停。已入队或启动的任务仍会执行。")
            log("已暂停自动发送")
        elif messagebox.askyesno(
            "开启自动续跑",
            "将自动向因额度耗尽而停止的原会话发送“继续”，包括当前待处理的会话。恢复运行会消耗正常的 Codex 额度。是否开启？",
            parent=root,
        ):
            refresh.set()
            active.set()
            update_power()
            mode.config(text="自动续跑中", fg=blue)
            btn.config(text="暂停监控")
            note.config(
                text="支持多个会话。关闭窗口后停止监控，已入队或启动的任务仍会执行。"
            )
            log("1.5 已启用自动续跑")

    btn = button(header, "开始监控", toggle, True)
    btn.pack(side="right")
    button(header, "刷新额度", refresh.set).pack(side="right", padx=10)
    note = label(
        root,
        "点击「开始监控」后才会自动续跑。额度刷新提醒可以单独使用。",
        10,
        muted,
    )
    note.pack(fill="x", padx=24, pady=(0, 6))
    power_bar = panel(root)
    power_bar.pack(fill="x", padx=24, pady=(0, 10))
    auto_off = tk.BooleanVar(value=False)
    sleep_settings = None
    off_hint = "每 20 分钟检查，关机前 60 秒可取消"

    def cancel_power(event=None, *, completed=False):
        global watch
        nonlocal sleep_settings
        auto_off.set(False)
        if watch is not None:
            watch = None
            power.restore_sleep(sleep_settings)
            sleep_settings = None
            if not completed:
                log("已取消自动关机")
        power_note.config(text=off_hint, fg=muted)

    def update_power():
        global watch
        nonlocal sleep_settings
        if not auto_off.get():
            cancel_power()
        elif not active.is_set():
            power_note.config(text="开始监控后生效 · " + off_hint, fg=blue)
        elif watch is None:
            try:
                sleep_settings = power.prevent_sleep()
            except OSError as exc:
                cancel_power()
                messagebox.showwarning("自动关机未开启", str(exc), parent=root)
                return
            watch = power.ShutdownWatch()
            power_note.config(text="正在登记任务 · 按 Esc 可取消关机", fg=blue)
            log("已启用完成后关机，每 20 分钟检查，按 Esc 可取消")

    def power_result(owner, action, value):
        if owner is not watch or not active.is_set() or not auto_off.get():
            return
        if action != "wait" and time.monotonic() - value > 3:
            action, value = owner.wait("检查结果已过期")
        if action == "wait":
            when = time.strftime("%H:%M", time.localtime(time.time() + power.INTERVAL))
            power_note.config(text=f"{when} 再检查 · {value[:29]}", fg=blue)
            log("关机检查 · " + value + " · " + when + " 再检查")
        elif action == "countdown":
            root.deiconify()
            root.lift()
            root.bell()
            owner.deadline = time.monotonic() + power.COUNTDOWN
            log("任务均已完成，60 秒后复查并关机，按 Esc 或取消勾选可停止")
        elif action == "ready":
            cancel_power(completed=True)
            try:
                power.request_shutdown()
            except (OSError, sp.SubprocessError) as exc:
                power_note.config(
                    text="关机失败，已关闭此选项，请查看运行记录", fg=warning
                )
                log("关机请求失败 · " + str(exc)[:120])
            else:
                power_note.config(text="已请求 Windows 正常关机", fg=blue)
                log("复查通过，已请求 Windows 正常关机")

    tk.Checkbutton(
        power_bar,
        text="所有任务完成后关机",
        bg="white",
        activebackground="white",
        variable=auto_off,
        command=update_power,
        font=font,
        fg=ink,
    ).pack(side="left")
    power_note = label(power_bar, off_hint, 10, muted)
    power_note.pack(side="left", padx=12)
    root.bind("<Escape>", cancel_power)

    reminder_bar = panel(root)
    reminder_bar.pack(fill="x", padx=24, pady=(0, 10))
    notify = tk.BooleanVar(value=True)
    tk.Checkbutton(
        reminder_bar,
        text="5 小时额度刷新提醒",
        variable=notify,
        bg="white",
        activebackground="white",
        font=font,
        fg=ink,
    ).pack(side="left")
    opening_note = label(reminder_bar, "仅弹窗，不向 Codex 发消息", 10, muted)
    opening_note.pack(side="left", padx=12)
    folders = local / "CodexFiveHour"
    transferring = False

    def show_notice(text):
        log(text)
        if not notify.get():
            return
        popup = tk.Toplevel(root, bg="white")
        popup.title("Codex 额度提醒")
        popup.resizable(False, False)
        popup.attributes("-topmost", True)
        label(popup, "5 小时额度更新", 13, blue, True).pack(
            anchor="w", padx=18, pady=(16, 6)
        )
        body = label(popup, text)
        body.config(wraplength=350, justify="left")
        body.pack(anchor="w", padx=18, pady=(0, 12))
        button(popup, "知道了", popup.destroy).pack(anchor="e", padx=18, pady=(0, 16))
        popup.update_idletasks()
        x = max(0, root.winfo_screenwidth() - popup.winfo_reqwidth() - 32)
        y = max(0, root.winfo_screenheight() - popup.winfo_reqheight() - 110)
        popup.geometry(f"+{x}+{y}")
        popup.bind("<Escape>", cancel_power)
        popup.after(45000, popup.destroy)
        root.bell()

    def opening_idle():
        try:
            target = five_hour.saved_target(folders)
            if target and five_hour.running(folders / target):
                opening_note.config(
                    text="独立版正在自动发消息 · 关闭本窗口不会停止它", fg=warning
                )
                opening_btn.config(text="接管自动发送")
                return
        except (OSError, ValueError) as exc:
            opening_note.config(text="自动发送不可用，请查看记录", fg=warning)
            log("无法确认额度助手状态 · " + str(exc)[:100])
            return
        opening_note.config(text="弹窗不消耗额度 · 自动发送已关闭", fg=muted)
        opening_btn.config(text="开启自动发送")

    def stop_opening():
        global starter
        nonlocal transferring
        transferring = False
        with send_lock:
            if starter is not None:
                starter.handle.close()
                starter = None
                log("已关闭 5 小时自动发送，已提交的消息不会撤回")
        opening_idle()

    def start_opening(folder, until):
        global starter
        nonlocal transferring
        if not transferring:
            return
        try:
            handle = five_hour.acquire(folder)
            if handle is None:
                if time.monotonic() >= until:
                    raise OSError("独立版仍在占用会话，请稍后重新接管")
                root.after(400, start_opening, folder, until)
                return
            try:
                starter = five_hour.Starter(folder, handle)
            except (OSError, ValueError):
                handle.close()
                raise
        except (OSError, ValueError) as exc:
            stop_opening()
            messagebox.showwarning("无法开启自动发送", str(exc), parent=root)
            return
        transferring = False
        opening_btn.config(text="停止自动发送")
        opening_note.config(text="已开启 · 正在核对额度", fg=blue)
        log("已开启 5 小时自动发送 · 目标会话尾号 " + folder.name[-8:])
        refresh.set()

    def toggle_opening():
        nonlocal transferring
        if starter is not None or transferring:
            stop_opening()
            return
        try:
            target = five_hour.saved_target(folders)
            if not target:
                if not tree.selection():
                    raise ValueError("请先在列表选中一个专门接收额度消息的会话。")
                target = tree.selection()[0]
            if target not in records:
                raise ValueError("未找到目标会话，请确认该会话仍在本机且没有归档。")
            folder = folders / target
            external = five_hour.running(folder)
            intro = "将先停止独立版监测，再由本窗口接管。\n" if external else ""
            if not messagebox.askyesno(
                "自动发送开启消息",
                intro + f"目标会话  {records[target][1]} （{target[-8:]}）\n\n"
                "确认新一轮尚未使用时，以你的身份发送“X日X时开启5小时额度”。"
                "这会消耗额度，原会话可能继续工作。已开始的窗口会跳过。\n\n"
                "关闭本窗口会停止后续发送。是否开启？",
                parent=root,
            ):
                return
            folder.mkdir(exist_ok=True, parents=True)
            if external:
                (folder / "stop").touch()
                opening_btn.config(text="取消接管")
                opening_note.config(text="正在等待独立版退出", fg=blue)
            transferring = True
            start_opening(folder, time.monotonic() + 240)
        except (OSError, ValueError) as exc:
            messagebox.showwarning("无法开启自动发送", str(exc), parent=root)

    opening_btn = button(reminder_bar, "开启自动发送", toggle_opening)
    opening_btn.pack(side="right")
    opening_idle()

    def close():
        active.clear()
        cancel_power()
        stop_opening()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", close)
    bands = panel(root)
    bands.pack(fill="x", padx=24)
    cards = []
    for j in range(2):
        tile = panel(bands, "#f1f6ff")
        tile.pack(
            side="left", fill="both", expand=True, padx=(0, 6) if not j else (6, 0)
        )
        value = label(tile, "正在查询额度…", 12, blue, True)
        value.pack(fill="x", padx=16, pady=(11, 2))
        sub = label(tile, "等待实时数据", 9, muted)
        sub.pack(fill="x", padx=16, pady=(1, 12))
        cards.append((value, sub))

    def quota_view(items, allowed, offline):
        for j, (value, sub) in enumerate(cards):
            if offline or j >= len(items):
                value.config(
                    text="额度暂不可读" if offline else "未返回第二个窗口",
                    fg=warning if offline else muted,
                )
                sub.config(
                    text="沿用已知时间，未知时每小时重试"
                    if offline
                    else "以实际返回的窗口为准"
                )
                continue
            w = items[j]
            mins = w["windowDurationMins"]
            name = (
                "7 天"
                if mins == 10080
                else f"{mins // 60} 小时"
                if mins % 60 == 0
                else f"{mins} 分钟"
            )
            value.config(
                text=f"{name}额度     剩余 {100 - w['usedPercent']}%",
                fg=warning if w["usedPercent"] >= 100 else blue,
            )
            detail = (
                fmt(w["resetsAt"]) + " 重置" if w.get("resetsAt") else "重置时间未知"
            )
            if allowed is False:
                detail += "    ·    账户受限"
            sub.config(text=detail)

    bar = panel(root)
    bar.pack(fill="x", padx=24, pady=(14, 9))
    status = label(bar, "正在读取会话…", 10, ink, True)
    status.pack(side="left")
    only = tk.BooleanVar()
    records = {}
    table = panel(root)
    table.pack(fill="both", expand=True, padx=24)
    style = ttk.Style()
    style.theme_use("clam")
    style.configure(
        "Treeview",
        rowheight=31,
        font=font,
        foreground=ink,
        background="white",
        fieldbackground="white",
        borderwidth=0,
    )
    style.configure(
        "Treeview.Heading",
        font=font,
        background="#f1f4f9",
        foreground=muted,
        padding=(6, 6),
        relief="flat",
    )
    style.map(
        "Treeview", background=[("selected", "#dceaff")], foreground=[("selected", ink)]
    )
    tree = ttk.Treeview(
        table,
        columns=("会话", "最近状态", "下一步 / 时间", "会话尾号"),
        show="headings",
        selectmode="browse",
        height=5,
    )
    scroll = ttk.Scrollbar(table, orient="vertical", command=tree.yview)
    scroll.pack(side="right", fill="y")
    tree.configure(yscrollcommand=scroll.set)
    for col, w in zip(tree["columns"], (368, 164, 150, 98)):
        tree.heading(col, text=col, anchor="w")
        tree.column(col, width=w, anchor="w", stretch=col == "会话")
    tree.tag_configure("attention", foreground=warning, background="#fff8f1")
    tree.pack(side="left", fill="both", expand=True)
    empty = label(table, "暂无待处理会话", 11, muted)

    def draw():
        wanted = [i for i, row in records.items() if not only.get() or not row[0]]
        current = tree.get_children()
        if tuple(wanted) != current:
            keep = tree.selection()
            pos = tree.yview()[0]
            tree.delete(*current)
            for i in wanted:
                tree.insert("", "end", iid=i)
            if keep and keep[0] in wanted:
                tree.selection_set(keep[0])
            tree.yview_moveto(pos)
        for i in wanted:
            group, title, state, when, _, _ = records[i]
            tree.item(
                i,
                values=(title, state, when, i[-8:]),
                tags=("attention",) if group == 0 else (),
            )
        if wanted:
            empty.place_forget()
        else:
            empty.place(relx=0.5, rely=0.58, anchor="center")
        select()

    def select(event=None):
        sel = tree.selection()
        ready = sel and sel[0] in records and records[sel[0]][2] == "连续失败已暂停"
        unlock.config(state="normal" if ready else "disabled")

    def reset():
        sel = tree.selection()
        if not sel:
            return
        i = sel[0]
        record = records[i]
        if record[2] != "连续失败已暂停":
            return
        if not messagebox.askyesno(
            "解除暂停",
            f"清除会话 {i[-8:]} 的连续失败计数？开启监控后将重新核对额度和会话状态。",
            parent=root,
        ):
            return
        last = marker(i)
        if last and last["key"] == record[5] and last.get("failures", 0) >= 3:
            mark(i, record[5], "reset", time.time())
            log(i[-8:] + " 已解除暂停")
            refresh.set()

    unlock = button(bar, "解除暂停", reset)
    unlock.config(state="disabled")
    unlock.pack(side="right")
    tk.Checkbutton(
        bar,
        text="只看待处理",
        bg="white",
        activebackground="white",
        variable=only,
        command=draw,
        font=font,
        fg=ink,
    ).pack(side="right", padx=10)
    tree.bind("<<TreeviewSelect>>", select)
    logs = panel(root)
    logs.pack(fill="x", padx=24, pady=(13, 6))
    label(logs, "运行记录", 10, ink, True).pack(side="left")
    label(logs, "同一轮连续 3 次技术失败后暂停，可选中该行解除", 9, muted).pack(
        side="right"
    )
    box = tk.Text(
        root,
        height=5,
        bg="#f4f7fb",
        fg=ink,
        relief="flat",
        padx=12,
        pady=8,
        font=(font[0], 9),
        state="disabled",
    )
    box.pack(fill="x", padx=24, pady=(0, 17))

    def append(text):
        box.config(state="normal")
        box.insert("end", text + "\n")
        if int(box.index("end-1c").split(".")[0]) > 301:
            box.delete("1.0", "2.0")
        box.see("end")
        box.config(state="disabled")

    old = data / "history.txt"
    if old.exists():
        with old.open("rb") as f:
            f.seek(max(0, old.stat().st_size - 16384))
            for line in f.read().decode("utf8", "replace").splitlines()[-20:]:
                append(line)

    def pump():
        while not events.empty():
            kind, v = events.get()
            if kind == "quota":
                quota_view(*v)
                if starter is None and not transferring:
                    opening_idle()
            elif kind == "notice":
                show_notice(v)
            elif kind == "opening":
                owner, detail = v
                if starter is owner:
                    opening_note.config(
                        text=f"自动发送 · {owner.thread[-8:]} · {detail}", fg=blue
                    )
            elif kind == "log":
                append(v)
            elif kind == "power":
                power_result(*v)
            elif kind == "error":
                status.config(text=v, fg=warning)
            elif kind == "rows":
                records.clear()
                records.update((r[4], r) for r in v)
                draw()
                count = sum(r[0] == 0 for r in v)
                status.config(
                    text=f"{count} 待处理    /    {len(v)} 个会话     ·     {time.strftime('%H:%M:%S')} 已扫描",
                    fg=ink,
                )
        deadline_at = watch.deadline if watch is not None else None
        if deadline_at is not None:
            left = max(0, int(deadline_at - time.monotonic() + 0.999))
            text = f"{left} 秒后复查并关机" if left else "正在关机前复查"
            power_note.config(
                text=text + " · 请保存工作，按 Esc 或取消勾选可停止", fg=warning
            )
        root.after(250, pump)

    log("1.5 已启动，续跑和内置自动发送默认关闭")
    threading.Thread(target=worker, daemon=True).start()
    pump()
    root.mainloop()


if __name__ == "__main__":
    main()
