"""Detect a five-hour rollover from successful account/rateLimits/read snapshots."""


class ResetNotice:
    def __init__(self):
        self._account = None
        self._end = None
        self.due = None

    def observe(self, response, now):
        if self.due is not None and now >= self.due:
            self.due = now + 30
        if not isinstance(response, dict):
            return None
        account = response.get("accountId")
        if not isinstance(account, str) or not account.strip():
            return None
        if account != self._account:
            self._account = account
            self._end = self.due = None

        pools = response.get("rateLimitsByLimitId")
        if pools is None:
            quota = response.get("rateLimits")
        elif isinstance(pools, dict):
            quota = pools.get("codex")
        else:
            return None
        if not isinstance(quota, dict) or quota.get("limitId") not in (None, "codex"):
            return None
        windows = [
            w
            for w in (quota.get("primary"), quota.get("secondary"))
            if isinstance(w, dict)
        ]
        five = [w for w in windows if w.get("windowDurationMins") == 300]
        if len(five) != 1:
            return None
        end, used = five[0].get("resetsAt"), five[0].get("usedPercent")
        if (
            type(end) is not int
            or type(used) not in (int, float)
            or not 0 <= used <= 100
        ):
            return None
        if end <= now:
            self.due = now + 30
            return None

        previous = self._end
        # While idle, a fresh 0% deadline can keep moving forward with the clock.
        # It can confirm the previous rollover but cannot start the next timer.
        floating = used == 0 and end - now >= 5 * 3600 - 90
        self._end = self.due = None if floating else end
        # A service deadline drifting by a second is still the same window.
        if previous is None or now < previous - 2 or end - previous < 90:
            return None

        message = f"5 小时额度已刷新，剩余 {100 - used:g}%。"
        for w in windows:
            if w.get("windowDurationMins") == 10080 and w.get("usedPercent") == 100:
                message += "周额度已用尽。"
        allowed = response.get("ordinaryUsageAllowed")
        if (
            allowed is False
            or quota.get("spendControlReached") is True
            or quota.get("rateLimitReachedType")
        ):
            message += "普通额度仍受限。"
        elif allowed is not True:
            message += "普通额度是否可用尚未确认。"
        return message
