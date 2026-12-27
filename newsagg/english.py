"""英文界面的 AI 内容（仅 `--en` 模式运行）。

做法是**翻译已生成的中文结果**，而不是用英文把 AI 环节再跑一遍。原因：

1. 一致性。Top5 若分别用中英各选一次，两次选出的事件和排序几乎必然不同，
   读者一按切换按钮就会看到两份对不上的榜单。翻译则保证中英是同一批事件、
   同一个顺序。分类纪要同理。
2. 成本。翻译的输入是几百字的成稿，而重跑要把上百条候选标题再送一遍。

三件事，各自独立、可分别中断重跑：
  1) 中文报道 -> 英文译题（title_en，与 translate.py 完全对称）
  2) 分类纪要 -> 英文版（summaries.ai_text_en）
  3) Top5 事件标题与纪要 -> 英文版（events.title_en / summary_en）

任何一步失败都只是「英文缺一块」，页面会自动回退显示中文，不影响中文界面。
"""
from __future__ import annotations


from . import db
from .ai import complete, parse_items, short_id, is_daily_limit, limit_reason
from .models import WINDOW_HOURS
from .quality import batch_schema, safe_translation
from .translation_batches import BatchResult, TranslationStats, translate_batches, translate_titles

TITLE_BATCH = 25       # 标题短，一批 25 条
TITLE_MAX_TOK = 1800
TEXT_CHAR_BUDGET = 1800  # 纪要较长，按字数攒批，避免单次请求过大被限流
TEXT_MAX_TOK = 2200

_TITLE_SYSTEM = (
    "You translate Chinese news headlines into English. "
    "Produce a concise, accurate English headline in news style. "
    "Use the conventional English names of people, places and organisations. "
    "Preserve attribution, negation, time order and numbers (10亿 = 1 billion). "
    "Do not editorialise, do not expand, do not add quotation marks.\n"
    'Output JSON only: {"items":[{"id":"shortID","en":"English headline"}]}'
)

_TEXT_SYSTEM = (
    "You translate Chinese news briefs into English for a news digest.\n"
    "Rules:\n"
    "- Keep the exact line structure: one line per bullet, each starting with '- '.\n"
    "- Keep source attributions in brackets as they are, converting outlet names to "
    "their usual English form (路透 -> Reuters, 新华社 -> Xinhua, 央视 -> CCTV, "
    "财新 -> Caixin, 第一财经 -> Yicai, 参考消息 -> Cankao Xiaoxi, "
    "南方周末 -> Southern Weekly, 联合早报 -> Lianhe Zaobao).\n"
    "- Preserve numbers and units (10亿 = 1 billion). Do not add or drop facts.\n"
    'Output JSON only: {"items":[{"id":"ID","en":"translated text"}]}'
)

_EVENT_SYSTEM = (
    "You translate Chinese news items into English for a news digest.\n"
    "Each item has a short headline and a one-sentence factual brief. "
    "Translate both into plain news English, keeping them equally short. "
    "Use conventional English names of people, places and organisations. "
    "Preserve numbers and units (10亿 = 1 billion). Do not add or drop information.\n"
    'Output JSON only: {"items":[{"id":"ID","title":"...","summary":"..."}]}'
)


def _batches_by_chars(rows: list, text_of, budget: int = TEXT_CHAR_BUDGET):
    """按字符预算攒批：长文本不能像标题那样固定条数，否则单批体积失控。"""
    batch, size = [], 0
    for r in rows:
        n = len(text_of(r))
        if batch and size + n > budget:
            yield batch
            batch, size = [], 0
        batch.append(r)
        size += n
    if batch:
        yield batch


def titles(hours: int = WINDOW_HOURS, *, reports=None) -> int:
    def request(listing):
        user = f"Translate each line (shortID<tab>Chinese headline) into English:\n{listing}"
        return complete("translate", _TITLE_SYSTEM, user, max_tokens=TITLE_MAX_TOK,
                        temperature=0, json_out=True, schema=batch_schema("en"))

    return translate_titles(db.untranslated_en(hours), label="英文译题", batch_size=TITLE_BATCH,
                            request=request, save=db.set_title_en, field="en",
                            reports=reports, raise_on_limit=True)


