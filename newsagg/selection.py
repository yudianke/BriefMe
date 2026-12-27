"""Budgeted sampling for news prompts. Local similarity never establishes a citation."""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime


_WORDS = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+")
_STOP = frozenset("a an and as at by for from in of on or the to with live updates news".split())


def title_terms(title: str) -> set[str]:
    # News feeds often append the outlet as " - BBC News" etc.
    words = _WORDS.findall(title.partition(" - ")[0].casefold())
    features = set()
    for word in words:
        if word[0].isascii():
            if word not in _STOP:
                features.add(word)
        else:
            features.update(word[i:i + 2] for i in range(len(word) - 1))
    return features


def _clusters(rows: list) -> list[int]:
    """Compare with cluster heads only, avoiding chains of loosely related titles.

    English words and Chinese bigrams are indexed separately for each title version.
    A matching translation helps sampling, but is never used as factual evidence.
    """
    index = defaultdict(list)
    sizes = {}
    clusters = []
    for i, row in enumerate(rows):
        variants = [title_terms(row["title"])]
        if row["title_zh"]:
            variants.append(title_terms(row["title_zh"]))
        best, head = 0.0, i
        for terms in variants:
            hits = Counter(ref for term in terms for ref in index.get(term, ()))
            for ref, common in hits.items():
                if common < 3:
                    continue
                dice = 2 * common / (len(terms) + sizes[ref])
                if dice >= 0.6 and (dice > best or (dice == best and ref[0] < head)):
                    best, head = dice, ref[0]
        if head == i:
            for version, terms in enumerate(variants):
                ref = i, version
                sizes[ref] = len(terms)
                for term in terms:
                    index[term].append(ref)
        clusters.append(head)
    return clusters


def select_candidates(rows: list, limit: int, hours: int = 48) -> list:
    """Select at most limit reports from the whole eligible window, newest first.

    Give four age bands 40/30/20/10 percent of the slots when possible. Anchor to
    the newest eligible article so rerunning on identical inputs is cache-stable.
    Empty bands donate their slots. Always keep the newest report.
    """
    if not rows or limit <= 0:
        return []
    rows = sorted(rows, key=lambda r: (r["published_at"], r["id"]), reverse=True)
    if len(rows) <= limit:
        return rows
    groups = _clusters(rows)
    newest = datetime.fromisoformat(rows[0]["published_at"])
    width = max(1, hours) * 3600 / 4
    bands = [[] for _ in range(4)]
    sources = defaultdict(set)
    for i, row in enumerate(rows):
        age = newest - datetime.fromisoformat(row["published_at"])
        bands[min(3, int(age.total_seconds() / width))].append(i)
        sources[groups[i]].add(row["source"])

    by_source, by_group = Counter(), Counter()
    covered = set()
    chosen = []

    def priority(i: int) -> float:
        # Reward corroboration while reducing repeated outlets and near duplicates.
        group, source = groups[i], rows[i]["source"]
        support = min(4, len(sources[group]))
        repeat = 4 if (group, source) in covered else 1
        return support / ((1 + by_source[source]) * (1 + by_group[group]) * repeat)

    while len(chosen) < limit:
        for band in (0, 1, 2, 3, 0, 1, 2, 0, 1, 0):
            pool = bands[band]
            if not pool:
                continue
            i = max(pool, key=priority) if chosen else 0
            pool.remove(i)
            group, source = groups[i], rows[i]["source"]
            by_source[source] += 1
            by_group[group] += 1
            covered.add((group, source))
            chosen.append(i)
            if len(chosen) == limit:
                break
    return [rows[i] for i in sorted(chosen)]


def _clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    # Mark a partial extract, and avoid presenting the start of a number as a fact.
    prefix = re.sub(r"[\d,.]+$", "", text[:max(0, limit - 1)].rstrip()).rstrip()
    return prefix + "…" if prefix else ""


def material(row, *, excerpt: int = 72) -> str:
    """Keep publisher text on a single line and never substitute an AI translation."""
    title = _clip(row["title"], 200)
    snippet = _clip(row["excerpt"], excerpt)
    return f"{title}｜{snippet}" if snippet else title


def event_materials(rows: list) -> dict[str, str]:
    """Share a small extract allowance across the reports with available previews."""
    available = sum(bool((r["excerpt"] or "").strip()) for r in rows)
    allowance = min(72, 1080 // max(1, available))
    return {r["id"]: material(r, excerpt=allowance) for r in rows}


def prompt_line(row, text: str) -> str:
    stamp = datetime.fromisoformat(row["published_at"]).strftime("%m%d%H%M")
    return f"{row['id'][:12]}\t{stamp}\t[{row['source_name']}]\t{text}"


def evidence_schema(key: str, *fields: str) -> dict:
    """Schema used by capable providers; callers still validate every cited ID."""
    properties = {field: {"type": "string"} for field in fields}
    properties["ids"] = {"type": "array", "items": {"type": "string"}}
    item = {"type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False}
    return {"type": "object", "properties": {key: {"type": "array", "items": item}},
            "required": [key], "additionalProperties": False}
