"""Exercise real quota reservations with a fake SDK and a simulated retry clock."""
import io
import os
import sqlite3
import unittest
from contextlib import ExitStack, redirect_stdout
from unittest.mock import call, patch

from newsagg import ai, db, meter


def failure(code=503, message="busy"):
    error = RuntimeError(message)
    error.status_code = code
    return error


OK = ("translated", None, "stop")


class BusyModelTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(patch.dict(os.environ, {
            "GEMINI_API_KEY": "fake", "OPENAI_API_KEY": "fake",
        }, clear=True))
        self.conn = sqlite3.connect(":memory:")
        stack.callback(self.conn.close)
        stack.enter_context(patch.object(db, "connect", return_value=self.conn))
        db.init()
        for name in ("_BUSY", "_DAILY_BLOCKED", "_RL"):
            stack.enter_context(patch.object(ai, name, {}))
        stack.enter_context(patch.object(ai, "load_env"))
        stack.enter_context(patch.object(ai, "_client"))
        self.send = stack.enter_context(patch.object(ai, "_call"))
        self.clock = stack.enter_context(patch.object(ai, "time"))
        self.clock.monotonic.return_value = 1000
        self.clock.sleep.side_effect = self.elapse

    def elapse(self, seconds):
        self.clock.monotonic.return_value += seconds

    def statuses(self):
        return [r[0] for r in self.conn.execute("SELECT status FROM ai_requests ORDER BY id")]

    def test_retry_delays_and_metering(self):
        self.send.side_effect = [failure(), failure(), failure(), OK, OK]
        result = ai.complete("translate", "s", "u")
        self.assertEqual(result.text, "translated")
        ai.complete("classify", "s", "u")
        self.assertEqual(self.clock.sleep.call_args_list, [call(5), call(15), call(30)])
        self.assertEqual(self.statuses(), ["503", "503", "503", "ok", "ok"])

    def test_pause_applies_to_next_call_on_same_model_only(self):
        self.send.side_effect = [failure() for _ in range(4)] + [OK, OK, OK]
        with self.assertRaisesRegex(RuntimeError, "busy"):
            ai.complete("translate", "s", "u")
        self.assertEqual(self.statuses(), ["503"] * 4)
        os.environ["BRIEFME_GEMINI_EVENTS_MODEL"] = "another-model"
        ai.complete("events", "s", "u")
        self.assertEqual(self.clock.sleep.call_args_list, [call(5), call(15), call(30)])
        self.elapse(17)
        ai.complete("classify", "s", "u")
        ai.complete("translate", "s", "u")
        self.assertEqual(self.clock.sleep.call_args_list, [call(5), call(15), call(30), call(43)])

    def test_one_shot_calls_share_streak_and_do_not_retry(self):
        self.send.side_effect = [failure() for _ in range(4)] + [OK]
        with meter.run_budget(4):
            for _ in range(4):
                with self.assertRaisesRegex(RuntimeError, "busy"):
                    ai.complete("compare", "s", "u", attempts=1)
            with self.assertRaises(meter.BudgetReached) as stopped:
                ai.complete("events", "s", "u")
            self.assertFalse(stopped.exception.attempted)
        self.clock.sleep.assert_not_called()
        self.assertEqual(self.send.call_count, 4)
        ai.complete("events", "s", "u")
        self.clock.sleep.assert_called_once_with(60)

    def test_cooldown_replaces_backoff_when_streak_crosses_calls(self):
        self.send.side_effect = [failure() for _ in range(4)] + [OK]
        with self.assertRaisesRegex(RuntimeError, "busy"):
            ai.complete("compare", "s", "u", attempts=1)
        ai.complete("summarize", "s", "u")
        self.assertEqual(self.clock.sleep.call_args_list, [call(5), call(15), call(60)])

    def test_success_and_non_503_responses_break_the_streak(self):
        self.send.side_effect = [failure(), failure(), OK, failure(), failure(),
                                 failure(429, "PerMinute retry in 2s"), failure(), OK]
        ai.complete("events", "s", "u")
        ai.complete("classify", "s", "u")
        self.assertEqual(self.clock.sleep.call_args_list,
                         [call(5), call(15), call(5), call(15), call(3), call(30)])

    def test_run_cap_prevents_unnecessary_sleep_and_distinguishes_unattempted(self):
        self.send.side_effect = failure()
        with meter.run_budget(2):
            for attempted in (True, False):
                with self.assertRaises(meter.BudgetReached) as stopped:
                    ai.complete("translate", "s", "u")
                self.assertEqual(stopped.exception.attempted, attempted)
        self.clock.sleep.assert_called_once_with(5)
        self.assertEqual(self.statuses(), ["503", "503"])

    def test_local_daily_cap_stops_before_retry(self):
        os.environ["BRIEFME_GEMINI_RPD"] = "1"
        self.send.side_effect = failure()
        with self.assertRaises(meter.BudgetReached) as stopped:
            ai.complete("translate", "s", "u")
        self.assertTrue(stopped.exception.attempted)
        self.clock.sleep.assert_not_called()
        self.assertEqual(self.statuses(), ["503"])

    def test_cached_daily_limit_is_unattempted_and_preserves_explicit_fallback(self):
        daily = failure(429, "GenerateRequestsPerDayPerProjectPerModel")
        self.send.side_effect = [daily, OK]
        with self.assertRaises(RuntimeError) as initial:
            ai.complete("events", "s", "u")
        self.assertIs(initial.exception, daily)
        with self.assertRaises(meter.BudgetReached) as cached:
            ai.complete("translate", "s", "u")
        self.assertFalse(cached.exception.attempted)
        self.assertTrue(ai.is_daily_limit(cached.exception))
        self.assertEqual(self.statuses(), ["daily_limit"])
        os.environ.update(BRIEFME_GEMINI_ONLY="0", AI_PROVIDERS="gemini,openai")
        self.assertEqual(ai.complete("translate", "s", "u").provider, "openai")
        self.assertEqual(self.statuses(), ["daily_limit", "ok"])
        self.clock.sleep.assert_not_called()


if __name__ == "__main__":
    unittest.main()
