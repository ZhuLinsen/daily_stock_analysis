"""Expose the local news evidence already stored with a DSA analysis report."""

import re
from datetime import date
from urllib.parse import urlsplit


_HEADER = re.compile(r"## 本地资讯证据池（.+）")
_ROW = re.compile(r"([1-9][0-9]*)\. (.+)")
_PUBLISHED_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ].+)?")
_SUMMARY_PREFIX = "   摘要："
_URL_PREFIX = "   来源："
_MAX_URL_LENGTH = 2048
_MAX_TITLE_LENGTH = 300
_MAX_SNIPPET_LENGTH = 200


def _web_url(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    url = value.strip()
    if len(url) > _MAX_URL_LENGTH or "\\" in url:
        return ""
    if any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in url):
        return ""
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
            return ""
        if parsed.port == 0:
            return ""
    except ValueError:
        return ""
    return url


def _publication_date(value: str) -> str:
    if not _PUBLISHED_DATE.fullmatch(value):
        return ""
    try:
        return date.fromisoformat(value[:10]).isoformat()
    except ValueError:
        return ""


def _saved_evidence(news_content: str | None):
    if not isinstance(news_content, str):
        return

    lines = iter(news_content.splitlines())
    if not any(_HEADER.fullmatch(line) for line in lines):
        return

    line = next(lines, "")
    expected = 1
    while match := _ROW.fullmatch(line):
        if match.group(1) != str(expected):
            break
        expected += 1
        title, marker, metadata = match.group(2).rpartition("（")
        summary = ""
        url = ""
        line = next(lines, "")
        if line.startswith(_SUMMARY_PREFIX):
            summary = line.removeprefix(_SUMMARY_PREFIX).strip()
            line = next(lines, "")
        if line.startswith(_URL_PREFIX):
            url = _web_url(line.removeprefix(_URL_PREFIX))
            line = next(lines, "")

        title = title.strip()
        if not marker or not title or not metadata.endswith("）"):
            continue
        source, separator, published = metadata[:-1].partition(" / ")
        published = _publication_date(published) if separator else ""
        attribution = " · ".join(part for part in (source.strip(), published) if part)
        snippet = " — ".join(part for part in (attribution, summary) if part)
        if len(snippet) > _MAX_SNIPPET_LENGTH:
            snippet = snippet[:_MAX_SNIPPET_LENGTH - 1].rstrip() + "…"
        yield {"title": title[:_MAX_TITLE_LENGTH], "snippet": snippet, "url": url}


def merge_report_news(record, original: list[dict[str, str]], limit: int) -> list[dict[str, str]]:
    if limit < 1:
        return []

    existing = [{**item, "url": _web_url(item.get("url"))} for item in original]
    if getattr(record, "report_type", None) == "market_review":
        return existing[:limit]
    local = list(_saved_evidence(getattr(record, "news_content", None)))
    if not local:
        return existing[:limit]

    items = []
    seen = set()
    for item in (*local, *existing):
        if url := item["url"]:
            parsed = urlsplit(url)
            key = (parsed.netloc.lower(), parsed.path or "/", parsed.query)
        else:
            key = (item.get("title", "").casefold(), item.get("snippet", ""))
        if key in seen:
            continue
        seen.add(key)
        items.append(item)
        if len(items) >= limit:
            break
    return items
