"""Classification failures must remain retryable without changing successful labels."""
from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from newsagg import ai, classify, db
from newsagg.models import CATEGORIES, DDL, FALLBACK_CATEGORY


class ClassificationRetryTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(DDL)
        self.addCleanup(self.conn.close)
        self.patch(db, "connect", return_value=self.conn)
        self.patch(ai, "load_env", side_effect=AssertionError("Must not read .env"))
        self.patch(classify, "dump_bad", return_value=None)
        self.extract = self.patch(
            classify.extract, "backfill_excerpt", side_effect=lambda row: row["excerpt"]
        )
        self.article_ids = ["a" * 40, "b" * 40]
        now = db.utc_now()
        self.conn.executemany(
            """INSERT INTO articles
               (id, source, source_name, region, title, url, lang,
                published_at, excerpt, fetched_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (article_id, "source", "Source", "world", f"Headline {index}",
                 f"https://example.test/{index}", "en", now, "Stored excerpt", now)
                for index, article_id in enumerate(self.article_ids)
            ],
        )
        self.conn.commit()

    def patch(self, target, attribute, **kwargs):
        patcher = patch.object(target, attribute, **kwargs)
        mocked = patcher.start()
        self.addCleanup(patcher.stop)
        return mocked

    @staticmethod
    def response(assignments):
        return SimpleNamespace(text=json.dumps({"assignments": assignments}))

    def uncertain_response(self, article_ids=None):
        return self.response([
            {"id": article_id[:12], "categories": [], "uncertain": True}
            for article_id in (self.article_ids if article_ids is None else article_ids)
        ])

    def run_classification(self, responses):
        output = io.StringIO()
        with patch.object(classify, "complete", side_effect=responses) as complete:
            with contextlib.redirect_stdout(output):
                count = classify.classify()
        return count, complete, output.getvalue()

    def labels(self):
        return [tuple(row) for row in self.conn.execute(
            "SELECT article_id, category FROM article_categories ORDER BY article_id, category"
        )]

    def pending_ids(self):
        return {row["id"] for row in classify._unclassified()}

    def test_partial_second_stage_response_is_retried_next_run(self):
        answered, omitted = self.article_ids
        count, complete, output = self.run_classification([
            self.uncertain_response(),
            self.response([{"id": answered[:12], "categories": [CATEGORIES[0]]}]),
        ])
        self.assertEqual(count, 1)
        self.assertEqual(complete.call_count, 2)
        self.assertEqual(self.labels(), [(answered, CATEGORIES[0])])
        self.assertEqual(self.pending_ids(), {omitted})
        self.assertIn("1/2 篇", output)
        self.assertIn("漏答或 ID 未匹配", output)
        self.assertNotIn("JSON 解析失败", output)

        count, complete, _ = self.run_classification([
            self.response([{"id": omitted[:12], "categories": [CATEGORIES[1]]}]),
        ])
        self.assertEqual(count, 1)
        self.assertEqual(complete.call_count, 1)
        self.assertNotIn(answered[:12], complete.call_args.args[2])
        self.assertEqual(self.labels(), [(answered, CATEGORIES[0]), (omitted, CATEGORIES[1])])
        self.assertEqual(self.pending_ids(), set())

    def test_explicit_answers_without_valid_categories_use_fallback(self):
        first, second = self.article_ids
        count, _, _ = self.run_classification([
            self.uncertain_response(),
            self.response([
                {"id": first[:12], "categories": []},
                {"id": second[:12], "categories": ["not-an-allowed-category"]},
            ]),
        ])
        self.assertEqual(count, 2)
        self.assertEqual(self.labels(), [(first, FALLBACK_CATEGORY), (second, FALLBACK_CATEGORY)])
        self.assertEqual(self.pending_ids(), set())

    def test_unmatched_response_ids_do_not_assign_fallback(self):
        count, _, output = self.run_classification([
            self.uncertain_response(),
            self.response([{"id": "unknown-id", "categories": [CATEGORIES[0]]}]),
        ])
        self.assertEqual(count, 0)
        self.assertEqual(self.labels(), [])
        self.assertEqual(self.pending_ids(), set(self.article_ids))
        self.assertIn("0/2 篇", output)

    def test_failed_or_unparseable_second_stage_leaves_every_article_pending(self):
        for failure in (
            RuntimeError("Simulated provider failure"),
            SimpleNamespace(text="not JSON"),
            self.response([]),
        ):
            with self.subTest(failure=failure):
                count, _, _ = self.run_classification([self.uncertain_response(), failure])
                self.assertEqual(count, 0)
                self.assertEqual(self.labels(), [])
                self.assertEqual(self.pending_ids(), set(self.article_ids))

    def test_first_stage_failure_does_not_write_labels_or_fetch_excerpts(self):
        count, complete, _ = self.run_classification([RuntimeError("Simulated provider failure")])
        self.assertEqual(count, 0)
        self.assertEqual(complete.call_count, 1)
        self.extract.assert_not_called()
        self.assertEqual(self.labels(), [])
        self.assertEqual(self.pending_ids(), set(self.article_ids))

    def test_existing_success_is_preserved_when_another_article_is_omitted(self):
        existing, pending = self.article_ids
        self.conn.execute(
            "INSERT INTO article_categories(article_id, category) VALUES (?, ?)",
            (existing, CATEGORIES[0]),
        )
        self.conn.commit()
        count, complete, _ = self.run_classification([
            self.uncertain_response([pending]),
            self.response([{"id": existing[:12], "categories": [CATEGORIES[1]]}]),
        ])
        self.assertEqual(count, 0)
        self.assertEqual(self.labels(), [(existing, CATEGORIES[0])])
        self.assertEqual(self.pending_ids(), {pending})
        for call in complete.call_args_list:
            self.assertNotIn(existing[:12], call.args[2])


if __name__ == "__main__":
    unittest.main()
