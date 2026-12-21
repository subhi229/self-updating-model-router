import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace

from mrouter import aa
from mrouter.routes import load_routes

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "aa-free-sample.json"


def _fixture():
    return json.loads(FIXTURE.read_text())


class FakeResp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class AATests(unittest.TestCase):
    def test_normalize_name(self):
        n = aa.normalize_name
        self.assertEqual(n("Claude Opus 5.5 (Max, Default Fallback)"), "claude opus 5.5")
        self.assertEqual(n("GLM-5.3-Flash Max"), "glm 5.3 flash")
        self.assertEqual(n("Qwen3.5 122B A10B Non-reasoning"), "qwen3.5 122b a10b")
        self.assertEqual(n("Tencent Hy4"), "tencent hy4")

    def test_effort_of(self):
        e = aa.effort_of
        self.assertEqual(e("Claude Opus 5.5 (Xhigh, Default Fallback)"), "xhigh")
        self.assertEqual(e("GPT-6.2 Astra (xhigh)"), "xhigh")
        self.assertEqual(e("GPT-6 Sol (Daybreak Blue, max)"), "max")
        self.assertEqual(e("GLM-5.3-Flash (Max)"), "max")
        self.assertIsNone(e("Qwen4 Max"))  # a product name, not an effort: AA puts efforts in parentheses
        self.assertIsNone(e("Mistral Medium 3"))
        self.assertEqual(e("Gemini 4 Neon (Low)"), "low")
        self.assertIsNone(e("Claude Opus 4.6 (Non-reasoning, High)"))
        self.assertIsNone(e("Qwen3.5 122B A10B Non-reasoning"))
        self.assertIsNone(e("Claude 4.5 Haiku (Reasoning)"))
        self.assertIsNone(e("Kimi K3.1 Pro"))

    def test_parse_fixture(self):
        models = aa.parse_models(_fixture())
        self.assertEqual(len(models), 25)
        by = {m.name: m for m in models}
        opus = by["Claude Opus 5.5 (Max, Default Fallback)"]
        self.assertEqual(opus.intelligence, 59.4)
        self.assertEqual(opus.cost_per_task, 11.3452)
        self.assertFalse(opus.cost_estimated)
        self.assertEqual(opus.creator, "Anthropic")
        self.assertEqual(set(opus.capabilities), set(aa.CAPABILITY_KEYS))
        self.assertEqual(opus.benchmarks, {})
        null = by["Null Model (Max)"]
        self.assertIsNone(null.intelligence)
        self.assertIsNone(null.cost_per_task)
        # every non-null item maps to a route model's aa_names
        known = {a for m in load_routes(ROOT / "tests" / "fixtures" / "routes.json").models for a in m.aa_names}
        for m in models:
            if m.name != "Null Model (Max)":
                self.assertIn(m.base_name, known, m.name)

    def test_cost_estimate(self):
        raw = {"data": [{"id": "x", "slug": "x", "name": "X (Max)",
                         "model_creator": {"name": "C"},
                         "evaluations": {aa.INTELLIGENCE_KEY: 10.0},
                         "pricing": {"price_1m_input_tokens": 2.0, "price_1m_output_tokens": 10.0}}]}
        m = aa.parse_models(raw)[0]
        self.assertAlmostEqual(m.cost_per_task, 0.2)
        self.assertTrue(m.cost_estimated)

    def test_fetch_all_paginates(self):
        calls = []
        pages = {1: {"tier": "free", "pagination": {"has_more": True}, "data": [{"a": 1}, {"a": 2}]},
                 2: {"tier": "free", "pagination": {"has_more": False}, "data": [{"a": 3}]}}

        def opener(req, timeout=None):
            calls.append(req)
            page = int(req.full_url.split("page=")[1].split("&")[0])
            return FakeResp(pages[page])

        out = aa.fetch_all("fake-key", opener=opener)
        self.assertEqual(len(out["data"]), 3)
        self.assertEqual(out["tier"], "free")
        self.assertIn("fetched_at", out)
        self.assertEqual(len(calls), 2)
        for c in calls:
            self.assertEqual(c.get_header("X-api-key"), "fake-key")
            self.assertIn("/language/models/free", c.full_url)
        self.assertIn("page=1", calls[0].full_url)
        self.assertIn("page=2", calls[1].full_url)

    def test_fetch_all_refuses_a_page_without_data(self):
        """An error sent as a normal answer must not pass for the last page: the scores would be cut short."""
        pages = {1: {"tier": "free", "pagination": {"has_more": True, "total_pages": 2}, "data": [{"a": 1}]},
                 2: {"error": "temporarily unavailable"}}

        def opener(req, timeout=None):
            return FakeResp(pages[int(req.full_url.split("page=")[1].split("&")[0])])

        with self.assertRaises(aa.AAError) as cm:
            aa.fetch_all("fake-key", opener=opener)
        self.assertIn("page 2", str(cm.exception))
        with self.assertRaises(aa.AAError):
            aa.fetch_all("fake-key", opener=lambda req, timeout=None: FakeResp(["not", "an", "object"]))

    def test_read_saved(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "aa-latest.json"
            self.assertIsNone(aa.read_saved(p))
            p.write_text('{"fetched_at": "2026-12')  # a write cut short
            self.assertIsNone(aa.read_saved(p))
            p.write_text('{"fetched_at": "2026-12-06", "data": []}')
            self.assertEqual(aa.read_saved(p)["fetched_at"], "2026-12-06")

    def test_fetch_all_stops_at_total_pages(self):
        calls = []

        def opener(req, timeout=None):
            calls.append(req)
            if len(calls) > 5:
                raise AssertionError("runaway pagination")
            return FakeResp({"tier": "free", "pagination": {"has_more": True, "total_pages": 2},
                             "data": [{"a": len(calls)}]})

        out = aa.fetch_all("fake-key", opener=opener)
        self.assertEqual(len(calls), 2)
        self.assertEqual(out["data"], [{"a": 1}, {"a": 2}])

    def test_fetch_all_caps_at_50_pages(self):
        for pagination in ({"has_more": True}, {"has_more": True, "total_pages": 80}):
            calls = []

            def opener(req, timeout=None):
                calls.append(req)
                if len(calls) > 60:
                    raise AssertionError("runaway pagination")
                return FakeResp({"tier": "free", "pagination": pagination, "data": [{"a": 1}]})

            with self.assertRaises(aa.AAError) as cm:
                aa.fetch_all("fake-key", opener=opener)
            self.assertEqual(len(calls), 50, pagination)
            self.assertIn("50 pages", str(cm.exception))

    def test_fetch_http_error(self):
        def opener(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b""))

        with self.assertRaises(aa.AAError) as cm:
            aa.fetch_all("fake-key", opener=opener)
        self.assertEqual(cm.exception.status, 403)

    def test_get_api_key_env_and_keychain(self):
        def boom(*a, **k):
            raise AssertionError("should not run")

        with tempfile.TemporaryDirectory() as d:
            env = {"XDG_CONFIG_HOME": d}  # an empty config dir: no key file
            self.assertEqual(aa.get_api_key(dict(env, AA_API_KEY="envkey"), run=boom), "envkey")
            ok = lambda *a, **k: SimpleNamespace(returncode=0, stdout="k\n")
            self.assertEqual(aa.find_api_key(env, run=ok), ("k", "macOS Keychain item " + aa.KEYCHAIN_SERVICE))
            bad = lambda *a, **k: SimpleNamespace(returncode=44, stdout="")
            self.assertEqual(aa.find_api_key(env, run=bad), (None, ""))

    def test_get_api_key_file(self):
        def boom(*a, **k):
            raise AssertionError("should not run")

        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "model-router" / "aa-api-key"
            path.parent.mkdir()
            path.write_text("  filekey\n")
            env = {"XDG_CONFIG_HOME": d}
            self.assertEqual(aa.key_file(env), path)
            self.assertEqual(aa.find_api_key(env, run=boom), ("filekey", "key file %s" % path))
            # the environment variable wins over the file
            self.assertEqual(aa.get_api_key(dict(env, AA_API_KEY="envkey"), run=boom), "envkey")


