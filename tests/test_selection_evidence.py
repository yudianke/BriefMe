"""Offline coverage, provenance, cache and manual-mode checks."""
import io
import json
import sqlite3
import tempfile
import unittest
from collections import Counter
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from newsagg import db, events, manual, selection, summarize
from newsagg.ai import Result


def report(i, *, age=0, source="wire", title=None):
    now = datetime(2026, 11, 4, tzinfo=timezone.utc)
    return dict(id=f"{i:012x}", source=source, title=title or f"Report {i}",
                title_zh="", excerpt="", published_at=(now - timedelta(hours=age)).isoformat())


class SelectionTests(unittest.TestCase):
    def test_newest_retained_and_four_periods_represented_with_fixed_budget(self):
        rows = [report(i, age=i / 10) for i in range(480)]
        picked = selection.select_candidates(rows, 90)
        self.assertEqual(picked[0], rows[0])
        self.assertEqual(len({r["id"] for r in picked}), 90)
        counts = Counter(int(r["id"], 16) // 120 for r in picked)
        self.assertEqual(counts, {0: 36, 1: 27, 2: 18, 3: 9})
        self.assertEqual(selection.select_candidates(rows[::-1], 90), picked)
        self.assertEqual(selection.select_candidates(rows, 0), [])

    def test_sparse_periods_and_multiple_languages(self):
        rows = [report(i, age=i / 10, title="Cargo ship stranded near port") for i in range(30)]
        rows[0]["title_zh"] = "货轮在港口附近搁浅"
        rows += [report(30, age=4, title="货轮在港口附近搁浅", source="other"),
                 report(31, age=5, title="Hospital opens new facility")]
        self.assertEqual(selection._clusters(rows)[-2:], [0, 31])
        self.assertEqual(selection.select_candidates(rows, 3), [rows[0], rows[30], rows[31]])

    def test_preview_budget_and_original_title(self):
        rows = [report(i) for i in range(90)]
        for row in rows:
            row.update(excerpt="正文" * 100, title_zh="不作为证据的机器翻译")
        evidence = selection.event_materials(rows)
        self.assertEqual(sum(len(s.split("｜")[1]) for s in evidence.values()), 1080)
        self.assertEqual(selection._clip("Value 4.1 billion", 10), "Value…")
        self.assertNotIn("机器翻译", str(evidence))

    def test_ranking_counts_only_distinct_direct_outlets(self):
        a = dict(article_ids=["a"])
        b = dict(article_ids=["b", "c", "d", "e"])
        outlets = {key: key for key in "abcde"}
        self.assertEqual(events.rank_events([a, b], outlets), [b, a])
        outlets["e"] = "b"
        self.assertEqual(events.rank_events([a, b], outlets), [a, b])


def answer(data, reason="stop"):
    return Result(text=json.dumps(data) if not isinstance(data, str) else data,
                  provider="mock", model="mock", finish_reason=reason)


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        stack.callback(self.conn.close)
        stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(patch.object(db, "connect", return_value=self.conn))
        stack.enter_context(patch.object(events, "dump_bad", return_value=""))
        db.init()
        self.article = "123456789012" + "a" * 28
        self.sid = self.article[:12]
        now = datetime.now(timezone.utc)
        published = (now - timedelta(hours=1)).isoformat()
        self.conn.execute(
            """INSERT INTO articles
               (id,source,source_name,region,title,title_zh,url,lang,excerpt,published_at,fetched_at)
               VALUES(?, 'wire', 'Wire', 'world', 'New contract', '译题', 'https://example.invalid',
                      'en','Contract worth $4.1 billion', ?, ?)""",
            (self.article, published, now.isoformat()))
        self.conn.execute("INSERT INTO article_categories(article_id,category) VALUES(?, '科技')",
                          (self.article,))
        self.valid = {"items": [{"text": "合同金额为41亿美元。", "ids": [self.sid, self.sid]}]}
        self.conn.commit()

    def evidence(self):
        return [tuple(r) for r in self.conn.execute(
            "SELECT line_no,article_id FROM summary_evidence ORDER BY 1,2")]

    def test_summary_and_links_replace_together_and_failed_batches_preserve_both(self):
        with patch.object(summarize, "complete", return_value=answer(self.valid)) as api:
            self.assertEqual(summarize.summarize(force=True), 1)
            self.assertIn("schema", api.call_args.kwargs)
            self.assertIn(self.sid, api.call_args.args[2])
        self.assertEqual(self.evidence(), [(0, self.article)])
        for invalid in [answer(self.valid, "content_filter"), answer(json.dumps(self.valid)[:-2]),
                        answer({"items": [{"text": "缺少引用"}]}),
                        answer({"items": [{"text": "错误来源", "ids": ["unknown"]}]}),
                        answer({"items": [{"text": "金额为4.1亿美元", "ids": [self.sid]}]})]:
            with patch.object(summarize, "complete", return_value=invalid):
                self.assertEqual(summarize.summarize(force=True), 0)
                self.assertEqual(self.evidence(), [(0, self.article)])
                self.assertEqual(self.conn.execute("SELECT ai_text FROM summaries").fetchone()[0],
                                 "· 合同金额为41亿美元。")
        with patch.object(summarize, "complete", return_value=answer("· 旧版纯文本。")):
            self.assertEqual(summarize.summarize(force=True), 1)
        self.assertEqual(self.evidence(), [])

    def test_model_change_invalidates_top_five_cache_and_blocked_reply_does_not_retry(self):
        data = {"events": [{"title": "新合同", "summary": "价值41亿美元", "ids": [self.sid]}]}
        with patch.object(events, "complete", return_value=answer(data)) as api:
            with patch.object(events, "model_signature", return_value="model-a"):
                self.assertEqual(events.build("world"), 1)
                self.assertEqual(events.build("world"), 0)
                self.assertIn("Contract worth", api.call_args.args[2])
                self.assertNotIn("译题", api.call_args.args[2])
            with patch.object(events, "model_signature", return_value="model-b"):
                self.assertEqual(events.build("world"), 1)
            api.return_value = answer(data, "safety")
            with patch.object(events, "model_signature", return_value="model-c"):
                self.assertEqual(events.build("world"), 0)
            self.assertEqual(api.call_count, 3)

    def test_manual_citations_must_match_exported_batch_and_category(self):
        with tempfile.TemporaryDirectory() as root, patch.object(manual, "MANUAL", Path(root)):
            manual.export(en=True)
            manifest = json.loads((Path(root) / "batch.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["event_ids"]["world"], [self.article])
            self.assertEqual(manifest["summary_ids"]["world"]["科技"], [self.article])
            result = Path(root) / "results.json"
            item = dict(region="world", category="科技", text="· 合同金额为41亿美元。",
                        ids=[[self.sid]])
            for category in ("科技", "经济"):
                item["category"] = category
                result.write_text(json.dumps(dict(batch_id=manifest["batch_id"], summaries=[item])),
                                  encoding="utf-8")
                if category == "科技":
                    manual.load(str(result))
                else:
                    with self.assertRaises(ValueError):
                        manual.load(str(result))
                self.assertEqual(self.evidence(), [(0, self.article)])
