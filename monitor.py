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
            "params": {"clientInfo": {"name": "resume_monitor", "version": "1.3"}},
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


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S  ") + msg
    events.put(("log", line))
    with (data / "history.txt").open("a", encoding="utf8") as f:
        f.write(line + "\n")


def launch(i, cwd):
    with (data / (i + ".err")).open("wb") as err:
        return sp.Popen(
            [
                codex_exe(),
                "exec",
                "resume",
                "--json",
                "--skip-git-repo-check",
                i,
                "继续",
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


def worker():
    windows = []
    allowed = None
    checked = nextcheck = 0
    jobs = {}
    offline = False
    while True:
        try:
            for i, job in list(jobs.items()):
                if job[0].poll() is not None:
                    del jobs[i]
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
            rows.sort(key=lambda r: r[0])
            events.put(("rows", rows))
        except (
            OSError,
            sqlite3.Error,
            ValueError,
            KeyError,
            TypeError,
            sp.SubprocessError,
        ) as ex:
            events.put(("error", "扫描失败，等待重试"))
            log("扫描异常 " + str(ex)[:140])
        refresh.wait(12)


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
    root.title("Codex 自动续跑助手 1.3")
    root.geometry("968x696")
    root.minsize(810, 590)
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
    label(header, "  1.3", 10, muted).pack(side="left")
    mode = label(header, "仅查看", 11, warning, True)
    mode.pack(side="left", padx=16)

    def toggle():
        if active.is_set():
            active.clear()
            mode.config(text="仅查看", fg=warning)
            btn.config(text="开始监控")
            note.config(text="自动发送已关闭。已入队或启动的任务仍会执行。")
            log("已暂停自动发送")
        elif messagebox.askyesno(
            "开启自动续跑",
            "将自动向因额度耗尽而停止的原会话发送“继续”，包括当前待处理的会话。恢复运行会消耗正常的 Codex 额度。是否开启？",
            parent=root,
        ):
            refresh.set()
            active.set()
            mode.config(text="自动续跑中", fg=blue)
            btn.config(text="暂停监控")
            note.config(
                text="支持多个会话。关闭窗口后停止监控，已入队或启动的任务仍会执行。"
            )
            log("1.3 已启用自动续跑")

    btn = button(header, "开始监控", toggle, True)
    btn.pack(side="right")
    button(header, "刷新额度", refresh.set).pack(side="right", padx=10)
    note = label(
        root,
        "自动发送已关闭。点击「开始监控」后，才会向符合条件的会话发送“继续”。",
        10,
        muted,
    )
    note.pack(fill="x", padx=24, pady=(0, 14))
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
            elif kind == "log":
                append(v)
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
        root.after(250, pump)

    log("1.3 已启动，仅查看")
    threading.Thread(target=worker, daemon=True).start()
    pump()
    root.mainloop()


if __name__ == "__main__":
    main()
