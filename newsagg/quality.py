"""Small, deterministic checks shared by the AI pipeline and offline rendering.

These catch a few unambiguous errors, not arbitrary factual inaccuracies. A
missing or ambiguous number in a short extract is not evidence of an error.
"""
from __future__ import annotations

from decimal import Decimal
import re
import unicodedata


_SCALE = {
    "thousand": 3, "千": 3, "万": 4, "十万": 5,
    "million": 6, "mn": 6, "百万": 6, "千万": 7, "亿": 8,
    "billion": 9, "bn": 9, "十亿": 9, "百亿": 10, "千亿": 11,
    "trillion": 12, "tn": 12, "万亿": 12,
}
_QUANTITY = re.compile(
    r"(?<![\d.])(?P<num>\d{1,3}(?:,\d{3})+|\d+)(?:\.(?P<decimal>\d+))?\s*"
    r"(?:(?P<percent>%|per\s*cent(?![a-z]))|"
    r"(?P<scale>thousand|million|billion|trillion|mn|bn|tn)(?![a-z])|"
    r"(?P<zh>[十百千万]亿|[十百千]万|亿|万|千))",
    re.IGNORECASE,
)
_BEFORE = re.compile(r"\b(?:ahead of|prior to|before)\b", re.IGNORECASE)
_BECAUSE = re.compile(
    r"\b(?:because|due to|caused by|on fears of|on concerns|driven by|"
    r"prompted by|triggered by|as a result|amid|weighs? on|as|after)\b", re.I)
_CAUSAL_ZH = re.compile(r"受[^。；\n]{1,40}(?:影响|拖累|推动)|由于|导致|引发|^因")


def _quantities(text: str) -> dict[str, set[Decimal]]:
    """Group percentages apart from scaled amounts and never compare to dates."""
    values = {"percent": set(), "amount": set()}
    for match in _QUANTITY.finditer(unicodedata.normalize("NFKC", text)):
        num = match["num"].replace(",", "")
        fraction = match["decimal"] or ""
        if len(num) + len(fraction) > 24:
            continue
        value = Decimal(num + "." + (fraction or "0"))
        if match["percent"]:
            values["percent"].add(value)
        else:
            scale = (match["scale"] or match["zh"]).lower()
            values["amount"].add(value.scaleb(_SCALE[scale]))
    return values


def numeric_issue(source: str, output: str) -> bool:
    """Flag a single unmatched pair differing by an exact power of ten.

    E.g. 4.1 billion ↔ 41 亿 is valid, but 4.1 亿 is off by 10×. Mixed
    figures, legitimate rounding and ordinary numbers are otherwise left alone.
    """
    if not source or not output or not any(c.isdecimal() for c in output):
        return False
    before, after = _quantities(source), _quantities(output)
    for kind, originals in before.items():
        missing, added = originals - after[kind], after[kind] - originals
        if len(missing) != 1 or len(added) != 1:
            continue
        a, b = missing.pop(), added.pop()
        if a and b and a.scaleb(-a.adjusted()) == b.scaleb(-b.adjusted()):
            return True
    return False


def translation_issue(source: str, output: str) -> bool:
    """Also catch a temporal relationship translated as an unsupported cause."""
    if not source or not output:
        return False
    if (_BEFORE.search(source) and not _BECAUSE.search(source)
            and _CAUSAL_ZH.search(output) and "前" not in output):
        return True
    return numeric_issue(source, output)


def safe_translation(source: str, output: str, fallback: str = "") -> str:
    """Render a usable translation or a conservative fallback without DB writes."""
    if not isinstance(output, str) or not output.strip() or translation_issue(source, output):
        return fallback
    return output.strip()


def safe_pick_reason(title: str, abstract: str, reason: str) -> str:
    """Only check material that was available to the paper selector."""
    source = f"{title} {(abstract or '')[:200]}"
    if (not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 60
            or translation_issue(source, reason)
            or (re.search(r"\d", reason) and not re.search(r"\d", source))):
        return "推荐理由需核对，请以原题和论文为准。"
    return reason.strip()


def batch_schema(*columns: str, key: str = "items", **extra: dict) -> dict:
    """Provider-neutral JSON Schema for the project's flat batches."""
    fields = {name: {"type": "string"} for name in ("id", *columns)}
    fields.update(extra)
    item = {"type": "object", "properties": fields,
            "required": list(fields), "additionalProperties": False}
    return {"type": "object", "properties": {key: {"type": "array", "items": item}},
            "required": [key], "additionalProperties": False}


def response_blocked(result) -> bool:
    """Reject filtered/refused answers without spending a second request.

    In a long translation batch a length stop may still leave complete rows.
    Only independent rows can be salvaged, never an atomic list of picks.
    """
    reason = (getattr(result, "finish_reason", None) or "").lower()
    return reason in {"content_filter", "safety", "refusal", "blocked", "recitation",
                      "prohibited_content", "blocklist", "spii"}
