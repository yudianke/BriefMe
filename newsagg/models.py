"""数据结构与固定分类体系。改分类只改这里。"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

# 全局滚动时间窗口（小时）。UI 与 AI 输入一律只看这个窗口内「媒体发布」的新闻。
WINDOW_HOURS = 48

# 地区维度（由新闻源决定）
REGIONS = {"china": "国内", "world": "国外"}
REGION_NAV = {"china": "国内媒体关注", "world": "海外媒体关注"}

# 主题分类（由 AI 判定，一篇 1-2 类，只能用这里的值）
CATEGORIES = [
    "国际政治", "中国", "美国", "欧洲", "日本", "俄乌战争", "中东",
    "经济", "金融市场", "科技", "AI", "产业", "社会", "科学", "医疗", "文化",
]
FALLBACK_CATEGORY = "社会"  # AI 分类失败时的兜底

# ---- 页面英文版用的固定译名 ----
# 这些是 UI 骨架文字，与 AI 无关：即使没跑 --en，切到英文界面也能正常显示。
# 分类中文名是数据库里的主键，绝不改动；这里只是显示层的映射。
CATEGORIES_EN = {
    "国际政治": "World Politics", "中国": "China", "美国": "United States",
    "欧洲": "Europe", "日本": "Japan", "俄乌战争": "Russia–Ukraine War", "中东": "Middle East",
    "经济": "Economy", "金融市场": "Markets", "科技": "Technology",
    "AI": "AI", "产业": "Industry", "社会": "Society",
    "科学": "Science", "医疗": "Health", "文化": "Culture",
}
REGIONS_EN = {"china": "China", "world": "World"}
REGION_NAV_EN = {"china": "Chinese media", "world": "Overseas media"}

# 个别源出稿频率远低于日报，默认窗口下页面上只有个位数条目。
# 这里按源单独放宽**展示与 AI 输入**的窗口（见 db._window_sql）；只会放宽，不会收紧。
#
# 目前为空：窗口本身已是 48 小时，之前给经济学人单独放宽到 48h 的那条已成冗余
# （_window_sql 会跳过不比默认更长的条目），故移除。机制保留——将来若再遇到
# 出稿更稀疏的源（月刊、季刊），在这里加一行即可，展示与抓取两侧会同时生效。
SOURCE_WINDOW_HOURS: dict[str, int] = {}

# 需要生成中文译题的语言（英文源保留原标题，另存 title_zh）
TRANSLATE_LANGS = {"en"}
# 需要生成英文译题的语言（中文源保留原标题，另存 title_en；仅 --en 模式下生成）
TRANSLATE_LANGS_EN = {"zh"}

# 媒体 logo：源 id -> logos/ 下的文件名。没有对应文件的源自动回退到文字占位块。
# 新增媒体时把文件丢进 logos/ 并在这里加一行即可。
SOURCE_LOGOS = {
    "bbc": "BBC.png",
    "guardian": "GUARDIAN.png",
    "ap": "AP.png",
    "reuters": "REUTERS.png",
    "xinhua": "XINHUASHE.png",
    "cctv": "CCTV.png",
    "caixin": "CAIXIN.png",
    "yicai": "DIYICAIJING.png",
    # cnn: 暂无 logo 文件 -> 使用占位块
}


@dataclass
class Article:
    source: str          # 源 id，如 bbc
    source_name: str     # 显示名，如 BBC
    region: str          # china | world
    title: str
    url: str
    lang: str            # en | zh
    published_at: str    # ISO8601 UTC，如 2026-08-15T03:20:00+00:00
    excerpt: str = ""
    fetched_at: str = ""
    categories: list[str] = field(default_factory=list)

    @property
    def id(self) -> str:
        return hashlib.sha1(self.url.encode("utf-8")).hexdigest()


DDL = """
CREATE TABLE IF NOT EXISTS articles (
    id           TEXT PRIMARY KEY,
    source       TEXT NOT NULL,
    source_name  TEXT NOT NULL,
    region       TEXT NOT NULL,
    title        TEXT NOT NULL,
    -- 译题只新增、绝不覆盖 title：zh 给中文界面看，en 给英文界面看
    title_zh     TEXT DEFAULT '',
    title_en     TEXT DEFAULT '',
    url          TEXT NOT NULL,
    lang         TEXT NOT NULL,
    published_at TEXT NOT NULL,
    excerpt      TEXT DEFAULT '',
    fetched_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL DEFAULT '',
    last_seen_at TEXT NOT NULL DEFAULT '',
    -- 1 = 琐碎/花边新闻（名人八卦、体育花絮、猎奇趣闻等），供前端一键隐藏
    trivial      INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_articles_pub ON articles(published_at);
CREATE INDEX IF NOT EXISTS idx_articles_region ON articles(region);
-- 入库时的重复抓取守卫要按 (source, title) 查一次，见 db.upsert_articles。
-- 这条索引不是优化而是必需：实测无索引时每次抓取要多花约 10 秒做全表扫描。
CREATE INDEX IF NOT EXISTS idx_articles_source_title ON articles(source, title);

-- 被标题黑名单拦下的条目。留档只为一件事：**事后复查有没有误杀**。
-- 记下命中的具体规则，发现真新闻被拦时可以直接定位到是哪条规则过宽。
-- 按 url 哈希去重，同一个行情页天天出现也只占一行，n_seen 计数。
CREATE TABLE IF NOT EXISTS dropped_titles (
    id          TEXT PRIMARY KEY,
    source      TEXT NOT NULL,
    source_name TEXT NOT NULL,
    title       TEXT NOT NULL,
    url         TEXT NOT NULL,
    pattern     TEXT NOT NULL,
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL,
    n_seen      INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS article_categories (
    article_id TEXT NOT NULL,
    category   TEXT NOT NULL,
    classified_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (article_id, category)
);

CREATE TABLE IF NOT EXISTS summaries (
    region       TEXT NOT NULL,
    category     TEXT NOT NULL,
    invalidated_at TEXT NOT NULL DEFAULT '',
    date         TEXT NOT NULL,
    ai_text      TEXT NOT NULL,
    -- 英文版纪要：由 --en 把 ai_text 译过去，保证中英讲的是同一批事件
    ai_text_en   TEXT DEFAULT '',
    generated_at TEXT NOT NULL,
    PRIMARY KEY (region, category, date)
);

-- Line numbers refer to nonempty Chinese lines in this exact edition.
CREATE TABLE IF NOT EXISTS summary_evidence (
    region TEXT NOT NULL, category TEXT NOT NULL, generated_at TEXT NOT NULL,
    line_no INTEGER NOT NULL, article_id TEXT NOT NULL,
    PRIMARY KEY(region,category,generated_at,line_no,article_id)
);

CREATE TABLE IF NOT EXISTS ai_requests (
    id INTEGER PRIMARY KEY, started REAL NOT NULL, quota_day TEXT NOT NULL,
    provider TEXT NOT NULL, model TEXT NOT NULL, role TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'started', duration REAL,
    tokens INTEGER, input_tokens INTEGER, output_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS idx_ai_day ON ai_requests(provider,quota_day,started);
CREATE TABLE IF NOT EXISTS brief_runs (
    started REAL PRIMARY KEY, mode TEXT NOT NULL, elapsed REAL NOT NULL
);

-- Top5 事件（按事件而非单篇文章聚合）
CREATE TABLE IF NOT EXISTS events (
    id           TEXT PRIMARY KEY,
    region       TEXT NOT NULL,
    date         TEXT NOT NULL,
    rank         INTEGER NOT NULL,
    title        TEXT NOT NULL,
    summary      TEXT NOT NULL,
    -- 英文版同样由 --en 翻译中文原文而来：两种语言的 Top5 必须是同样的 5 个事件、
    -- 同样的排序，否则切换语言时读者会看到两份对不上的榜单。
    title_en     TEXT DEFAULT '',
    summary_en   TEXT DEFAULT '',
    generated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_region_date ON events(region, date);

CREATE TABLE IF NOT EXISTS event_articles (
    event_id   TEXT NOT NULL,
    article_id TEXT NOT NULL,
    PRIMARY KEY (event_id, article_id)
);

-- ---------- 学术期刊 ----------
-- 刻意**不**复用 articles 表、也不新增一个 region：translate / classify / english /
-- 琐碎判定这几步的取数查询都不带 region 过滤，论文一旦进 articles 就会被它们
-- 全部卷进去，白烧 token 还会污染新闻的分类与 Top5。独立一张表是结构性隔离——
-- 现有代码不可能查到它。论文本身也需要 DOI/作者/期刊/学科这些 articles 没有的字段。
CREATE TABLE IF NOT EXISTS papers (
    id            TEXT PRIMARY KEY,      -- sha1(DOI)
    journal_id    TEXT NOT NULL,         -- journals.yaml 里的 id
    journal_name  TEXT NOT NULL,
    discipline    TEXT NOT NULL,         -- journals.yaml 里的 discipline id
    sci           INTEGER DEFAULT 0,     -- 1=SCI 候选池 0=SSCI 候选池
    title         TEXT NOT NULL,
    title_zh      TEXT DEFAULT '',
    doi           TEXT NOT NULL,
    url           TEXT NOT NULL,
    authors       TEXT DEFAULT '',
    abstract      TEXT DEFAULT '',
    published_at  TEXT NOT NULL,
    fetched_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_papers_pub  ON papers(published_at);
CREATE INDEX IF NOT EXISTS idx_papers_disc ON papers(discipline);

-- 期刊影响力指标。注意这是 OpenAlex 的「两年篇均被引」，
-- **不是** Clarivate 的影响因子（JIF）——那是专有数据，拿不到也不该冒充。
CREATE TABLE IF NOT EXISTS journal_metrics (
    journal_id     TEXT PRIMARY KEY,
    mean_citedness REAL,
    h_index        INTEGER,
    works_count    INTEGER,
    refreshed_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS journal_fetch_state (
    journal_id TEXT PRIMARY KEY,
    last_attempt_at TEXT NOT NULL,
    last_success_at TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS event_build_state (
    region TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    date TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    event_count INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS fetch_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_name TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    status TEXT NOT NULL,
    fetched_count INTEGER,
    inserted_count INTEGER,
    window_count INTEGER NOT NULL,
    raw_count INTEGER,
    expected_count INTEGER,
    details TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_fetch_runs_source ON fetch_runs(kind,source_id,id);

-- AI 从候选里挑出的五篇。只存 paper_id，正文与链接渲染时现查，
-- 保证页面上的 DOI 一定指向库里真实存在的那篇。
CREATE TABLE IF NOT EXISTS paper_picks (
    pool         TEXT NOT NULL,          -- 'sci' | 'ssci'
    rank         INTEGER NOT NULL,
    paper_id     TEXT NOT NULL,
    reason       TEXT NOT NULL,
    reason_en    TEXT DEFAULT '',
    generated_at TEXT NOT NULL,
    PRIMARY KEY (pool, rank)
);
"""
