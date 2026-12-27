"""Offline integration checks for the historical index and file:// UI."""
from datetime import datetime
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup
from newsagg import db, explore, research, render
from newsagg.coverage import launch_browser
from newsagg.models import Article


STAMP = '2026-10-12T12:00:00+00:00'
OLDER = '2026-08-02T12:00:00+00:00'
RECENT = '2026-10-10T12:00:00+00:00'


class ExploreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.out = Path(temp.name)
        setting = patch.object(db, 'DB_PATH', self.out / 'test.db')
        setting.start()
        self.addCleanup(setting.stop)
        db.init()
        db.upsert_articles([
            Article('bbc', 'BBC', 'world', 'Robots </script> <i>old</i>', 'https://test.example/robot',
                    'en', OLDER, '机器人', RECENT),
            Article('bbc', 'BBC', 'world', 'Future item', 'https://test.example/future',
                    'en', '2026-11-01T00:00:00+00:00', '', RECENT),
            Article('bad', 'Invalid', 'world', 'Not a web link', 'file:///example',
                    'en', RECENT, '', RECENT),
        ])
        db.upsert_papers([dict(id='a', journal_id='tro', journal_name='TRO', discipline='robotics',
                               sci=True, title='Monocular SLAM', doi='10.test/abc', authors='A Researcher',
                               url='https://doi.org/10.test/abc', published_at=RECENT, fetched_at=RECENT,
                               abstract='A visual place recognition paper.')])

    def write(self):
        explore.render_explore(render._env(), self.out, STAMP)
        for name in ('style.css', 'i18n.js', 'localtime.js', 'reader.js'):
            shutil.copyfile(render.TEMPLATES / name, self.out / name)
        return self.out / 'explore.html'

    def test_index_includes_archive_but_excludes_future_and_private_urls(self):
        html = self.write()
        soup = BeautifulSoup(html.read_text('utf8'), 'html.parser')
        self.assertEqual(soup.select_one('header time')['data-utc'], STAMP)
        self.assertTrue(all(soup.find(id=k) for k in ('stories', 'updates', 'saved', 'stats')))
        manifest = json.loads(soup.select_one('#ex-manifest').string)
        self.assertEqual(sum(c['count'] for c in manifest['chunks']), 2)
        news = next(self.out.glob('explore-news-*.js'))
        text = news.read_text('utf8')
        self.assertIn('机器人', text)
        self.assertNotIn('</script>', text)
        self.assertNotIn('Future item', text)
        self.assertNotIn('file://', text)
        personal = self.out / 'explore-custom.js'
        personal.write_text('test', encoding='utf8')
        with db.connect() as conn:
            conn.execute("DELETE FROM articles WHERE source='bbc'")
        self.write()
        self.assertFalse(news.exists())
        self.assertTrue(personal.exists())

    def test_optional_conference_papers_deduplicate_by_doi_and_allow_missing_dates(self):
        with db.connect() as conn:
            conn.executescript(research.DDL)
            for index, doi in enumerate(('10.test/ABC', '', '')):
                conn.execute("""INSERT INTO research_papers
                    (id, source, journal_id, journal_name, discipline, title, title_zh, doi, url,
                     authors, abstract, published_at, fetched_at, publication_year)
                    VALUES (?, 'dblp','dblp_icra','ICRA','robotics',?,'',?,?,'','','',?,2026)""",
                    (str(index), f'Conference paper {index}', doi, f'https://example.test/{index}', RECENT))
        chunks = explore.write_archive(self.out, STAMP)
        self.assertEqual(sum(c['count'] for c in chunks if c['kind'] == 'paper'), 3)
        text = next(self.out.glob('explore-paper-*.js')).read_text('utf8')
        self.assertNotIn('Conference paper 0', text)
        self.assertIn('Monocular SLAM', text)

    def test_archive_radar_ask_and_local_history(self):
        from playwright.sync_api import sync_playwright, expect
        uri = self.write().as_uri()
        with sync_playwright() as pw:
            browser = launch_browser(pw)
            try:
                page = browser.new_page(viewport={'width': 390, 'height': 844})
                page.set_default_timeout(5000)
                remote, errors = [], []
                page.on('pageerror', lambda e: errors.append(str(e)))
                page.route('https://**', lambda route: (remote.append(route.request.url), route.abort()))
                last = int(datetime.fromisoformat('2026-10-08T00:00:00+00:00').timestamp() * 1000)
                page.add_init_script('localStorage.setItem("newsagg.visits.v1",JSON.stringify({at:%d}))' % last)
                page.goto(uri + '#updates')
                cards = page.locator('.ex-item')
                expect(cards).to_have_count(2)
                self.assertFalse(page.evaluate('document.documentElement.scrollWidth > innerWidth'))
                page.click('#search')
                page.fill('#ex-query', '机器人')
                page.click('#ex-submit')
                expect(cards).to_have_count(1)
                expect(cards.locator('i')).to_have_count(0)
                cards.locator('[data-reader-action=saved]').click()
                page.click('#saved')
                expect(cards).to_contain_text('Robots')
                page.click('#radar')
                expect(cards).to_have_count(1)
                expect(cards).to_contain_text('visual place recognition')
                page.click('#ask')
                page.fill('#ex-query', '近一个月有哪些 SLAM 论文？')
                page.click('#ex-submit')
                expect(cards).to_have_count(1)
                expect(page.locator('#ex-answer')).to_contain_text('TRO')
                page.click('#langToggle')
                expect(page.locator('#ex-answer')).to_contain_text('Search terms')
                page.click('#ex-preferences summary')
                page.fill('#ex-mute', 'SLAM')
                page.click('#ex-pref-form button')
                expect(cards).to_have_count(0)
                page.click('#ex-unmute')
                expect(cards).to_have_count(1)
                with page.expect_download() as download:
                    page.click('#ex-export')
                data = json.loads(download.value.path().read_text('utf8'))
                self.assertIn('https://test.example/robot', data['saved'])
                data['saved'] = {'https://doi.org/10.test/abc': last}
                page.set_input_files('#ex-file', dict(name='prefs.json', mimeType='application/json',
                                                      buffer=json.dumps(data).encode('utf8')))
                expect(page.locator('#ex-transfer-status')).to_contain_text('merged')
                page.click('#saved')
                page.click('#ex-unmute')
                expect(cards).to_have_count(2)
                self.assertFalse(remote)
                self.assertFalse(errors)
            finally:
                browser.close()
