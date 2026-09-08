"""Shared validation for source excerpts; site descriptions are not article content."""
import re

GOOGLE_NEWS_DESCRIPTION = (
    "Comprehensive up-to-date news coverage, aggregated from sources all over the world by Google News."
)


def clean_news_excerpt(text: str) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    if text.casefold().rstrip(".") == GOOGLE_NEWS_DESCRIPTION.casefold().rstrip("."):
        return ""
    return text
