"""首页 Top5：按「事件」而非单篇文章聚合。

同一事件被 Reuters/AP/BBC 等多家报道时只占一个位置，并记录全部来源。
排序以**事件重要性**为主，来源多样性只作修正项（差 3 家以上才可越过重要性），
其次看报道篇数与时效性。修正强度见 DIVERSITY_W。
"""
from __future__ import annotations

import hashlib
import json

from . import db
from .ai import complete, dump_bad, parse_items_detail
from .models import REGIONS, WINDOW_HOURS

CANDIDATES = 90   # 送给模型的候选文章数（窗口内最新的）
# 为什么窗口从 24h 变成 48h 后这个数**没有**跟着翻倍：Groq 的 TPM 上限是 8000，
# 而 max_tokens 是预扣的。实测国际区候选带中文译题，输入本就比国内区大一倍——
# 90 条约 4451 token，150 条会涨到 7658，加上预扣的 1600 就是 9258，直接越过 8000，
# 必然触发限流或把 JSON 截断（正是之前 Top5 整个消失的那个故障）。
# 因此维持 90：Top5 取窗口内最新的 90 条，本来也应当偏向最新。
# 48 小时的完整覆盖体现在文章列表与分类页上，那里不经模型、没有预算限制。
TOP_N = 5
MAX_TOK = 1600        # 常规输出预算；Groq 按 max_tokens 预扣 TPM，不能随意调大
MAX_TOK_RETRY = 2600  # 仅在结果不完整时启用：宁可重试，也别用残缺榜单覆盖旧结果
# 排序时每多一家不同媒体，等效前移的名次数。
# 取 0.4 是算出来的，不是拍的：重排公式是
#   score = (TOP_N - model_rank) + DIVERSITY_W * (n_sources - 1)
# 设 A 比 B 重要一名、B 比 A 多 d 家来源，则 B 反超 A 当且仅当 W*d > 1，即 d > 1/W。
#   W=0.4  -> d > 2.5，差 3 家才反超，**差 1-2 家一律按重要性排**（当前口径）
#   W=1.5  -> d > 0.67，差 1 家就反超（旧口径）
# 旧口径实测排出过「肯尼亚旅游直升机坠毁(10家) 压过 以色列承认打死 5 岁女孩(8家)」，
# 多样性只差 2 家却盖过了明显的重要性差距，所以改成现在这个。
DIVERSITY_W = 0.4

# 提示词里的窗口必须跟着 WINDOW_HOURS 走：写死的话，窗口改成 48h 后
# 仍会告诉模型「过去 24 小时」，与实际给出的素材对不上。
_SYSTEM = (
    f"你是新闻主编，从过去 {WINDOW_HOURS} 小时的报道中选出最重要的 5 个**事件**。\n"
    "\n"
    "第一步：跨媒体合并。**优先把不同媒体对同一事件的报道合并成一个事件**。\n"
    "  - 判断是否同一事件，看的是「同一件事实」，而不是措辞是否相同：不同媒体\n"
    "    对同一事件的标题往往用词、角度、详略都不同（中英文标题更是如此），\n"
    "    只要讲的是同一起事件，就必须合并。\n"
    "  - 合并前请主动回扫整个列表：为每个候选事件找齐**所有**报道它的媒体，\n"
    "    不要只合并连续几条或同一家媒体的多篇。\n"
    "  - 常见错误：把同一家媒体的多篇报道聚成一个事件，却漏掉了其他媒体对\n"
    "    同一事件的报道。务必避免。\n"
    "  - 同一事件只能占一个名额，其 ids 要列出全部相关文章的短ID。\n"
    "\n"
    "第二步：排序。**以事件本身的重要性为主**，来源多样性只作修正项：\n"
    "  - 先按事件重要性排；\n"
    "  - 再看来源多样性（报道该事件的**不同媒体家数**）：只有当某事件比另一事件\n"
    "    **多 3 家以上**不同媒体报道时，才可以越过重要性排到前面；\n"
    "    家数差距在 2 家以内的，一律按重要性排，不要因为多一两家就往前挪。\n"
    "  - 同等条件下再看报道总篇数与时效性。\n"
    "  来自 4 家不同媒体的事件，仍优先于同一家媒体发了 4 篇的事件。\n"
    "\n"
    "第三步：每个事件给一个中文标题（不超过 30 字）和一句事实纪要，"
    "写清谁做了什么、发生了什么、结果如何。禁止评论、预测和套话。\n"
    '严格只输出 JSON：{"events":[{"title":"...","summary":"...","ids":["短ID"]}]}'
)


def _complete_payload(text: str, evs: list) -> bool:
    """允许围栏/说明前缀，但不接受 parse_json 自动补括号后的残缺载荷。"""
    try:
        start = min(i for c in "{[" if (i := text.find(c)) >= 0)
        data, _ = json.JSONDecoder(strict=False).raw_decode(text[start:])
    except ValueError:
        return False
    raw_events = data.get("events") if isinstance(data, dict) else data
    return isinstance(raw_events, list) and raw_events == evs


