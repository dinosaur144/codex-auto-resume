import hashlib
import json
import msvcrt
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import five_hour as f


def sample(now, *, account="test", used=0, week=15, allowed=True, offset=18000):
    bucket = {
        "limitId": "codex",
        "primary": {
            "windowDurationMins": 300,
            "usedPercent": used,
            "resetsAt": now + offset,
        },
        "secondary": {"windowDurationMins": 10080, "usedPercent": week},
        "spendControlReached": False,
        "rateLimitReachedType": None,
    }
    return {
        "accountId": account,
        "ordinaryUsageAllowed": allowed,
        "rateLimitsByLimitId": {"codex": bucket},
        "rateLimits": bucket,
    }


class StarterTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())) / str(
            uuid4()
        )
        self.folder.mkdir()

    def open_starter(self):
        handle = f.acquire(self.folder)
        self.assertIsNotNone(handle)
        self.addCleanup(handle.close)
        return f.Starter(self.folder, handle)

    def test_standalone_lock_is_shared(self):
        self.assertFalse(f.running(self.folder))
        with (self.folder / "watch.lock").open("a+b") as old:
            msvcrt.locking(old.fileno(), msvcrt.LK_NBLCK, 1)
            self.assertTrue(f.running(self.folder))
            self.assertIsNone(f.acquire(self.folder))
        owner = self.open_starter()
        self.assertTrue(f.running(self.folder))
        owner.handle.close()
        self.assertFalse(f.running(self.folder))

    def test_partly_used_window_then_two_moving_samples(self):
        owner = self.open_starter()
        self.assertFalse(owner.observe(sample(100, used=17, offset=60), 100, False))
        self.assertEqual(owner.due, 162)
        first = sample(162)
        bucket = first["rateLimits"]
        bucket["secondary"], bucket["primary"] = bucket["primary"], bucket["secondary"]
        self.assertFalse(owner.observe(first, 162, False))
        self.assertEqual(owner.due, 177)
        second = sample(177)
        second["rateLimitsByLimitId"] = None
        self.assertTrue(owner.observe(second, 177, False))
        self.assertIsNone(owner.state["attempt"])

    def test_fixed_deadline_at_rounded_zero(self):
        owner = self.open_starter()
        self.assertFalse(owner.observe(sample(100), 100, False))
        self.assertFalse(owner.observe(sample(100), 115, False))
        self.assertFalse(owner.observe(sample(130, offset=17000), 130, False))
        self.assertIsNone(owner.sample)

    def test_stale_or_premature_second_sample(self):
        owner = self.open_starter()
        for elapsed in (5, 61):
            with self.subTest(elapsed=elapsed):
                self.assertFalse(owner.observe(sample(100), 100, False))
                self.assertFalse(
                    owner.observe(sample(100 + elapsed), 100 + elapsed, False)
                )

    def test_account_switch_resets_pair_without_changing_binding(self):
        owner = self.open_starter()
        self.assertFalse(owner.observe(sample(100), 100, False))
        with self.assertRaisesRegex(ValueError, "账号已切换"):
            owner.observe(sample(115, account="other"), 115, False)
        self.assertFalse(owner.observe(sample(130), 130, False))
        owner.handle.close()
        fresh = self.open_starter()
        with self.assertRaisesRegex(ValueError, "账号已切换"):
            fresh.observe(sample(145, account="other"), 145, False)

    def test_busy_or_restricted_second_read_requires_new_pair(self):
        owner = self.open_starter()
        for kwargs in (
            {"week": 100},
            {"allowed": False},
            {"allowed": None},
            {"used": 1},
            {"offset": 0},
            {"offset": 18100},
            {},
        ):
            with self.subTest(kwargs=kwargs):
                self.assertFalse(owner.observe(sample(100), 100, False))
                self.assertFalse(owner.observe(sample(115, **kwargs), 115, not kwargs))
                self.assertIsNone(owner.sample)
                self.assertIsNone(owner.state["attempt"])

    def test_standalone_ledger_and_attempt_survive_restart(self):
        stamp = int(datetime.fromisoformat("2026-12-06T15:59:50+00:00").timestamp())
        path = self.folder / "state.json"
        account = hashlib.sha256(b"test").hexdigest()
        path.write_text(
            json.dumps({"account": account, "attempt": stamp - 18000}), encoding="utf8"
        )
        self.assertEqual(f.saved_target(self.folder.parent), self.folder.name)
        owner = self.open_starter()
        self.assertFalse(owner.observe(sample(stamp), stamp, False))
        sent = stamp + 15
        self.assertTrue(owner.observe(sample(sent), sent, False))
        owner.reserve(sent)
        self.assertEqual(owner.text, "7日0时开启5小时额度")
        self.assertEqual(
            json.loads(path.read_text(encoding="utf8")),
            {"account": account, "attempt": sent},
        )
        owner.handle.close()
        fresh = self.open_starter()
        for now in (sent + 15, sent + 30, sent + 17999, sent + 18000):
            self.assertFalse(fresh.observe(sample(now), now, False))
        self.assertTrue(fresh.observe(sample(sent + 18015), sent + 18015, False))

    def test_missing_or_ambiguous_saved_target(self):
        self.assertIsNone(f.saved_target(self.folder.parent))
        owner = self.open_starter()
        owner.observe(sample(100), 100, False)
        other = self.folder.parent / str(uuid4())
        other.mkdir()
        (other / "state.json").touch()
        with self.assertRaises(ValueError):
            f.saved_target(self.folder.parent)