def summaries(*, reports=None) -> int:
    def key(row):
        return f"{row['region']}|{row['category']}"

    def request(batch):
        blocks = "\n\n".join(f"### {key(r)}\n{r['ai_text']}" for r in batch)
        user = ("Translate each block below into English. "
                "The heading line (### region|category) is the item's ID.\n\n" + blocks)
        return complete("translate", _TEXT_SYSTEM, user, max_tokens=TEXT_MAX_TOK,
                        temperature=0, json_out=True, schema=batch_schema("en"))

    def store(batch, result, outcome: BatchResult):
        id_map = {key(r): r for r in batch}
        saved, rejected = outcome.saved, set()
        for item in parse_items(result.text):
            sid = short_id(item)
            row = id_map.get(sid)
            en = (item.get("en") or "").strip()
            if row is None or sid in saved or not en:
                continue
            # 页面按行号引用证据，译文不能合并或遗漏原文的条目。
            original = [s for s in row["ai_text"].splitlines() if s.strip()]
            translated = [s for s in en.splitlines() if s.strip()]
            if (len(original) != len(translated)
                    or not all(safe_translation(a, b) for a, b in zip(original, translated))):
                rejected.add(sid)
                continue
            db.set_summary_en(row["region"], row["category"], "\n".join(translated),
                              row["date"], row["generated_at"])
            saved.add(sid)
        outcome.missing = [r for sid, r in id_map.items() if sid not in saved and sid not in rejected]

    return translate_batches(db.summaries_without_en(), label="英文纪要",
                             batches=lambda rows: _batches_by_chars(rows, lambda r: r["ai_text"]),
                             request=request, store=store, reports=reports, raise_on_limit=True)


def events(*, reports=None) -> int:
    def request(batch):
        blocks = "\n\n".join(
            f"### {r['id']}\ntitle: {r['title']}\nsummary: {r['summary']}" for r in batch)
        user = ("Translate each item below into English. "
                "The heading line (### ID) is the item's ID.\n\n" + blocks)
        return complete("translate", _EVENT_SYSTEM, user, max_tokens=TEXT_MAX_TOK,
                        temperature=0, json_out=True, schema=batch_schema("title", "summary"))

    def store(batch, result, outcome: BatchResult):
        id_map = {r["id"]: r for r in batch}
        saved, rejected = outcome.saved, set()
        for item in parse_items(result.text):
            sid = short_id(item)
            row = id_map.get(sid)
            if row is None or sid in saved:
                continue
            title_en = safe_translation(row["title"], item.get("title", ""))
            summary_en = safe_translation(row["summary"], item.get("summary", ""))
            if title_en and summary_en:
                db.set_event_en(row["id"], title_en, summary_en)
                saved.add(sid)
            elif (item.get("title") or "").strip() and (item.get("summary") or "").strip():
                rejected.add(sid)
        outcome.missing = [r for sid, r in id_map.items() if sid not in saved and sid not in rejected]

    def batches(rows):
        return _batches_by_chars(rows, lambda r: r["title"] + r["summary"])

    return translate_batches(db.events_without_en(), label="英文 Top5", batches=batches,
                             request=request, store=store, reports=reports, raise_on_limit=True)


def run_all(hours: int = WINDOW_HOURS, *, reports=None) -> int:
    """三步依次执行；单步异常不影响其余两步（缺的部分页面回退中文）。"""
    if reports is None:
        reports = []
    total = 0
    stopped = False
    tasks = (("英文译题", lambda: titles(hours, reports=reports), lambda: db.untranslated_en(hours)),
             ("英文纪要", lambda: summaries(reports=reports), db.summaries_without_en),
             ("英文 Top5", lambda: events(reports=reports), db.events_without_en))
    for label, fn, pending in tasks:
        before = len(reports)
        try:
            if stopped:
                # 额度不足时只统计后续积压，不再调用模型。
                reports.append(TranslationStats(label, len(pending())))
                continue
            total += fn()
        except Exception as e:
            if is_daily_limit(e):
                if len(reports) > before:
                    total += reports[-1].saved
                print(f"  {limit_reason(e)}已保留完成的英文内容。")
                stopped = True
                continue
            print(f"  [{label} 中断] {type(e).__name__}: {e}")
    return total


if __name__ == "__main__":
    run_all()
