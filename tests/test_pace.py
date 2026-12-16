import unittest

from mrouter.pace import (SubscriptionUsage, Window, effective_used, near_limit,
                          subscription_pace, window_pace)

WEEK = 10080 * 60


def win(used, elapsed, now=1000000.0, secs=WEEK):
    return Window("weekly", used, secs, now + (1 - elapsed) * secs)


class PaceTest(unittest.TestCase):
    now = 1000000.0

    def test_pace_mid_window(self):
        self.assertAlmostEqual(window_pace(win(0.40, 0.6), self.now), 0.667, places=3)

    def test_pace_early_window_floor(self):
        self.assertAlmostEqual(window_pace(win(0.02, 0.01), self.now), 0.4, places=6)

    def test_expired_window_counts_as_reset(self):
        w = Window("weekly", 0.95, WEEK, self.now - 1)
        self.assertEqual(effective_used(w, self.now), 0.0)
        self.assertEqual(window_pace(w, self.now), 0.0)

    def test_subscription_pace_worst_window(self):
        u = SubscriptionUsage("x", "ok", [win(0.25, 0.5), win(0.65, 0.5)], "", self.now)
        self.assertAlmostEqual(subscription_pace(u, self.now), 1.3)
        unk = SubscriptionUsage("x", "unknown", [], "no", self.now)
        self.assertEqual(subscription_pace(unk, self.now), 1.0)

    def test_near_limit(self):
        def u(w):
            return SubscriptionUsage("x", "ok", [w], "", self.now)
        self.assertTrue(near_limit(u(win(0.91, 0.5)), self.now))
        self.assertFalse(near_limit(u(win(0.89, 0.5)), self.now))
        self.assertFalse(near_limit(u(Window("w", 0.95, WEEK, self.now - 1)), self.now))

    def test_near_limit_at_a_pools_own_threshold(self):
        small = SubscriptionUsage("x", "ok", [win(0.62, 0.5)], "", self.now, near_at=0.6)
        self.assertTrue(near_limit(small, self.now))
        self.assertFalse(near_limit(SubscriptionUsage("x", "ok", [win(0.62, 0.5)], "", self.now), self.now))


if __name__ == "__main__":
    unittest.main()
