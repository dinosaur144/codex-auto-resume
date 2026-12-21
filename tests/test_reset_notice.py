import unittest

from reset_notice import ResetNotice


def snapshot(end, used, account="a", week=40, allowed=True):
    return {
        "accountId": account,
        "ordinaryUsageAllowed": allowed,
        "rateLimits": {
            "limitId": "codex",
            "primary": {
                "windowDurationMins": 300,
                "usedPercent": used,
                "resetsAt": end,
            },
            "secondary": {"windowDurationMins": 10080, "usedPercent": week},
        },
    }


class ResetNoticeTests(unittest.TestCase):
    def setUp(self):
        self.notice = ResetNotice()
        self.observe = self.notice.observe

    def test_partial_usage_and_repeated_manual_refresh(self):
        self.assertIsNone(self.observe(snapshot(200, 14), 100))
        self.assertEqual(self.notice.due, 200)
        self.assertIsNone(self.observe(snapshot(200, 34), 199))
        self.assertIn("已刷新", self.observe(snapshot(18200, 0), 200))
        self.assertIsNone(self.observe(snapshot(18200, 0), 200))
        self.assertIsNone(self.observe(snapshot(18200, 8), 260))
        self.assertEqual(self.notice.due, 18200)
        self.assertIn("99%", self.observe(snapshot(36200, 1), 18230))

    def test_idle_deadline_keeps_moving(self):
        for now in (100, 115, 1500, 26000, 60000):
            self.assertIsNone(self.observe(snapshot(now + 18000, 0), now))
            self.assertIsNone(self.notice.due)

    def test_rounded_zero_with_shorter_remaining_time(self):
        self.assertIsNone(self.observe(snapshot(500, 0), 100))
        self.assertIn("100%", self.observe(snapshot(18500, 0), 501))
        self.assertIsNone(self.observe(snapshot(18600, 0), 600))

    def test_stale_deadline_missing_data_then_recovery(self):
        self.observe(snapshot(200, 100), 100)
        self.assertIsNone(self.observe(snapshot(200, 100), 201))
        self.assertEqual(self.notice.due, 231)
        for response in (
            None,
            {},
            {"accountId": "a"},
            snapshot(None, 0),
            snapshot(18250, -1),
            snapshot(18250, True),
            snapshot(18250, 0, account=None),
        ):
            with self.subTest(response=response):
                self.assertIsNone(self.observe(response, 231))
        self.assertEqual(self.notice.due, 261)
        self.assertIn("已刷新", self.observe(snapshot(18260, 0), 261))

    def test_rebaseline_after_account_change(self):
        self.observe(snapshot(200, 100), 100)
        self.assertIsNone(self.observe(snapshot(300, 15, "b"), 201))
        self.assertIsNone(self.observe(snapshot(19000, 1, "a"), 1000))
        self.assertEqual(self.notice.due, 19000)

    def test_swapped_windows_and_restrictions(self):
        self.observe(snapshot(200, 100), 100)
        response = snapshot(18200, 0, allowed=False, week=100)
        q = response.pop("rateLimits")
        q["primary"], q["secondary"] = q["secondary"], q["primary"]
        response["rateLimitsByLimitId"] = {"codex": q}
        message = self.observe(response, 200)
        self.assertIn("周额度已用尽", message)
        self.assertIn("普通额度仍受限", message)

    def test_only_five_hour_window_and_unknown_permission(self):
        self.observe(snapshot(200, 60), 100)
        response = snapshot(18200, 1, allowed=None)
        response["rateLimits"]["secondary"] = None
        self.assertIn("尚未确认", self.observe(response, 210))

    def test_deadline_changed_early(self):
        self.observe(snapshot(200, 100), 100)
        self.assertIsNone(self.observe(snapshot(300, 14), 150))
        self.assertEqual(self.notice.due, 300)
        self.assertIsNone(self.observe(snapshot(300, 15), 201))

    def test_one_second_of_clock_jitter_is_not_a_reset(self):
        self.observe(snapshot(200, 100), 150)
        self.assertIsNone(self.observe(snapshot(201, 100), 200))
        self.assertIn("已刷新", self.observe(snapshot(18200, 0), 201))
