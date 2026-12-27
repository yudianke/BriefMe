"""No network, no .env, no production DB. Examples from the offline review."""
import contextlib
import io
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from newsagg import ai, classify, db, english, paperai, quality, translate
from newsagg.models import CATEGORIES, WINDOW_HOURS


def reply(items, key="items", stop="stop"):
    return SimpleNamespace(text=json.dumps({key: items}, ensure_ascii=False), finish_reason=stop)


class LocalChecks(unittest.TestCase):
    def test_scale_mismatches_in_both_directions(self):
        for source, translated in [
            ("Formed ≳4.1 billion years ago", "形成于约4.1亿年前"),
            ("SoftBank seeks $100 billion", "软银寻求100亿美元"),
            ("融资21亿美元", "$21 billion funding"),
            ("Invested $270mn", "投资270万元"),
            ("Shares fell by 3%", "股价下跌了30％"),
        ]:
            with self.subTest(source=source):
                self.assertTrue(quality.numeric_issue(source, translated))
                self.assertEqual(quality.safe_translation(source, translated, "原文"), "原文")

    def test_valid_rounded_and_ambiguous_claims_not_flagged(self):
        for source, translated in [
            ("Formed ≳4.1 billion years ago", "形成于41亿多年前"),
            ("$1,250 million", "12.5亿美元"),
            ("$1 trillion", "１万亿美元"),
            ("$4.123 billion", "约41亿美元"),
            ("$1bn to $2bn", "约1亿元"),
            ("$1 billion, 50 percent match", "10亿美元，匹配率50％"),
            ("3.5% or more", "超过3.5%"),
            ("Research", "事件0"),
            ("", ""),
        ]:
            with self.subTest(source=source):
                self.assertFalse(quality.numeric_issue(source, translated))

    def test_order_is_not_causation(self):
        source = "Nikkei falls over 3% ahead of election results"
        self.assertTrue(quality.translation_issue(source, "受选举结果影响，日经指数跌超3%"))
        self.assertFalse(quality.translation_issue(source, "选举结果公布前，日经指数跌超3%"))
        self.assertFalse(quality.translation_issue(
            "Stocks fall due to oil prices ahead of elections", "受油价影响，股市下跌"))

    def test_paper_reason_does_not_introduce_numeric_claim(self):
        reason = quality.safe_pick_reason("Robot localization", "", "提高精度95%")
        self.assertNotIn("95%", reason)
        self.assertEqual(quality.safe_pick_reason(
            "Robot localization", "95% accuracy", "精度95%"), "精度95%")


