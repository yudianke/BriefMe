"""Local lookup and one-shot optional Gemini, without credentials or network."""
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from newsagg import ai, ask, db


class AskTest(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.out = self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        root = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.object(db, "DB_PATH", Path(root) / "fixture.db"))
        self.load = self.stack.enter_context(patch.object(ai, "load_env",
                                           side_effect=AssertionError("no credentials")))
        self.call = self.stack.enter_context(patch.object(ai, "complete"))
        db.init()
        now = datetime.now(timezone.utc)
        with db.connect() as conn:
            for i, (age, title) in enumerate([(2, "Robot with 4.1 billion parameters"),
                                               (35, "Robot navigation"), (-2, "Future robot"),
                                               (1, "Unrelated private record")]):
                conn.execute("""INSERT INTO articles(id,source,source_name,region,title,url,
                                excerpt,lang,published_at,fetched_at)
                                VALUES(?, 'test', 'Test', 'world', ?, ?, ?, 'en', ?, ?)""",
                             (str(i), title, f"https://example.test/{i}", "x" * 350,
                              (now - timedelta(days=age)).isoformat(), now.isoformat()))
            conn.execute("""INSERT INTO papers(id,journal_id,journal_name,discipline,title,
                            doi,url,published_at,fetched_at) VALUES('a','j','Journal','robotics',
                            'Robot Visual Place Recognition','d','https://doi.org/d',?,?)""",
                         (now.isoformat(), now.isoformat()))

    def test_offline_lookup_matches_bilingual_keywords_and_uses_no_credentials(self):
        before = db.DB_PATH.read_bytes()
        self.assertEqual(ask.main(["最近有哪些视觉地点识别论文"]), 0)
        self.assertIn("https://doi.org/d", self.out.getvalue())
        self.assertIn("仅标题", self.out.getvalue())
        self.assertEqual(before, db.DB_PATH.read_bytes())
        self.load.assert_not_called()
        self.call.assert_not_called()

    def test_scope_date_type_and_limit(self):
        self.assertEqual(len(ask.search("机器人")), 3)
        self.assertEqual(len(ask.search("robot news")), 2)
        self.assertEqual(len(ask.search("最近一个月机器人新闻")), 1)
        self.assertEqual(len(ask.search("last 7 days robots", kind="news")), 1)
        self.assertEqual(len(ask.search("robot", limit=1)), 1)

    def test_supplements_match_archive_without_duplicating_journal_doi(self):
        from newsagg import research
        now = db.utc_now()
        with db.connect() as conn:
            conn.executescript(research.DDL)
        rows = [dict(id=key, source="dblp", journal_id="dblp_icra", journal_name="ICRA · DBLP",
                     discipline="robotics", title="VPR demo", doi=doi,
                     url=f"https://example.test/{key}", authors="Example Author",
                     abstract="", published_at="", publication_year=2026)
                for key, doi in [("entry", ""), ("duplicate", "D")]]
        research._save(rows, now)
        hits = ask.search("VPR 论文", days=7)
        self.assertEqual(len(hits), 2)
        self.assertTrue(any("首次收录日" in hit["outlet"] for hit in hits))
        self.assertEqual(ask.search("Author")[0]["url"], "https://example.test/entry")
        self.call.assert_not_called()

    def test_query_without_hits_or_database_never_calls_model(self):
        self.assertEqual(ask.main(["unmatched", "--ai"]), 0)
        with patch.object(db, "DB_PATH", db.DB_PATH.with_name("missing.db")):
            self.assertEqual(ask.main(["robot", "--ai"]), 0)
            self.assertFalse(db.DB_PATH.exists())
        self.call.assert_not_called()
        self.load.assert_not_called()

    @staticmethod
    def reply(text="该机器人模型包含41亿个参数。", ids=None, stop="stop"):
        item = {"ids": ["1"] if ids is None else ids, "text": text}
        return ai.Result(text=json.dumps({"items": [item]}), provider="gemini",
                         model="fixture", finish_reason=stop)

    def test_ai_only_uses_visible_hits_and_one_request_with_real_citations(self):
        self.call.return_value = self.reply()
        self.assertEqual(ask.main(["robot", "--kind", "news", "--limit", "1", "--ai"]), 0)
        self.call.assert_called_once()
        kw = self.call.call_args.kwargs
        self.assertEqual((kw["provider"], kw["attempts"]), ("gemini", 1))
        self.assertIn("schema", kw)
        payload = json.loads(self.call.call_args.args[2])
        self.assertEqual(list(payload["sources"]), ["1"])
        self.assertLessEqual(len(payload["sources"]["1"]["excerpt"]), 200)
        self.assertNotIn("https://", self.call.call_args.args[2])
        self.assertNotIn("private", self.call.call_args.args[2])
        self.assertIn("41亿个参数。 [1]", self.out.getvalue())
        self.assertIn("https://example.test/0", self.out.getvalue())

    def test_invalid_citations_scale_or_truncation_discard_synthesis(self):
        records = ask.search("robot", kind="news", limit=1)
        for result in [self.reply(ids=["8"]), self.reply(ids=[]), self.reply(ids=[True]),
                       self.reply(text="4.1亿个参数"), self.reply(text="看 https://example.test"),
                       self.reply(stop="length"), self.reply(stop="refusal")]:
            with self.subTest(result=result):
                self.call.return_value = result
                self.assertEqual(ask.summarize("robot", records), [])

    def test_quota_failure_still_prints_local_results(self):
        self.call.side_effect = RuntimeError("do not show this message")
        self.assertEqual(ask.main(["VPR", "--ai"]), 0)
        self.assertIn("https://doi.org/d", self.out.getvalue())
        self.assertNotIn("do not show", self.out.getvalue())
        self.call.assert_called_once()


if __name__ == "__main__":
    unittest.main()