def item(name, cost=None, out_price=10.0, speed=None, seconds=None):
    v3 = {"mean_output_tokens_per_second": speed}
    if seconds is not None:
        v3["time_per_task_seconds"] = seconds
    return {"id": name, "name": name, "slug": name, "evaluations": {},
            "pricing": {"price_1m_input_tokens": 2.0, "price_1m_output_tokens": out_price},
            "artificial_analysis_intelligence_index_cost": {"cost_per_task": {"total_cost": cost}} if cost else None,
            "performance_v3": v3}


def parsed(*items):
    return {m.name: m for m in aa.parse_models({"data": list(items)})}


class TimingTest(unittest.TestCase):
    def test_exact_time_per_task_is_read(self):
        m = parsed(item("A", cost=1.0, speed=50.0, seconds=300.0))["A"]
        self.assertEqual((m.task_seconds, m.time_estimated), (300.0, False))

    def test_time_is_estimated_from_cost_price_and_speed(self):
        # 1.00 USD per task at 10 USD per million output tokens is 100,000 tokens; at 50 tokens a second, 2,000 seconds
        m = parsed(item("A", cost=1.0, out_price=10.0, speed=50.0))["A"]
        self.assertEqual((m.task_seconds, m.time_estimated), (2000.0, True))

    def test_no_estimate_without_a_real_cost_per_task(self):
        # the fixed-token cost fallback says nothing about how long a task runs
        m = parsed(item("A", cost=None, speed=50.0))["A"]
        self.assertTrue(m.cost_estimated)
        self.assertIsNone(m.task_seconds)

    def test_no_estimate_from_a_zero_or_missing_speed_or_price(self):
        # each case lacks one thing only: the others have what an estimate needs
        for kw in ({"speed": 0}, {"speed": None}, {"out_price": 0, "speed": 50.0}, {"out_price": None, "speed": 50.0},
                   {"out_price": -1.0, "speed": 50.0}, {"speed": -5.0}):
            self.assertIsNone(parsed(item("A", cost=1.0, **kw))["A"].task_seconds, kw)

    def test_estimates_are_not_mixed_with_exact_times(self):
        got = parsed(item("A", cost=1.0, speed=50.0, seconds=300.0), item("B", cost=1.0, speed=50.0))
        self.assertEqual((got["A"].task_seconds, got["B"].task_seconds), (300.0, None))
        self.assertFalse(got["B"].time_estimated)

    def test_a_row_with_no_timing_data_has_no_time(self):
        # rows saved before timing was read, or a tier that sends none
        for v3 in (None, {}, "n/a", {"time_per_task_seconds": 0}, {"time_per_task_seconds": True}):
            m = parsed(dict(item("A", cost=1.0), performance_v3=v3))["A"]
            self.assertEqual((m.task_seconds, m.time_estimated), (None, False), v3)


if __name__ == "__main__":
    unittest.main()