class PipelineChecks(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.patch(ai, "load_env", side_effect=AssertionError("no credentials"))
        self.patch(db, "connect", side_effect=AssertionError("no DB writes"))
        for module in (paperai, translate, classify):
            self.patch(module, "dump_bad", return_value=None)
        self.rows = [{"id": ch * 16, "title": title, "abstract": "", "journal_name": "J"}
                     for ch, title in zip("abcde", ["4.1 billion years", "Robotics",
                                                    "Haptics", "IMU", "Camera"])]

    def patch(self, module, name, **kwargs):
        return self.stack.enter_context(patch.object(module, name, **kwargs))

    def test_news_title_checks_save_correct_rows_only_and_no_extra_calls(self):
        rows = self.patch(db, "untranslated", return_value=self.rows[:2])
        save = self.patch(db, "set_title_zh")
        complete = self.patch(translate, "complete", return_value=reply([
            {"id": "a" * 12, "zh": "4.1亿年"}, {"id": "b" * 12, "zh": "机器人学"},
            {"id": "b" * 12, "zh": "重复条目"}], stop="length"))
        self.assertEqual(translate.translate(), 1)
        rows.assert_called_once_with(WINDOW_HOURS)
        save.assert_called_once_with("b" * 16, "机器人学")
        complete.assert_called_once()
        fields = complete.call_args.kwargs["schema"]["properties"]["items"]["items"]
        self.assertEqual(fields["required"], ["id", "zh"])
        self.assertFalse(fields["additionalProperties"])

    def test_no_immediate_retry_for_rejected_or_filtered_translation(self):
        self.patch(db, "untranslated", return_value=self.rows[:1])
        save = self.patch(db, "set_title_zh")
        for status, zh in [("stop", "4.1亿年"), ("safety", "41亿年")]:
            with self.subTest(status=status), patch.object(translate, "complete",
                    return_value=reply([{"id": "a" * 12, "zh": zh}], stop=status)) as complete:
                self.assertEqual(translate.translate(), 0)
                complete.assert_called_once()
        save.assert_not_called()

    def test_paper_title_checks_save_correct_rows_only(self):
        self.patch(db, "papers_untranslated_count", side_effect=[2, 1])
        self.patch(db, "papers_untranslated", return_value=self.rows[:2])
        save = self.patch(db, "set_paper_title_zh")
        self.patch(paperai, "complete", return_value=reply([
            {"id": "a" * 12, "zh": "4.1亿年"}, {"id": "b" * 12, "zh": "机器人学"}]))
        self.assertEqual(paperai.translate_papers(), 1)
        save.assert_called_once_with("b" * 16, "机器人学")

    def test_picks_require_complete_response_and_only_use_evidenced_numbers(self):
        self.patch(db, "pick_candidates", return_value=self.rows)
        save = self.patch(db, "save_picks")
        picks = [{"id": p["id"][:12], "reason": "简述研究方法"} for p in self.rows]
        picks[0]["reason"] = "形成于4.1亿年前"
        complete = self.patch(paperai, "complete")
        truncated = reply(picks, "picks")
        truncated.text = truncated.text[:-2]
        for response in [truncated, reply(picks, "picks", "length"),
                         reply(picks, "picks", "safety"), reply(picks[:4], "picks"),
                         reply(picks[:4] + picks[:1], "picks"),
                         reply(picks[:4] + [{"id": "unknown", "reason": "摘要"}], "picks")]:
            complete.return_value = response
            self.assertEqual(paperai.pick("sci", force=True), 0)
        save.assert_not_called()
        complete.return_value = reply(picks, "picks")
        self.assertEqual(paperai.pick("sci", force=True), 5)
        self.assertNotIn("4.1亿", save.call_args.args[1][0]["reason"])

    def test_first_pass_omission_does_not_spend_second_call_or_fetch(self):
        self.patch(db, "init")
        rows = self.patch(classify, "_unclassified", return_value=self.rows[:2])
        complete = self.patch(classify, "complete", return_value=reply(
            [{"id": "b" * 12, "categories": ["科技"], "uncertain": False}], "assignments"))
        save = self.patch(classify, "_save", return_value=1)
        extract = self.patch(classify.extract, "backfill_excerpt")
        self.assertEqual(classify.classify(), 1)
        rows.assert_called_once_with(WINDOW_HOURS)
        save.assert_called_once_with("b" * 16, ["科技"])
        extract.assert_not_called()
        complete.assert_called_once()
        props = complete.call_args.kwargs["schema"]["properties"]["assignments"]["items"]["properties"]
        self.assertEqual(props["categories"]["items"]["enum"], CATEGORIES)

    def test_english_summary_lines_must_match_original_evidence_order(self):
        row = dict(region="world", category="科技", ai_text="· 41亿年\n· 新进展",
                   date="2026-11-01", generated_at="time")
        self.patch(db, "summaries_without_en", return_value=[row])
        save = self.patch(db, "set_summary_en")
        complete = self.patch(english, "complete")
        for text in ["- Missing line", "- 0.41 billion years\n- Progress"]:
            complete.return_value = reply([{"id": "world|科技", "en": text}])
            self.assertEqual(english.summaries(), 0)
        save.assert_not_called()
        valid = "- 4.1 billion years\n- New progress"
        complete.return_value = reply([{"id": "world|科技", "en": valid}])
        self.assertEqual(english.summaries(), 1)
        save.assert_called_once_with("world", "科技", valid, row["date"], "time")


if __name__ == "__main__":
    unittest.main()
