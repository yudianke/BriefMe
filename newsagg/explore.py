"""Offline reading archive. No index service, remote model or user preferences on disk.

Only the Explore view opts in to older records. Keep the normal 48 h / 90 d
queries untouched. Classic JS chunks work even when opened via file://.
"""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import blake2s
from itertools import groupby
import json
from pathlib import Path
import re
import shutil
from urllib.parse import urlsplit

import yaml

from . import db
from .quality import safe_translation


_ASSETS = Path(__file__).resolve().parent.parent / "templates"
_INDEX_NAME = re.compile(r"explore-(?:news|paper)-\d{4}-\d{2}-[a-f0-9]{16}\.js")
_QUERIES = {
    "news": """SELECT published_at, fetched_at, source, source_name, title, title_zh,
                      title_en, excerpt, url, '' FROM articles
               WHERE published_at <= ? ORDER BY published_at DESC, id""",
    "paper": """SELECT published_at, fetched_at, journal_id, journal_name, title, title_zh,
                       '', abstract, url, authors FROM papers
                WHERE published_at <= ?""",
}
_RESEARCH = """
    UNION ALL
    SELECT COALESCE(NULLIF(published_at, ''), fetched_at), fetched_at, journal_id,
           journal_name, title, title_zh, '', abstract, url, authors
    FROM (
        SELECT *, row_number() OVER (
          PARTITION BY COALESCE(NULLIF(lower(doi), ''), url) ORDER BY published_at DESC, id
        ) AS seq FROM research_papers
        WHERE COALESCE(NULLIF(published_at, ''), fetched_at) <= ?1
    ) WHERE seq=1 AND (COALESCE(doi, '') = '' OR lower(doi) NOT IN (
        SELECT lower(doi) FROM papers WHERE published_at <= ?1 AND doi != ''
    ))
"""


def archive_query(conn, kind: str) -> str:
    """Shared archive view for website and local Q&A, with a single cutoff time."""
    sql = _QUERIES[kind]
    if kind == "paper":
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='research_papers'").fetchone():
            sql += _RESEARCH
        sql += " ORDER BY 1 DESC, 9"
    return sql


def _millis(iso: str) -> int:
    stamp = datetime.fromisoformat(iso)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return int(stamp.timestamp() * 1000)


def _rows(rows, now: int):
    for pub, fetched, source, name, title, zh, en, excerpt, url, authors in rows:
        try:
            ref = urlsplit(url)
            published = _millis(pub)
            if ref.scheme not in {"http", "https"} or not ref.hostname or ref.username:
                continue
        except (TypeError, ValueError, OverflowError):
            continue
        if published > now:
            continue
        try:
            first = max(published, _millis(fetched))
        except (TypeError, ValueError, OverflowError):
            first = published
        yield [published, first, source, name, title,
               safe_translation(title, zh) if zh else "",
               safe_translation(title, en) if en else "",
               (excerpt or "")[:300], url, authors or ""]


def write_archive(out: Path, generated_utc: str) -> list[dict]:
    """Write immutable month chunks. The manifest in the HTML selects this snapshot."""
    chunks = []
    now = _millis(generated_utc)
    with db.connect() as conn:
        for kind in _QUERIES:
            sql = archive_query(conn, kind)
            rows = conn.execute(sql, (generated_utc,))
            for month, bucket in groupby(rows, key=lambda row: row[0][:7]):
                if not re.fullmatch(r"\d{4}-\d{2}", month):
                    continue
                data = list(_rows(bucket, now))
                if not data:
                    continue
                payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                payload = payload.replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
                key = f"{kind}-{month}-" + blake2s(payload.encode(), digest_size=8).hexdigest()
                path = out / f"explore-{key}.js"
                if not path.is_file():
                    path.write_text(f'window.BriefArchive("{key}",{payload});\n', encoding="utf-8")
                chunks.append(dict(key=key, kind=kind, count=len(data),
                                   lo=min(r[0] for r in data), hi=max(r[0] for r in data)))
    return chunks


def render_explore(env, out: Path, generated_utc: str, **context) -> None:
    from . import journals, stories

    chunks = write_archive(out, generated_utc)
    try:
        publication_names = {j["id"]: j.get("name_en") or j["name"]
                             for j in journals.load_journals()[1]}
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError):
        publication_names = {}
    from .render import source_names_en
    stories.render_data(out, generated_utc)
    for filename in ("explore.js", "explore.css", "stories.js", "stories.css"):
        shutil.copyfile(_ASSETS / filename, out / filename)
    archive = dict(chunks=chunks, now=_millis(generated_utc), radarDays=db.PAPER_WINDOW_DAYS,
                   names=dict(news=source_names_en(), paper=publication_names))
    totals = {k: sum(i["count"] for i in chunks if i["kind"] == k) for k in _QUERIES}
    html = env.get_template("explore.html").render(archive=archive, totals=totals,
                                                  generated_utc=generated_utc, **context)
    (out / "explore.html").write_text(html, encoding="utf-8")
    keep = {f"explore-{c['key']}.js" for c in chunks}
    for path in out.glob("explore-*.js"):
        if _INDEX_NAME.fullmatch(path.name) and path.name not in keep and path.is_file():
            path.unlink()
