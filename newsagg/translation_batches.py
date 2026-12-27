"""在一次翻译任务内按原顺序处理，最后只把失败和漏答的条目合并补译一次。"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import meter
from .ai import explain_shortfall, is_daily_limit, limit_reason, map_items, parse_items_detail
from .quality import response_blocked, translation_issue


@dataclass
class TranslationStats:
    label: str
    pending: int  # 本轮开始时的积压，含论文单轮上限以外的条目
    attempted: int = 0
    saved: int = 0
    recovered: int = 0

    def describe(self) -> str:
        if not self.attempted:
            return (f"{self.label}  成功 0 条（成功率 —），失败 0 条，"
                    f"未尝试 {self.pending} 条，剩余待翻译 {self.pending} 条")
        return (f"{self.label}  成功 {self.saved}/{self.attempted} 条（成功率 {self.saved / self.attempted:.2%}，"
                f"其中补译成功 {self.recovered} 条），失败 {self.attempted - self.saved} 条，"
                f"未尝试 {self.pending - self.attempted} 条，剩余待翻译 {self.pending - self.saved} 条")


def print_summary(reports: list[TranslationStats]) -> None:
    if not reports:
        return
    print("翻译汇总（成功率按实际尝试的条目计算，重试不重复计数）")
    for report in reports:
        print(f"  {report.describe()}")
    if len(reports) > 1:
        total = TranslationStats("合计", sum(r.pending for r in reports),
                                 sum(r.attempted for r in reports), sum(r.saved for r in reports),
                                 sum(r.recovered for r in reports))
        print(f"  {total.describe()}")


@dataclass
class BatchResult:
    number: int
    saved: set[str] = field(default_factory=set)
    missing: list = field(default_factory=list)  # 可补译的原始行，排除拒答和核查失败
    reason: str = ""


def translate_batches(rows, *, label, batches, request, store, reports=None,
                      pending=None, raise_on_limit=False) -> int:
    """request 仅负责模型调用。写库错误交给上层处理，避免误当成服务故障重发。"""
    stats = TranslationStats(label, max(len(rows), pending or 0))
    if reports is not None:
        reports.append(stats)
    queue = rows
    limit = None
    for recovery in (False, True):
        if not queue:
            break
        if recovery:
            print(f"  [{label}] 首轮结束，集中补译 {len(queue)} 条。")
        retry = []
        for n, batch in enumerate(batches(queue), 1):
            head = f"{label}{'补译' if recovery else ''}批 {n}"
            if not recovery:
                stats.attempted += len(batch)
            try:
                result = request(batch)
            except Exception as exc:
                if is_daily_limit(exc):
                    limit = exc
                    if not recovery and isinstance(exc, meter.BudgetReached) and not exc.attempted:
                        stats.attempted -= len(batch)
                    break
                print(f"  [{head} 失败] {type(exc).__name__}: {exc}")
                status = getattr(exc, "status_code", None)
                if not recovery and (not isinstance(status, int) or status >= 500 or status in (408, 409, 429)):
                    retry.extend(batch)
                continue
            if response_blocked(result):
                print(f"  [{head}] 服务拒答，保留原文。")
                continue

            outcome = BatchResult(n)
            try:
                store(batch, result, outcome)
            finally:
                # 每行独立提交，即使中途写库异常也要计入已保存的部分。
                stats.saved += len(outcome.saved)
                if recovery:
                    stats.recovered += len(outcome.saved)
            if not recovery:
                retry.extend(outcome.missing)
            detail = f"，{outcome.reason}" if outcome.reason else ""
            print(f"  {head}  成功 {len(outcome.saved)}/{len(batch)} 条{detail}")
        if limit is not None:
            break
        queue = retry

    if limit is not None and not raise_on_limit:
        print(f"  {limit_reason(limit)}停止{label}。")
    print(f"  {stats.describe()}")
    if limit is not None and raise_on_limit:
        raise limit
    return stats.saved


def translate_titles(rows, *, label, batch_size, request, save, field="zh", on_bad=None,
                     reports=None, pending=None, raise_on_limit=False) -> int:
    """新闻、论文及英文版共用短 ID 映射、质量检查与补译规则。"""
    def batches(queue):
        for i in range(0, len(queue), batch_size):
            yield queue[i:i + batch_size]

    def send(batch):
        return request("\n".join(f"{r['id'][:12]}\t{r['title']}" for r in batch))

    def store(batch, result, outcome):
        text = result.text or ""
        items, mode = parse_items_detail(text)
        id_map = {r["id"][:12]: r["id"] for r in batch}
        titles = {r["id"]: r["title"] for r in batch}
        pairs, unmapped, empty = map_items(items, id_map, field)
        saved, suspect = outcome.saved, set()
        for full, value in pairs:
            if full in saved:
                continue
            if translation_issue(titles[full], value):
                suspect.add(full)
                continue
            save(full, value)
            saved.add(full)
        if len(saved) == len(batch):
            return

        seen = saved | suspect
        why = explain_shortfall(len(batch), len(saved), items, text,
                                getattr(result, "finish_reason", None),
                                unmapped, empty, len(pairs) - len(seen), mode)
        if suspect - saved:
            why += f"，{len(suspect - saved)} 条存在数量级或因果疑点，保留原题"
        if not items and on_bad:
            path = on_bad(outcome.number, text)
            if path:
                why += f"，原文见 {path}"
        outcome.reason = why
        outcome.missing = [r for r in batch if r["id"] not in seen]

    return translate_batches(rows, label=label, batches=batches, request=send, store=store,
                             reports=reports, pending=pending, raise_on_limit=raise_on_limit)
