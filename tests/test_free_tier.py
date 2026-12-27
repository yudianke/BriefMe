"""No network and no real credentials. Test actual SDK request arguments and budgets."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime
import io
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import run
from newsagg import ai, db, meter, render, viewer
from newsagg.models import Article


def http_error(code, message):
    err = RuntimeError(message)
    err.status_code = code
    return err


class FreeTierTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.provider = stack.enter_context(patch.object(ai, '_client'))
        stack.enter_context(patch.object(ai, '_ENV', self.root/'no-env'))
        stack.enter_context(patch.object(ai, '_USAGE_LOG', self.root/'usage.json'))
        stack.enter_context(patch.object(ai, '_NO_JSON_MODE', set()))
        stack.enter_context(patch.object(ai, '_NO_SCHEMA', set()))
        stack.enter_context(patch.object(ai, '_DAILY_BLOCKED', {}))
        stack.enter_context(patch.object(ai, '_RL', {}))
        stack.enter_context(patch.object(ai, '_LAST_USAGE', {}))
        stack.enter_context(patch.object(db, 'DB_PATH', self.root/'test.db'))
        stack.enter_context(patch.object(render, 'OUT', self.root/'output'))
        stack.enter_context(patch.dict(os.environ, {
            'GEMINI_API_KEY':'test', 'OPENAI_API_KEY':'test',
            'AI_PROVIDERS':'openai,gemini'}, clear=True))
        stack.enter_context(redirect_stdout(io.StringIO()))
        stack.enter_context(redirect_stderr(io.StringIO()))
        db.init()
        self.create = self.provider.return_value.chat.completions.with_raw_response.create
        self.ok = MagicMock()
        self.ok.headers = {}
        self.ok.parse.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{}'), finish_reason='stop')],
            usage=SimpleNamespace(total_tokens=125, prompt_tokens=100, completion_tokens=25))
        self.create.return_value = self.ok

    def test_gemini_exclusive_by_default_even_if_another_key_is_listed_first(self):
        self.assertEqual(ai.available_providers(), ['gemini'])
        self.create.side_effect = http_error(500, 'unavailable')
        with self.assertRaises(RuntimeError):
            ai.complete('events','s','u')
        self.assertEqual(self.provider.call_count, 1)
        os.environ['BRIEFME_GEMINI_ONLY'] = '0'
        self.assertEqual(ai.available_providers(), ['openai', 'gemini'])
        os.environ['BRIEFME_GEMINI_ONLY'] = '1'
        del os.environ['GEMINI_API_KEY']
        self.assertEqual(ai.available_providers(), [])

    def test_fallback_charges_every_attempt_and_persists_usage(self):
        os.environ['BRIEFME_GEMINI_RPD'] = '2'
        os.environ['BRIEFME_GEMINI_USD_PER_MILLION'] = '0.3,2.5'
        self.create.side_effect = [http_error(400, 'response_format JSON schema unsupported'), self.ok]
        ai.complete('classify', 's', 'u', schema={'type':'object'})
        self.assertEqual([c.kwargs['response_format']['type'] for c in self.create.call_args_list],
                         ['json_schema', 'json_object'])
        ai._DAILY_BLOCKED.clear()
        with self.assertRaises(meter.BudgetReached):
            ai.complete('events', 's', 'u')
        self.assertEqual(self.create.call_count, 2)
        result = meter.stats()
        self.assertEqual(result['used'], 2)
        self.assertEqual(result['rows'][0]['tokens'], 125)
        self.assertAlmostEqual(result['costs'][0]['usd'], 0.0000925)

    def test_run_cap_also_includes_retries(self):
        self.create.side_effect = [http_error(400, 'response_format unsupported'), self.ok]
        with meter.run_budget(1), self.assertRaises(meter.BudgetReached) as stopped:
            ai.complete('classify', 's','u', json_out=True)
        self.assertIn('本轮', ai.limit_reason(stopped.exception))
        self.assertNotIn('当日', ai.limit_reason(stopped.exception))
        self.assertEqual(self.create.call_count, 1)
        ai.complete('classify','s','u')
        self.assertEqual(self.create.call_count, 2)

    def test_daily_429_stops_same_model_across_restarts(self):
        self.create.side_effect = http_error(429, 'GenerateRequestsPerDayPerProjectPerModel')
        with self.assertRaises(RuntimeError):
            ai.complete('translate','s','u')
        ai._DAILY_BLOCKED.clear()
        with self.assertRaises(meter.BudgetReached):
            ai.complete('events','s','u')
        self.assertEqual(self.create.call_count, 1)

    def test_per_minute_backoff_and_pacific_quota_clock(self):
        self.create.side_effect = [http_error(429, 'per minute. Please retry in 4.5s'), self.ok]
        with patch.object(ai.time,'sleep') as wait:
            ai.complete('translate','s','u')
            wait.assert_called_once_with(5.5)
        for month, reset in [('01','08'),('07','07')]:
            now = datetime.fromisoformat(f'2026-{month}-15T{reset}:00:00+00:00').timestamp()
            self.assertEqual(meter.quota_day('gemini',now-1),f'2026-{month}-14')
            self.assertEqual(meter.quota_day('gemini',now),f'2026-{month}-15')

    def test_explicit_minute_cap_waits_outside_transaction(self):
        os.environ['BRIEFME_GEMINI_RPM']='1'
        with patch.object(meter.time, 'time', side_effect=[1000, 1001, 1061]), \
                patch.object(meter.time, 'sleep') as pause:
            meter.reserve('gemini','m','events')
            meter.reserve('gemini','m','events')
        self.assertAlmostEqual(pause.call_args.args[0],59.1)

    def test_role_override_and_openai_parameter_names(self):
        os.environ.update(BRIEFME_GEMINI_ONLY='0', BRIEFME_OPENAI_EVENTS_MODEL='gpt-6.2-sol')
        ai.complete('events','s','u',max_tokens=325)
        params = self.create.call_args.kwargs
        self.assertEqual(params['model'],'gpt-6.2-sol')
        self.assertEqual(params['max_completion_tokens'],325)
        self.assertNotIn('temperature', params)
        self.assertNotIn('max_tokens', params)

    def test_quota_check_help_and_typos_never_fetch(self):
        with patch.object(run.fetch, 'run') as grab:
            ai.quota_report()
            for options in [['--help'],['--litt'],['--all','--cn-only'],['--max-requests','-1'],
                            ['--lite','--en'],['--preview','--all'],['--preview','--compare'],
                            ['--manual','--compare'],['--compare','--max-requests','0'],
                            ['--compare','--no-ai']]:
                with self.assertRaises(SystemExit):
                    run.main(options)
            self.provider.assert_not_called()
            grab.assert_not_called()

    def test_lite_and_zero_avoid_bulk_ai(self):
        with patch.object(run.fetch,'run',return_value=True), patch('newsagg.journals.fetch'), \
                patch('newsagg.events.build_all') as events, patch('newsagg.translate.translate') as translate, \
                patch('newsagg.paperai.pick_all') as picks, patch.object(render,'render'):
            run.main(['--lite','--no-open'])
            run.main(['--max-requests','0','--no-open'])
        events.assert_called_once()
        translate.assert_not_called()
        picks.assert_called_once()

    def test_lite_default_cap_and_gemini_lock_are_scoped_to_one_update(self):
        os.environ['BRIEFME_GEMINI_ONLY'] = '0'

        def exercise(*args):
            self.assertEqual(ai.available_providers(), ['gemini'])
            for _ in range(4):
                ai.complete('events', 's', 'u')
            with self.assertRaises(meter.BudgetReached):
                ai.complete('events', 's', 'u')

        with patch.object(run, 'run_pipeline', side_effect=exercise):
            run.main(['--lite'])
        self.assertEqual(self.create.call_count, 4)
        self.assertEqual(ai.available_providers(), ['openai', 'gemini'])
        del os.environ['GEMINI_API_KEY']
        with patch.object(run, 'run_pipeline') as pipeline:
            run.main(['--lite'])
            self.assertTrue(pipeline.call_args.args[1])  # fallback to local only

    def test_compare_is_explicit_and_unavailable_comparison_never_blocks_render(self):
        with patch.object(run.fetch,'run',return_value=True), patch('newsagg.journals.fetch'), \
                patch('newsagg.events.build_all'), patch('newsagg.paperai.pick_all') as picks, \
                patch('newsagg.stories.compare',side_effect=RuntimeError('offline')) as compare, \
                patch.object(render,'render') as draw:
            run.main(['--lite','--no-open'])
            run.main(['--max-requests','0','--no-open'])
            compare.assert_not_called()
            run.main(['--lite','--compare','--max-requests','5','--no-open'])
        compare.assert_called_once()
        self.assertEqual(picks.call_count, 2)
        self.assertEqual(draw.call_count, 3)

    def test_preview_isolated_mobile_has_no_archive_or_external_assets(self):
        date = '2026-01-10T13:00:00+00:00'
        db.upsert_articles([Article('bbc','BBC','world','Demo title','https://example.test/1','en',
                                    date,'Example',date)])
        before = db.DB_PATH.read_bytes()
        index = viewer.preview()
        self.assertEqual(db.DB_PATH.read_bytes(), before)
        self.assertFalse(render.OUT.exists())
        self.assertIn('Demo title', index.read_text('utf8'))
        mobile = viewer.mobile(index).read_text('utf8')
        self.assertNotIn('explore.html', mobile)
        self.assertNotIn('<script src=', mobile)
        self.assertNotIn('href="style.css"', mobile)
        self.provider.assert_not_called()


if __name__ == '__main__':
    unittest.main()
