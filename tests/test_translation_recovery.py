"""Offline regressions for the single deferred translation pass."""
import io
import json
import os
import sqlite3
import unittest
from collections import Counter
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import call, patch

import run
from newsagg import ai, db, english, meter, paperai, translate


class Unavailable(RuntimeError):
    status_code = 503


def reply(*items, finish="stop"):
    return ai.Result(json.dumps({"items": items}), "test", "test", finish_reason=finish)


class TranslationRecoveryTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(patch.object(ai, "load_env", side_effect=AssertionError("No credentials")))
        stack.enter_context(patch.object(db, "connect", side_effect=AssertionError("No real DB")))
        self.rows = [{"id": ch * 16, "title": "Robotics"} for ch in "abcd"]

    def test_titles_finish_first_pass_before_recovering_503(self):
        cases = [
            (translate, translate.translate, "untranslated", "set_title_zh", "BATCH", "zh"),
            (paperai, paperai.translate_papers, "papers_untranslated", "set_paper_title_zh", "BATCH", "zh"),
            (english, english.titles, "untranslated_en", "set_title_en", "TITLE_BATCH", "en"),
        ]
        for module, run, query, setter, size, lang in cases:
            a, b, c = [{"id": r["id"][:12], lang: "OK"} for r in self.rows[:3]]
            with self.subTest(task=run.__name__), patch.object(module, size, 2), \
                    patch.object(db, query, return_value=self.rows[:3]) as read, \
                    patch.object(db, "papers_untranslated_count", side_effect=[4, 1]), \
                    patch.object(db, setter) as save, patch.object(module, "complete",
                        side_effect=[Unavailable(), reply(c), reply(a, b)]) as request:
                self.assertEqual(run(limit=3) if module is paperai else run(), 3)
                if module is paperai:
                    read.assert_called_once_with(3)
                self.assertEqual(request.call_count, 3)
                self.assertEqual(save.call_args_list, [call(ch * 16, "OK") for ch in "cab"])
                for attempt, expected in zip(request.call_args_list, ("ab", "c", "ab")):
                    self.assertEqual("".join(ch for ch in "abcd" if ch * 12 in attempt.args[2]), expected)

    def test_only_resend_missing_ids_excluding_saved_rejected_and_blocked(self):
        self.rows[1]["title"] = "4.1 billion years"
        a = {"id": "a" * 12, "zh": "机器人学"}
        b = {"id": "b" * 12, "zh": "4.1亿年"}
        c = {"id": "c" * 12, "zh": "补译"}
        with patch.object(translate, "BATCH", 3), patch.object(db, "untranslated", return_value=self.rows), \
                patch.object(db, "set_title_zh") as save, patch.object(translate, "complete",
                    side_effect=[reply(a, a, b), reply(finish="safety"), reply(a, c, c)]) as request:
            self.assertEqual(translate.translate(), 2)
            self.assertEqual(request.call_count, 3)
            self.assertIn("d" * 12, request.call_args_list[1].args[2])
            self.assertIn("c" * 12, request.call_args.args[2])
            for ch in "abd":
                self.assertNotIn(ch * 12, request.call_args.args[2])
            self.assertEqual(save.call_args_list, [call("a" * 16, "机器人学"), call("c" * 16, "补译")])

    def test_no_third_pass_or_recovery_after_budget_stop(self):
        for size, error in [(4, Unavailable()), (1, meter.BudgetReached("stop"))]:
            with self.subTest(size=size), patch.object(translate, "BATCH", size), \
                    patch.object(db, "untranslated", return_value=self.rows), \
                    patch.object(translate, "complete", side_effect=[Unavailable(), error]) as request:
                self.assertEqual(translate.translate(), 0)
                self.assertEqual(request.call_count, 2)

    def test_partial_write_is_counted_without_resending_on_database_error(self):
        reports = []
        items = [{"id": r["id"][:12], "zh": "译文"} for r in self.rows]
        with patch.object(db, "untranslated", return_value=self.rows), \
                patch.object(db, "set_title_zh", side_effect=[None, sqlite3.OperationalError("locked")]), \
                patch.object(translate, "complete", return_value=reply(*items)) as request:
            with self.assertRaises(sqlite3.OperationalError):
                translate.translate(reports=reports)
            request.assert_called_once()
            self.assertEqual((reports[0].attempted, reports[0].saved), (4, 1))

    def test_english_quota_includes_skipped_briefs_and_events_in_pending(self):
        reports = []
        with patch.object(db, "untranslated_en", return_value=self.rows), \
                patch.object(db, "summaries_without_en", return_value=self.rows[:2]), \
                patch.object(db, "events_without_en", return_value=self.rows[:1]), \
                patch.object(english, "complete", side_effect=meter.BudgetReached("stop")) as request:
            self.assertEqual(english.run_all(reports=reports), 0)
            request.assert_called_once()
            self.assertEqual([(r.attempted, r.pending) for r in reports], [(0, 4), (0, 2), (0, 1)])

    def test_unselected_papers_are_pending_and_not_failed(self):
        reports = []
        with patch.object(db, "papers_untranslated_count", return_value=400), \
                patch.object(db, "papers_untranslated", return_value=self.rows[:1]), \
                patch.object(db, "set_paper_title_zh"), patch.object(paperai, "complete",
                    return_value=reply({"id": "a"*12, "zh": "译文"})):
            self.assertEqual(paperai.translate_papers(limit=1, reports=reports), 1)
        for part in ("成功率 100.00%", "失败 0 条", "未尝试 399 条", "剩余待翻译 399 条"):
            self.assertIn(part, reports[0].describe())

    def test_malformed_response_waits_for_other_batches_and_is_only_retried_once(self):
        malformed = ai.Result("invalid", "test", "test")
        with patch.object(translate, "BATCH", 2), patch.object(db, "untranslated", return_value=self.rows), \
                patch.object(translate, "dump_bad"), patch.object(db, "set_title_zh"), \
                patch.object(translate, "complete", side_effect=[malformed, reply(
                    {"id": "c" * 12, "zh": "甲"}, {"id": "d" * 12, "zh": "乙"}), malformed]) as request:
            self.assertEqual(translate.translate(), 2)
            self.assertEqual(request.call_count, 3)
            self.assertIn("c" * 12, request.call_args_list[1].args[2])
            self.assertIn("a" * 12, request.call_args_list[2].args[2])

    def test_english_briefs_and_events_recover_timeout_after_later_batches(self):
        long_text = "长" * (english.TEXT_CHAR_BUDGET // 2 + 1)
        summaries = [dict(region="world", category=k, ai_text=long_text, date="2026-01-01",
                          generated_at="now") for k in ("科技", "社会")]
        events = [dict(id=k, title="标题", summary=long_text) for k in ("event-a", "event-b")]
        cases = [
            (english.summaries, "summaries_without_en", "set_summary_en", summaries,
             ["world|科技", "world|社会"], {"en": "Brief"}),
            (english.events, "events_without_en", "set_event_en", events,
             ["event-a", "event-b"], {"title": "Title", "summary": "Brief"}),
        ]
        for run, query, setter, rows, ids, fields in cases:
            first, second = [reply(dict(id=k, **fields)) for k in ids]
            with self.subTest(task=run.__name__), patch.object(db, query, return_value=rows), \
                    patch.object(db, setter) as save, patch.object(english, "complete",
                        side_effect=[TimeoutError(), second, first]) as request:
                self.assertEqual(run(), 2)
                self.assertEqual(save.call_count, 2)
                self.assertEqual(request.call_count, 3)
                for attempt, expected in zip(request.call_args_list, [*ids, ids[0]]):
                    self.assertIn(expected, attempt.args[2])


class TranslationRunTests(unittest.TestCase):
    """Keep the real run, quota, batching and SQLite paths. Simulate the service and time."""

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        stack.callback(self.conn.close)
        stack.enter_context(patch.object(db, "connect", return_value=self.conn))
        db.init()
        stack.enter_context(patch.dict(os.environ, {"GEMINI_API_KEY": "test"}, clear=True))
        for name in ("_BUSY", "_DAILY_BLOCKED", "_RL"):
            stack.enter_context(patch.object(ai, name, {}))
        for target in ("ai.load_env", "ai._client", "fetch.run", "journals.fetch", "paperai.pick_all",
                       "events.build_all", "classify.classify", "summarize.summarize", "render.render"):
            stack.enter_context(patch("newsagg." + target))
        self.clock = stack.enter_context(patch.object(ai, "time"))
        self.clock.monotonic.return_value = 100
        self.send = stack.enter_context(patch.object(ai, "_call"))
        self.output = stack.enter_context(redirect_stdout(io.StringIO()))

    def populate(self, size):
        now = datetime.now(timezone.utc)
        self.conn.executemany(
            """INSERT INTO articles
               (id, source, source_name, region, title, url, lang, published_at, fetched_at)
               VALUES (?, 'bbc', 'BBC', 'world', 'Test', ?, 'en', ?, ?)""",
            [(f"{i:012d}-fixture", f"https://example.test/{i}",
              (now - timedelta(seconds=i+1)).isoformat(), now.isoformat()) for i in range(size)])
        self.conn.commit()

    def summary(self):
        log = self.output.getvalue()
        self.assertNotIn("[中断]", log)
        self.assertNotIn("[跳过]", log)
        self.assertLess(log.index("] 渲染"), log.index("翻译汇总"))
        return log.split("翻译汇总")[-1]

    def test_41_batches_with_16_failures_and_one_persistent_outage(self):
        self.populate(1001)
        failed = {4, 6, 8, 11, 14, 15, 16, 17, 23, 27, 29, 30, 31, 32, 36, 38}
        attempts = Counter()

        def send(client, provider, role, system, user, *args):
            ids = [line.split("\t")[0] for line in user.splitlines()[1:]]
            batch = int(ids[0]) // 25 + 1
            attempts[batch] += 1
            if batch == 38 or (batch in failed and attempts[batch] <= 4):
                raise Unavailable()
            return json.dumps({"items": [{"id": sid, "zh": "译文"} for sid in ids]}), None, "stop"

        self.send.side_effect = send
        run.main(["--no-open"])
        summary = self.summary()
        for part in ("成功 976/1001", "成功率 97.50%", "补译成功 375", "失败 25", "剩余待翻译 25"):
            self.assertIn(part, summary)
        self.assertEqual(len(db.untranslated()), 25)
        self.assertEqual(attempts[38], 8)
        self.assertEqual(self.send.call_count, 25 + 15 * 5 + 8)
        self.assertEqual(meter.stats()["used"], self.send.call_count)
        # The last recovery also fails. Don't sleep again without another call.
        self.assertEqual(self.clock.sleep.call_args_list.count(call(60)), len(failed))

    def test_budget_stops_before_retry_without_marking_unattempted_rows_failed(self):
        self.populate(51)
        self.send.side_effect = Unavailable()
        run.main(["--max-requests", "1", "--no-open"])
        summary = self.summary()
        for part in ("成功 0/25", "成功率 0.00%", "失败 25", "未尝试 26", "剩余待翻译 51"):
            self.assertIn(part, summary)
        self.assertEqual(self.send.call_count, 1)
        self.clock.sleep.assert_not_called()
