"""Opt-in message for an unused five-hour window. Share the standalone lock and ledger."""

import hashlib
import json
import msvcrt
from datetime import datetime, timedelta, timezone
from uuid import UUID

WINDOW = 5 * 3600
CHINA = timezone(timedelta(hours=8))


def message(now):
    date = datetime.fromtimestamp(now, CHINA)
    return f"{date.day}日{date.hour}时开启5小时额度"


def saved_target(folder):
    targets = [path.parent.name for path in folder.glob("*/state.json")]
    if len(targets) > 1:
        raise ValueError("找到多个额度助手配置，请先确认目标会话")
    return str(UUID(targets[0])) if targets else None


def acquire(folder):
    handle = (folder / "watch.lock").open("a+b")
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except PermissionError:
        handle.close()
        return None
    return handle


def running(folder):
    if not (folder / "watch.lock").exists():
        return False
    handle = acquire(folder)
    if handle is None:
        return True
    handle.close()
    return False


def inspect(result):
    account = result["accountId"]
    if not isinstance(account, str) or not account.strip():
        raise ValueError("无法确认登录账号")
    pools = result["rateLimitsByLimitId"]
    quota = result["rateLimits"] if pools is None else pools["codex"]
    if quota["limitId"] != "codex":
        raise ValueError("未找到 Codex 主额度")
    windows = {
        w["windowDurationMins"]: w for w in (quota["primary"], quota["secondary"]) if w
    }
    five, week = windows[300], windows[10080]
    for item in (five, week):
        if (
            type(item["usedPercent"]) not in (int, float)
            or not 0 <= item["usedPercent"] <= 100
        ):
            raise ValueError("额度百分比异常")
    if type(five["resetsAt"]) is not int:
        raise ValueError("缺少 5 小时重置时间")
    allowed = (
        result["ordinaryUsageAllowed"] is True
        and week["usedPercent"] < 100
        and quota["spendControlReached"] is False
        and quota["rateLimitReachedType"] is None
    )
    return (
        hashlib.sha256(account.encode()).hexdigest(),
        five["usedPercent"],
        five["resetsAt"],
        allowed,
    )


class Starter:
    def __init__(self, folder, handle):
        self.folder = folder
        self.thread = folder.name
        self.handle = handle
        self.sample = None
        self.due = 0
        self.text = None
        self.status = "正在核对额度"
        path = folder / "state.json"
        self.state = (
            json.loads(path.read_text(encoding="utf8")) if path.exists() else None
        )

    def save(self):
        tmp = self.folder / "state.tmp"
        tmp.write_text(json.dumps(self.state), encoding="utf8")
        tmp.replace(self.folder / "state.json")

    def observe(self, response, now, busy):
        """Return True only after two fresh, moving reset times on the same account."""
        previous, self.sample = self.sample, None
        self.due = now + 60
        account, used, reset, allowed = inspect(response)
        if self.state is None:
            self.state = {"account": account, "attempt": None}
            self.save()
        if account != self.state["account"]:
            raise ValueError("账号已切换，已暂停发送")
        left = reset - now
        if left <= 0 or left > WINDOW + 90:
            self.status = "等待重置时间更新"
        elif used or left < WINDOW - 90:
            self.due = reset + 2
            self.status = "本轮已开始，等待下次刷新"
        elif not allowed:
            self.due = now + 300
            self.status = "等待周额度和普通额度可用"
        elif self.state["attempt"] is not None and now < self.state["attempt"] + WINDOW:
            self.due = min(now + 300, self.state["attempt"] + WINDOW + 2)
            self.status = "本轮已尝试，等待确认"
        elif busy:
            self.status = "优先处理续跑或排队任务"
        elif previous is None:
            self.sample = now, reset
            self.due = now + 15
            self.status = "15 秒后再次核对"
        else:
            elapsed = now - previous[0]
            if 12 <= elapsed <= 60 and abs(reset - previous[1] - elapsed) <= 4:
                return True
            self.status = "未确认空闲窗口，本次跳过"
        return False

    def reserve(self, now):
        # Preserve the attempt if a process exits before its receipt can be verified.
        self.state["attempt"] = now
        self.save()
        self.text = message(now)
        self.status = "已尝试发送，等待确认"
        self.due = now + 60
