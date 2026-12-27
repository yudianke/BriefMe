"""Explicit offline actions. None of these call the refresh pipeline or load keys."""
from __future__ import annotations

import base64
from contextlib import closing
from datetime import datetime, timedelta
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import mimetypes
from pathlib import Path
import sqlite3
import tempfile
import webbrowser

from bs4 import BeautifulSoup

from . import db, render


def preview() -> Path:
    """Recreate the last edition in preview/, on a disposable SQLite backup."""
    if not db.DB_PATH.is_file():
        raise RuntimeError("没有历史数据库。请先抓取一期新闻。")
    root = render.OUT.parent / "preview"
    old_db, old_out, old_time = db.DB_PATH, render.OUT, db.snapshot_time
    with tempfile.TemporaryDirectory() as folder:
        copy = Path(folder) / "snapshot.db"
        with closing(sqlite3.connect(old_db.resolve().as_uri() + "?mode=ro", uri=True)) as src, \
                closing(sqlite3.connect(copy)) as dest:
            src.backup(dest)
        try:
            db.DB_PATH, render.OUT = copy, root
            db.init()
            with db.connect() as conn:
                dates = [conn.execute(f"SELECT MAX({field}) FROM {table}").fetchone()[0]
                         for table, field in (("articles", "fetched_at"), ("papers", "fetched_at"),
                                              ("events", "generated_at"), ("summaries", "generated_at"),
                                              ("fetch_runs", "finished_at"), ("paper_picks", "generated_at"))]
            stamps = [datetime.fromisoformat(value) for value in dates if value]
            if not stamps:
                raise RuntimeError("库中没有可预览的历史记录。")
            instant = max(stamps) + timedelta(seconds=1)
            index = old_out / "index.html"
            if index.is_file():
                stamp = BeautifulSoup(index.read_text("utf8"), "html.parser").select_one("header [data-utc]")
                if stamp:
                    page_time = datetime.fromisoformat(stamp["data-utc"])
                    if page_time >= max(stamps) and page_time - max(stamps) < timedelta(hours=1):
                        instant = page_time
            db.snapshot_time = instant
            render.render()
            # Mark only the known pages just generated. Never edit third-party files.
            for page in root.glob("*.html"):
                text = page.read_text("utf8")
                if f'data-utc="{instant.isoformat()}"' in text:
                    banner = ('<aside role="note" style="padding:8px 0;color:var(--accent)">'
                              '历史预览 · Saved edition · ' + instant.strftime("%Y-%m-%d %H:%M UTC") + '</aside>')
                    page.write_text(text.replace('<header class="site">', banner+'<header class="site">', 1), 'utf8')
        finally:
            db.DB_PATH, render.OUT, db.snapshot_time = old_db, old_out, old_time
    return root / "index.html"


def mobile(index: Path) -> Path:
    """Portable single-file edition, with no archive, settings, or local paths."""
    soup = BeautifulSoup(index.read_text("utf8"), "html.parser")
    root = index.parent
    for item in soup.select(".mainnav .navlink,.edition-tools a,.story-link,.col-h a"):
        item.decompose()
    for link in soup.select('link[rel="stylesheet"]'):
        if link["href"] == "style.css":
            style = soup.new_tag("style")
            style.string = (root / "style.css").read_text("utf8")
            link.replace_with(style)
    for script in soup.select("script[src]"):
        filename = script["src"]
        if filename in ("i18n.js", "reader.js", "localtime.js"):
            del script["src"]
            script.string = (root / filename).read_text("utf8")
    for image in soup.select("img[src]"):
        logo = (root / image["src"]).resolve()
        if logo.parent == (root / "logos").resolve() and logo.is_file():
            mime = mimetypes.guess_type(logo.name)[0] or 'image/png'
            image["src"] = f"data:{mime};base64," + base64.b64encode(logo.read_bytes()).decode()
        else:
            image.decompose()
    target = root / "BriefMe-mobile.html"
    target.write_text(str(soup), "utf8")
    return target


def pdf(index: Path) -> Path:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("PDF 自动导出需要 requirements-dev.txt，也可以用首页打印按钮。") from exc
    from .coverage import launch_browser
    out = index.parent / 'BriefMe.pdf'
    with sync_playwright() as pw:
        browser = launch_browser(pw)
        try:
            page = browser.new_page(offline=True, color_scheme="light")
            page.goto(index.as_uri())
            page.pdf(path=str(out), format="A4", print_background=True, margin={
                "left":"11mm","right":"11mm","top":"12mm","bottom":"12mm"})
        finally:
            browser.close()
    return out


def serve(folder: Path, no_open: bool) -> None:
    """Loopback only. No directory listings, write endpoints or database access."""
    class Static(SimpleHTTPRequestHandler):
        def send_head(self):
            if self.path.split("?", 1)[0] == "/":
                self.path = "/index.html"
            path = Path(self.translate_path(self.path)).resolve()
            if (not path.is_relative_to(folder) or not path.is_file()
                    or path.suffix.lower() not in {'.js','.html','.css','.png','.webp','.svg','.jpg','.jpeg'}):
                self.send_error(404)
                return None
            return super().send_head()

        def end_headers(self):
            self.send_header("Cache-Control", "no-cache")
            super().end_headers()

    folder = folder.resolve()
    with ThreadingHTTPServer(("127.0.0.1", 8791), partial(Static, directory=str(folder))) as server:
        url = "http://127.0.0.1:8791/index.html"
        print(f"{url} · 仅本机访问，按 Ctrl+C 结束")
        if not no_open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def offline(args) -> None:
    index = render.OUT / 'index.html'
    if args.preview:
        index = preview()
    elif args.render_only:
        render.render()
    elif not index.is_file():
        raise RuntimeError("尚未生成首页。请先运行 BriefMe。")
    elif args.serve:
        return serve(index.parent, args.no_open)
    elif args.mobile:
        index = mobile(index)
    elif args.pdf:
        index = pdf(index)
    print(index)
    if not args.no_open:
        webbrowser.open(index.as_uri())
