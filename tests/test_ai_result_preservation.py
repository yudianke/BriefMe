"""AI 结果必须完整才替换旧版本；使用真实模块和内存 SQLite，不访问 API。"""
from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from newsagg import db, events, summarize
from newsagg.ai import Result
from newsagg.models import CATEGORIES


def response(text: str, finish_reason: str | None = "stop") -> Result:
    return Result(text=text, provider="test", model="test", finish_reason=finish_reason)


class MemoryDatabaseTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(db, "connect", return_value=self.conn))
        self.stack.enter_context(redirect_stdout(io.StringIO()))
        self.now = datetime.now(timezone.utc)
        self.stack.enter_context(patch.object(db, "today_key", return_value=self.now.date().isoformat()))
        self.stack.enter_context(patch.object(db, "utc_now", return_value=self.now.isoformat()))
        db.init()

    def add_articles(self, count: int) -> list[str]:
        ids = []
        for i in range(count):
            aid = hashlib.sha1(f"test-article-{i}".encode()).hexdigest()
            ids.append(aid)
            self.conn.execute(
                """INSERT INTO articles
                   (id, source, source_name, region, title, url, lang, published_at, fetched_at)
                   VALUES (?, ?, ?, 'china', ?, ?, 'zh', ?, ?)""",
                (aid, f"source-{i}", f"来源{i}", f"报道{i}", f"https://example.test/{i}",
                 (self.now - timedelta(hours=1, seconds=i)).isoformat(), self.now.isoformat()),
            )
        self.conn.commit()
        return ids

    def snapshot(self, table: str) -> list[tuple]:
        return [tuple(r) for r in self.conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2")]


class TopFivePreservationTests(MemoryDatabaseTest):
    def setUp(self):
        super().setUp()
        self.ids = self.add_articles(6)
        db.save_events("china", [
            {"id": f"old-{i}", "title": f"旧事件{i}", "summary": f"旧纪要{i}",
             "article_ids": [aid]}
            for i, aid in enumerate(self.ids[:5])
        ])
        self.before = (self.snapshot("events"), self.snapshot("event_articles"))
        # 失败留档同样隔离，测试不能往真实 data/badjson 写入。
        self.stack.enter_context(patch.object(events, "dump_bad", return_value=""))

    def items(self, count: int = 5) -> list[dict]:
        return [{"title": f"新事件{i}", "summary": f"新纪要{i}", "ids": [aid[:12]]}
                for i, aid in enumerate(self.ids[:count])]

    def encoded(self, items: list) -> str:
        return json.dumps({"events": items}, ensure_ascii=False)

    def assert_old_unchanged(self):
        self.assertEqual(self.before, (self.snapshot("events"), self.snapshot("event_articles")))

    def test_incomplete_replies_preserve_old_five_after_retry(self):
        full = self.encoded(self.items())
        cases = {
            "empty": response(""),
            "too_few": response(self.encoded(self.items(2))),
            "length_even_with_five_parseable_items": response(full, "length"),
            "anthropic_max_tokens": response(full, "max_tokens"),
            # parse_items_detail 会把自动补括号后的结果也标作 json。
            "auto_repaired_five_without_finish_reason": response(full[:-2], None),
            "salvaged_objects": response(
                '{"events":[' + ', BROKEN, '.join(json.dumps(e) for e in self.items()) + ']}'
            ),
        }
        for label, result in cases.items():
            with self.subTest(label=label), patch.object(events, "complete", return_value=result) as complete:
                self.assertEqual(events.build("china"), 0)
                self.assertEqual([c.kwargs["max_tokens"] for c in complete.call_args_list],
                                 [events.MAX_TOK, events.MAX_TOK_RETRY])
                self.assert_old_unchanged()

    def test_invalid_members_never_save_a_partial_list(self):
        mutations = {
            "unknown_id": {"ids": ["not-a-candidate"]},
            "mixed_known_and_unknown_ids": {"ids": [self.ids[4][:12], "unknown"]},
            "missing_ids": {"ids": []},
            "ids_not_a_list": {"ids": self.ids[4][:12]},
            "cross_event_duplicate": {"ids": [self.ids[0][:12]]},
            "empty_title": {"title": "  "},
            "non_string_title": {"title": 12},
            "empty_summary": {"summary": ""},
            "duplicate_title": {"title": "新事件0"},
        }
        for label, mutation in mutations.items():
            payload = self.items()
            payload[-1].update(mutation)
            with self.subTest(label=label), patch.object(
                events, "complete", return_value=response(self.encoded(payload))
            ):
                self.assertEqual(events.build("china"), 0)
                self.assert_old_unchanged()

    def test_non_object_event_preserves_old_list(self):
        payload = self.items()
        payload[-1] = "unexpected string"
        with patch.object(events, "complete", return_value=response(self.encoded(payload))):
            self.assertEqual(events.build("china"), 0)
        self.assert_old_unchanged()

    def test_retry_saves_only_the_complete_replacement(self):
        with patch.object(events, "complete", side_effect=[
            response(self.encoded(self.items(2))), response(self.encoded(self.items()))
        ]) as complete:
            self.assertEqual(events.build("china"), 5)
        self.assertEqual(complete.call_count, 2)
        self.assertEqual([r["title"] for r in self.conn.execute("SELECT title FROM events ORDER BY rank")],
                         [f"新事件{i}" for i in range(5)])
        self.assertEqual(len(self.snapshot("event_articles")), 5)

    def test_complete_fenced_reply_saves_without_retry(self):
        text = "```json\n" + self.encoded(self.items()) + "\n```"
        with patch.object(events, "complete", return_value=response(text)) as complete:
            self.assertEqual(events.build("china"), 5)
        complete.assert_called_once()

    def test_fewer_candidates_allow_a_smaller_complete_list(self):
        self.conn.executemany("DELETE FROM articles WHERE id=?", [(aid,) for aid in self.ids[3:]])
        with patch.object(events, "complete", return_value=response(self.encoded(self.items(3)))) as complete:
            self.assertEqual(events.build("china"), 3)
        complete.assert_called_once()
        self.assertEqual(len(self.snapshot("events")), 3)

    def test_all_candidates_can_be_merged_into_fewer_events(self):
        payload = self.items(2)
        payload[0]["ids"] = [aid[:12] for aid in self.ids[:3]]
        payload[1]["ids"] = [aid[:12] for aid in self.ids[3:]]
        with patch.object(events, "complete", return_value=response(self.encoded(payload))) as complete:
            self.assertEqual(events.build("china"), 2)
        complete.assert_called_once()
        self.assertEqual(len(self.snapshot("event_articles")), 6)

    def test_retry_provider_failure_preserves_old_list(self):
        with patch.object(events, "complete", side_effect=[
            response(self.encoded(self.items(2))), RuntimeError("provider unavailable")
        ]):
            self.assertEqual(events.build("china"), 0)
        self.assert_old_unchanged()


class SummaryPreservationTests(MemoryDatabaseTest):
    def setUp(self):
        super().setUp()
        self.aid = self.add_articles(1)[0]
        self.category = CATEGORIES[0]
        self.conn.execute("INSERT INTO article_categories(article_id, category) VALUES (?, ?)",
                          (self.aid, self.category))
        self.conn.execute(
            """INSERT INTO summaries(region, category, date, ai_text, ai_text_en, generated_at)
               VALUES ('china', ?, ?, '旧的完整纪要', 'Existing complete brief', ?)""",
            (self.category, db.today_key(), (self.now - timedelta(hours=2)).isoformat()),
        )
        self.conn.commit()
        self.before = self.snapshot("summaries")

    def test_empty_and_truncated_summaries_preserve_text_translation_and_time(self):
        cases = [response(""), response(" \n\t"), response("· 只写了半句", "length"),
                 response("· 看似完整但服务标记截断。", "max_tokens")]
        for result in cases:
            with self.subTest(text=result.text, finish=result.finish_reason), patch.object(
                summarize, "complete", return_value=result
            ):
                self.assertEqual(summarize.summarize(force=True), 0)
                self.assertEqual(self.snapshot("summaries"), self.before)

    def test_complete_summary_replaces_old_text_and_is_counted(self):
        with patch.object(summarize, "complete", return_value=response("  · 新的完整纪要。\n")):
            self.assertEqual(summarize.summarize(force=True), 1)
        row = self.conn.execute("SELECT * FROM summaries").fetchone()
        self.assertEqual(row["ai_text"], "· 新的完整纪要。")
        self.assertEqual(row["generated_at"], db.utc_now())
        self.assertEqual(row["ai_text_en"], "")

    def test_invalid_category_does_not_block_a_later_valid_summary(self):
        self.conn.execute("INSERT INTO article_categories(article_id, category) VALUES (?, ?)",
                          (self.aid, CATEGORIES[1]))
        with patch.object(summarize, "complete", side_effect=[response(" "), response("· 第二类的完整纪要。")]):
            self.assertEqual(summarize.summarize(force=True), 1)
        row = self.conn.execute("SELECT ai_text FROM summaries WHERE category=?", (self.category,)).fetchone()
        self.assertEqual(row["ai_text"], "旧的完整纪要")
        self.assertEqual(len(self.snapshot("summaries")), 2)


if __name__ == "__main__":
    unittest.main()