def _validated_events(evs: list, region: str, id_map: dict[str, str],
                      src_of: dict[str, str]) -> tuple[list[dict], str]:
    """整批验证榜单；榜单是一次替换，不能像翻译一样只保存抢救到的条目。"""
    target = min(TOP_N, len(id_map))
    if not evs or len(evs) > target:
        return [], f"事件数应为 1–{target}，实际为 {len(evs)}"
    events = []
    used: set[str] = set()
    titles: set[str] = set()
    for model_rank, e in enumerate(evs):
        if not isinstance(e, dict):
            return [], "事件格式不是对象"
        title, summary = e.get("title"), e.get("summary")
        if not isinstance(title, str) or not title.strip():
            return [], "事件标题为空或格式错误"
        if not isinstance(summary, str) or not summary.strip():
            return [], "事件纪要为空或格式错误"
        title, summary = title.strip(), summary.strip()
        if title in titles:
            return [], "事件标题重复"
        raw_ids = e.get("ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            return [], "事件缺少报道 ID 列表"
        if any(not isinstance(s, str) or s.strip() not in id_map for s in raw_ids):
            return [], "事件包含候选之外的报道 ID"
        ids = list(dict.fromkeys(id_map[s.strip()] for s in raw_ids))
        if used.intersection(ids):
            return [], "同一报道被分配给多个事件"
        titles.add(title)
        used.update(ids)
        eid = hashlib.sha1(f"{region}|{db.today_key()}|{title}".encode()).hexdigest()[:16]
        events.append({
            "id": eid, "title": title, "summary": summary, "article_ids": ids,
            "model_rank": model_rank,
            "n_sources": len({src_of[i] for i in ids}),
        })
    # 候选少时允许小榜；全部报道确实归并为少数事件时也不强拆凑数。
    # 否则不足目标条数视作漏答，不能覆盖此前的完整榜单。
    if len(events) < target and used != set(id_map.values()):
        return [], f"仅有 {len(events)}/{target} 个事件，且未覆盖全部候选"
    return events, ""


def build(region: str, hours: int = WINDOW_HOURS) -> int:
    rows = db.recent_articles(hours, region, limit=CANDIDATES)
    if not rows:
        print(f"  {REGIONS[region]}：窗口内无文章，跳过 Top5。")
        return 0
    id_map = {r["id"][:12]: r["id"] for r in rows}
    src_of = {r["id"]: r["source_name"] for r in rows}
    target = min(TOP_N, len(id_map))
    lines = []
    for r in rows:
        # 有中文译题时一并给出，帮助模型合并同一事件
        t = r["title"]
        if r["title_zh"]:
            t = f"{t} / {r['title_zh']}"
        lines.append(f"{r['id'][:12]}\t[{r['source_name']}]\t{t}")
    user = (f"以下是过去 {hours} 小时 {REGIONS[region]} 的报道"
            f"（短ID<tab>来源<tab>标题）：\n" + "\n".join(lines) +
            f"\n\n请选出最重要的 {target} 个事件；若全部候选报道归并后不足"
            f" {target} 个事件，可以少于此数，但须覆盖全部候选，不要拆分同一事件凑数。")
    # 两段式预算：常规用 MAX_TOK，结果不完整才用 MAX_TOK_RETRY 重来一次。
    # 不能一开始就给大预算——Groq 按 max_tokens 预扣 TPM（实测 max_tokens=4000
    # 会让 8000 的余量直接掉到 3900），常规调用给大了等于自找限流。
    # 国际区的候选带中文译题，输入约是国内的两倍，输出也更长：实测 completion
    # 常年在 1278/1600 一线，推理稍多就把 JSON 截断在半路，于是 Top5 整个消失。
    events, text, why = [], "", ""
    for budget in (MAX_TOK, MAX_TOK_RETRY):
        try:
            result = complete("events", _SYSTEM, user, max_tokens=budget,
                              temperature=0.2, json_out=True)
        except Exception as e:
            print(f"  [Top5 {REGIONS[region]} 失败] {type(e).__name__}: {e}")
            return 0
        text = result.text
        evs, mode = parse_items_detail(text, "events")
        if result.finish_reason in {"length", "max_tokens"}:
            why = f"输出被截断（{result.finish_reason}）"
        elif mode != "json" or not _complete_payload(text, evs):
            why = "JSON 不完整，不能用局部抢救结果替换榜单"
        else:
            events, why = _validated_events(evs, region, id_map, src_of)
        if events:
            break
        if budget != MAX_TOK_RETRY:
            print(f"  [Top5 {REGIONS[region]}] {why}（{len(text)} 字符），"
                  f"用 {MAX_TOK_RETRY} token 预算重试…")

    if not events:
        # 别静默返回 0：过去这种情况只会打印「Top0 事件已生成」，
        # 看不出是模型没返回、JSON 坏了、还是 ID 全对不上。
        path = dump_bad("events", region, text)
        print(f"  [Top5 {REGIONS[region]} 无完整结果] {why}。保留上一次的结果。"
              f"模型输出 {len(text)} 字符"
              f"{('，原文见 ' + path) if path else ''}：{text[:160]!r}")
        return 0

    # 排序层兑现「来源多样性权重」：模型给的重要性顺序仍是主信号，
    # 但每多一家不同媒体报道，相当于向前挪 DIVERSITY_W 个名次。
    # 这样「4 家媒体各 1 篇」会排在「同一家媒体 4 篇」之前。
    events.sort(key=lambda e: -((TOP_N - e["model_rank"])
                                + DIVERSITY_W * (e["n_sources"] - 1)))

    db.save_events(region, events)
    detail = "，".join(f"{e['n_sources']}家" for e in events)
    print(f"  {REGIONS[region]} Top{len(events)} 事件已生成"
          f"（覆盖 {sum(len(e['article_ids']) for e in events)} 篇报道；来源家数：{detail}）")
    return len(events)


def build_all(hours: int = WINDOW_HOURS) -> int:
    n = 0
    for region in REGIONS:
        n += build(region, hours)
    return n


if __name__ == "__main__":
    build_all()
