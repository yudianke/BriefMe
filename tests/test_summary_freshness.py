"""A category brief must notice articles classified after its previous input snapshot."""
from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from newsagg import classify, db, manual, summarize


class SummaryFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.base = datetime(2026, 9, 5, 12, tzinfo=timezone.utc)
        self.now = self.base
        self.patch(db, "connect", return_value=self.conn)
        self.patch(db, "utc_now", side_effect=lambda: self.now.isoformat())
        self.patch(db, "today_key", return_value="2026-09-05")
        self.patch(db, "window_cutoff", side_effect=lambda hours=48:
                   (self.now - timedelta(hours=hours)).isoformat())
        db.init()

    def patch(self, target, name, **kwargs):
        patcher = patch.object(target, name, **kwargs)
        mocked = patcher.start()
        self.addCleanup(patcher.stop)
        return mocked

    def add_article(self, index, age=2):
        article_id = f"{index:012x}" + "0" * 28
        then = (self.base - timedelta(hours=age)).isoformat()
        self.conn.execute(
            """INSERT INTO articles
               (id,source,source_name,region,title,url,lang,published_at,fetched_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (article_id, "test", "Test", "world", f"Article {index}",
             f"https://example.test/{index}", "en", then, then),
        )
        return article_id

    def save_brief(self, category="科技", text="· Existing verified brief."):
        self.conn.execute(
            """INSERT OR REPLACE INTO summaries
               (region,category,date,ai_text,generated_at) VALUES(?,?,?,?,?)""",
            ("world", category, db.today_key(), text, db.utc_now()),
        )

    def test_late_classification_triggers_refresh_and_success_clears_pending(self):
        first, late = self.add_article(1), self.add_article(2)
        classify._save(first, ["科技"])
        self.now += timedelta(minutes=1)
        self.save_brief()
        self.now += timedelta(minutes=1)
        classify._save(late, ["科技"])
        self.assertEqual(db.summaries_todo(), [("world", "科技")])

        self.now += timedelta(minutes=1)
        answer = SimpleNamespace(text="· Refreshed brief based on both articles.",
                                 finish_reason="stop")
        with patch.object(summarize, "complete", return_value=answer) as complete:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(summarize.summarize(), 1)
        prompt = complete.call_args.args[2]
        self.assertIn("Article 1", prompt)
        self.assertIn("Article 2", prompt)
        self.assertEqual(db.summaries_todo(), [])

    def test_retrying_an_existing_label_does_not_change_its_timestamp(self):
        article_id = self.add_article(1)
        classify._save(article_id, ["科技"])
        original = self.conn.execute("SELECT classified_at FROM article_categories").fetchone()[0]
        self.now += timedelta(minutes=1)
        self.save_brief()
        self.now += timedelta(minutes=1)
        classify._save(article_id, ["科技"])
        self.assertEqual(self.conn.execute(
            "SELECT classified_at FROM article_categories").fetchone()[0], original)
        self.assertEqual(db.summaries_todo(), [])

    def test_existing_five_percent_threshold_still_applies(self):
        for index in range(100):
            classify._save(self.add_article(index), ["科技"])
        self.now += timedelta(minutes=1)
        self.save_brief()
        self.now += timedelta(minutes=1)
        for index in range(100, 104):
            classify._save(self.add_article(index), ["科技"])
        self.assertEqual(db.summaries_todo(), [])
        for index in range(104, 106):
            classify._save(self.add_article(index), ["科技"])
        self.assertEqual(db.summaries_todo(), [("world", "科技")])

    def test_only_the_category_receiving_new_members_is_invalidated(self):
        first, late = self.add_article(1), self.add_article(2)
        classify._save(first, ["科技", "经济"])
        self.now += timedelta(minutes=1)
        self.save_brief("科技")
        self.save_brief("经济")
        self.now += timedelta(minutes=1)
        classify._save(late, ["科技"])
        self.assertEqual(db.summaries_todo(), [("world", "科技")])

    def test_classifying_an_expired_article_does_not_invalidate_current_brief(self):
        classify._save(self.add_article(1), ["科技"])
        self.now += timedelta(minutes=1)
        self.save_brief()
        self.now += timedelta(minutes=1)
        classify._save(self.add_article(2, age=72), ["科技"])
        self.assertEqual(db.summaries_todo(), [])

    def test_legacy_schema_migrates_once_and_preserves_cached_text(self):
        self.conn.execute("DROP TABLE article_categories")
        self.conn.execute("""CREATE TABLE article_categories(
            article_id TEXT NOT NULL, category TEXT NOT NULL,
            PRIMARY KEY(article_id,category))""")
        self.conn.execute("INSERT INTO article_categories VALUES(?,?)",
                          (self.add_article(1), "科技"))
        self.save_brief()
        self.now += timedelta(minutes=1)
        self.assertEqual(db.summaries_todo(), [("world", "科技")])
        migrated_at = self.conn.execute(
            "SELECT classified_at FROM article_categories").fetchone()[0]
        self.assertEqual(self.conn.execute("SELECT ai_text FROM summaries").fetchone()[0],
                         "· Existing verified brief.")
        self.now += timedelta(minutes=1)
        self.save_brief(text="· Updated after migration.")
        self.now += timedelta(minutes=1)
        self.assertEqual(db.summaries_todo(), [])
        self.assertEqual(self.conn.execute(
            "SELECT classified_at FROM article_categories").fetchone()[0], migrated_at)

    def test_manual_same_batch_classification_keeps_brief_pending(self):
        first, late = self.add_article(1), self.add_article(2)
        classify._save(first, ["科技"])
        self.now += timedelta(minutes=1)
        self.save_brief()
        self.now += timedelta(minutes=1)
        payload = {
            "classifications": [{"id": late[:12], "categories": ["科技"]}],
            "summaries": [{"region": "world", "category": "科技",
                           "text": "· Brief written before the new classification."}],
        }

        def tick():
            self.now += timedelta(seconds=1)
            return self.now.isoformat()

        with tempfile.TemporaryDirectory(prefix="briefme-summary-test-") as directory:
            result = Path(directory) / "results.json"
            result.write_text(json.dumps(payload), encoding="utf-8")
            with patch.object(db, "utc_now", side_effect=tick):
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    manual.load(str(result))
        self.assertIn("1 个分类", output.getvalue())
        self.assertEqual(db.summaries_todo(), [("world", "科技")])

    def test_standalone_summary_migrates_before_recording_its_input_time(self):
        article_id = self.add_article(1)
        answer = SimpleNamespace(text="· Complete migrated brief.", finish_reason="stop")

        def tick():
            self.now += timedelta(seconds=1)
            return self.now.isoformat()

        for force in (False, True):
            with self.subTest(force=force):
                self.conn.execute("DROP TABLE article_categories")
                self.conn.execute("""CREATE TABLE article_categories(
                    article_id TEXT NOT NULL, category TEXT NOT NULL,
                    PRIMARY KEY(article_id,category))""")
                self.conn.execute("INSERT INTO article_categories VALUES(?,?)",
                                  (article_id, "科技"))
                with patch.object(db, "utc_now", side_effect=tick):
                    with patch.object(summarize, "complete", return_value=answer):
                        with contextlib.redirect_stdout(io.StringIO()):
                            self.assertEqual(summarize.summarize(force=force), 1)
                self.assertEqual(db.summaries_todo(), [])

    def test_empty_database_has_no_summary_work(self):
        self.assertEqual(db.summaries_todo(), [])


if __name__ == "__main__":
    unittest.main()
