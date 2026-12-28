import unittest

from mrouter.pace import (SubscriptionUsage, Window, about, doubt, effective_used, near_limit,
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

    def reading(self, status="ok", windows=None, detail="", read_at=None, **more):
        return SubscriptionUsage("x", status, [win(0.3, 0.5)] if windows is None else windows, detail,
                                 self.now if read_at is None else read_at, **more)

    def test_doubt_says_why_a_reading_does_not_tell_what_is_left(self):
        self.assertEqual(doubt(self.reading(), self.now), "")
        self.assertEqual(doubt(None, self.now), "not read")
        self.assertEqual(doubt(self.reading("unknown", [], "HTTP 500"), self.now), "HTTP 500")
        self.assertEqual(doubt(self.reading(estimated=True), self.now), "an estimate")
        self.assertEqual(doubt(self.reading(windows=[]), self.now), "no figures")

    def test_an_old_reading_is_in_doubt_once_all_its_windows_have_reset(self):
        weekly = Window("weekly", 0.4, WEEK, self.now + 3600)
        old = self.reading(windows=[Window("5h", 0.9, 18000, self.now - 3600), weekly],
                           observed_at=self.now - 6 * 86400)
        self.assertEqual(doubt(old, self.now), "")  # at least 40% of a week still open is used
        self.assertEqual(doubt(old, self.now + 7200), "read 6 days ago, before its limits reset")

    def test_about_says_what_a_figure_rests_on(self):
        self.assertEqual(about(self.reading(), self.now), "")
        self.assertEqual(about(self.reading(observed_at=self.now - 1800), self.now), "")  # not worth a word
        self.assertEqual(about(self.reading(detail="host reading", estimated=True, read_at=self.now - 7200), self.now),
                         "host reading, estimated, read 2 h ago")
        self.assertEqual(about(self.reading("unknown", [], "HTTP 500", self.now - 7200), self.now), "HTTP 500")


if __name__ == "__main__":
    unittest.main()
