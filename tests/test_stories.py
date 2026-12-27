"""The event reader is local, historical and explicit about inferred matches."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from newsagg import ai, stories
from newsagg.models import DDL


def at(day):
    return f"2026-06-{day:02d}T07:00:00+00:00"


class StoryTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.conn.executescript(DDL)

    def event(self, day=15):
        self.conn.execute(
            """INSERT INTO events(id,region,date,rank,title,summary,generated_at)
               VALUES (?, 'china', ?, 1, '西班牙高铁事故后交通大臣辞职', '', ?)""",
            (str(day), at(day)[:10], at(day)))
        self.conn.execute("INSERT INTO event_articles VALUES (?, 'first')", (str(day),))

    def article(self, aid, day=14, zh="西班牙交通大臣在高铁事故后辞职", *,
                title="Spain minister resigns after rail crash", url=None):
        self.conn.execute(
            """INSERT INTO articles(id,source,source_name,region,title,title_zh,url,lang,
                                    published_at,fetched_at)
               VALUES (?,'source','Sample','world',?,?,?,'en',?,?)""",
            (aid, title, zh, url or "https://example.test/" + aid, at(day), at(day)))

    def test_cross_language_related_never_merged_into_original_list(self):
        self.event()
        self.article("first", title="Direct source", zh="")
        self.article("second")
        self.article("unrelated", zh="西班牙交通部门宣布新的地铁票价")
        self.article("future", day=17)
        self.article("old", day=7)
        self.article("bad", url="javascript:alert(1)")
        self.article("auth", url="https://demo:private@example.test/")
        data = stories.build_data(self.conn, at(16))
        self.assertEqual(set(data["articles"]), {"first", "second"})
        story, = data["stories"]
        self.assertEqual(story["linked"], ["first"])
        self.assertEqual(story["related"], ["second"])
        self.assertIsNone(story["previous"])
        self.assertEqual(story["coverage"], "unknown")
        self.assertFalse(story["archived"])

    def test_saved_edition_gap_and_first_seen_times(self):
        self.event(12)
        self.event(15)
        self.article("first", day=11)
        self.article("second", day=14)
        for day in (10, 15):
            self.conn.execute(
                """INSERT INTO fetch_runs(kind,source_id,source_name,started_at,finished_at,
                                            status,window_count)
                   VALUES ('news','source','Sample',?,?,'success',2)""", (at(day), at(day)))
        current, older = stories.build_data(self.conn, at(16))["stories"]
        self.assertEqual(current["coverage"], "gap")
        self.assertEqual(current["previous"], at(12))
        self.assertEqual(current["priorId"], older["id"])
        self.assertTrue(older["archived"])
        self.assertFalse(older["latest"])
        self.assertTrue(stories.build_data(self.conn, at(21))["stories"][0]["archived"])

    def test_data_script_is_standalone_and_does_not_mutate_records(self):
        self.assertEqual(stories.build_data(self.conn, at(15))["stories"], [])
        self.event()
        self.article("first", title="Growth of 4.1 billion </script>", zh="增长4.1亿")
        with tempfile.TemporaryDirectory() as tmp, patch.object(stories.db, "connect",
                                                               return_value=self.conn):
            before = self.conn.total_changes
            stories.render_data(Path(tmp), at(16))
            text = (Path(tmp) / "stories-data.js").read_text("utf-8")
            self.assertEqual(self.conn.total_changes, before)
        self.assertNotIn("</script>", text)
        data = json.loads(text.strip().removeprefix("window.BriefStories=").removesuffix(";"))
        self.assertEqual(data["articles"]["first"]["title_zh"], "")
        self.assertTrue(data["articles"]["first"]["title"].endswith("</script>"))

    def compare_fixture(self):
        self.event()
        self.article("first", title="西班牙交通大臣在高铁事故后辞职")
        self.conn.execute("UPDATE articles SET source='cn',region='china' WHERE id='first'")
        self.article("second")
        self.enterContext(patch.object(stories.db, "connect", return_value=self.conn))
        self.enterContext(patch.object(stories.db, "utc_now", return_value=at(16)))
        self.enterContext(patch.object(ai, "load_env", side_effect=AssertionError("No credentials")))
        return dict(id="E1", kind="shared", left="E1C1", right="E1W1",
                    left_quote="西班牙交通大臣在高铁事故后辞职",
                    right_quote="Spain minister resigns after rail crash")

    def test_optional_gemini_uses_one_request_and_only_matching_cache(self):
        pair = self.compare_fixture()
        response = ai.Result(json.dumps({"items": [pair]}), "gemini", "demo")
        with patch.object(ai, "complete", return_value=response) as complete:
            self.assertEqual(stories.compare(), 1)
            self.assertEqual(stories.compare(), 0)
            complete.assert_called_once()
            self.assertEqual(complete.call_args.kwargs["attempts"], 1)
            self.assertEqual(complete.call_args.kwargs["provider"], "gemini")
            self.assertTrue(complete.call_args.kwargs["schema"])
            self.assertNotIn("https://", complete.call_args.args[2])
            story = stories.build_data(self.conn, at(16))["stories"][0]
            self.assertEqual(story["comparison"]["right"], "second")
            self.conn.execute("UPDATE articles SET excerpt='revised' WHERE id='first'")
            self.assertNotIn("comparison", stories.build_data(self.conn, at(16))["stories"][0])

    def test_optional_gemini_rejects_cross_group_unquoted_or_misattributed_claims(self):
        pair = self.compare_fixture()
        for edit in ({"right": "E2W1"}, {"right": "E1C1"}, {"kind": "bias"},
                     {"left_quote": "西班牙交通大臣在98起高铁事故后辞职"}):
            with self.subTest(edit=edit):
                response = ai.Result(json.dumps({"items": [{**pair, **edit}]}), "gemini", "demo")
                with patch.object(ai, "complete", return_value=response):
                    self.assertEqual(stories.compare(), 0)
        with patch.object(ai, "complete", side_effect=RuntimeError("Budget exhausted")):
            self.assertEqual(stories.compare(), 0)
        self.assertNotIn("comparison", stories.build_data(self.conn, at(16))["stories"][0])
        self.conn.execute("DELETE FROM articles WHERE region='world'")
        with patch.object(ai, "complete") as complete:
            self.assertEqual(stories.compare(), 0)
            complete.assert_not_called()

    def test_comparison_requires_intact_numbers_even_in_literal_quotes(self):
        sample = {"C1": {"aid": "a", "title": "有120人参加救援行动", "excerpt": ""},
                  "W1": {"aid": "b", "title": "20 people join the rescue", "excerpt": ""}}
        pair = dict(kind="shared", left="C1", right="W1", left_quote="有120人参加救援行动",
                    right_quote="20 people join the rescue")
        self.assertIsNone(stories._validated(pair, sample))
        pair["left_quote"] = "20人参加救援行动"
        self.assertIsNone(stories._validated(pair, sample))


if __name__ == "__main__":
    unittest.main()
