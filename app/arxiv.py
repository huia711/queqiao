from __future__ import annotations

import asyncio
import html
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx

NEW_STYLE_ID = re.compile(r"(?<![\d.])(\d{4}\.\d{4,5})(v\d+)?(?!\d)")
OLD_STYLE_ID = re.compile(r"(?<![A-Za-z])([a-z][a-z\-]+(?:\.[A-Z]{2})?/\d{7})(v\d+)?")
ATOM = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
USER_AGENT = "queqiao/0.2 (self-hosted paper translator)"
MAX_DOWNLOAD_BYTES = 300 * 1024 * 1024
API_URL = "https://export.arxiv.org/api/query"
ABS_URL = "https://arxiv.org/abs/{}"
# arXiv asks API clients to wait about 3 seconds between requests; all queries share this gate.
API_INTERVAL = 3.0
_api_lock = asyncio.Lock()
_api_last = 0.0
# A brief network drop or an arXiv rate limit (429/503) should not fail a whole translation job.
RETRY_DELAYS = (3, 10, 25)
RETRY_STATUS = {429, 500, 502, 503, 504}
MAX_RETRY_AFTER = 60
META_TAG = re.compile(r'<meta\s+(?:name|property)="([^"]+)"\s+content="([^"]*)"', re.IGNORECASE)
PRIMARY_SUBJECT = re.compile(r'primary-subject">[^<]*\(([^()<]+)\)')


def _retryable(exc: Exception) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in RETRY_STATUS


def _retry_delay(exc: Exception, default: float) -> float:
    """Honour Retry-After from a rate-limited response, otherwise use the backoff schedule."""
    if isinstance(exc, httpx.HTTPStatusError):
        value = exc.response.headers.get("retry-after", "")
        if value.isdigit():
            return min(max(int(value), default), MAX_RETRY_AFTER)
    return default


class ArxivError(RuntimeError):
    pass


def parse_arxiv_id(text: str) -> str | None:
    text = (text or "").strip()
    match = NEW_STYLE_ID.search(text)
    if match:
        return match.group(1) + (match.group(2) or "")
    match = OLD_STYLE_ID.search(text)
    if match:
        return match.group(1) + (match.group(2) or "")
    return None


def base_id(arxiv_id: str) -> str:
    return re.sub(r"v\d+$", "", arxiv_id)


def http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT},
        timeout=httpx.Timeout(90, connect=15),
        follow_redirects=True,
    )


def parse_entry(entry: ET.Element) -> dict | None:
    entry_id = (entry.findtext("a:id", default="", namespaces=ATOM) or "").strip()
    if "/abs/" not in entry_id:
        return None
    resolved = entry_id.split("/abs/", 1)[1]
    primary = entry.find("arxiv:primary_category", ATOM)
    return {
        "arxiv_id": resolved,
        "title": " ".join((entry.findtext("a:title", default="", namespaces=ATOM) or "").split()),
        "authors": [
            " ".join((author.findtext("a:name", default="", namespaces=ATOM) or "").split())
            for author in entry.findall("a:author", ATOM)
        ],
        "abstract": " ".join((entry.findtext("a:summary", default="", namespaces=ATOM) or "").split()),
        "published": (entry.findtext("a:published", default="", namespaces=ATOM) or "")[:10],
        "updated": (entry.findtext("a:updated", default="", namespaces=ATOM) or "")[:10],
        "category": primary.get("term") if primary is not None else "",
        "abs_url": f"https://arxiv.org/abs/{resolved}",
    }


async def api_query(client: httpx.AsyncClient, params: dict) -> tuple[list[dict], int]:
    """Call the arXiv Atom API (rate limited); returns entries and the total hit count."""
    global _api_last
    for delay in (*RETRY_DELAYS, None):
        try:
            async with _api_lock:
                wait = API_INTERVAL - (time.monotonic() - _api_last)
                if wait > 0:
                    await asyncio.sleep(wait)
                try:
                    response = await client.get(API_URL, params=params)
                finally:
                    _api_last = time.monotonic()
            response.raise_for_status()
            break
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            if delay is None or not _retryable(exc):
                raise
            await asyncio.sleep(_retry_delay(exc, delay))
    root = ET.fromstring(response.content)
    total_text = root.findtext("{http://a9.com/-/spec/opensearch/1.1/}totalResults") or "0"
    entries = [item for item in (parse_entry(entry) for entry in root.findall("a:entry", ATOM)) if item]
    return entries, int(total_text) if total_text.isdigit() else len(entries)


def _abs_date(value: str) -> str:
    return value.strip().replace("/", "-")[:10]


def _abs_author(name: str) -> str:
    """citation_author is "Last, First"; the API (and the rest of Queqiao) uses "First Last"."""
    last, _, first = name.partition(",")
    return " ".join(f"{first.strip()} {last.strip()}".split()) if first else " ".join(name.split())


def parse_abs_page(page: str, requested: str) -> dict | None:
    tags: dict[str, list[str]] = {}
    for name, content in META_TAG.findall(page):
        tags.setdefault(name.lower(), []).append(html.unescape(content))
    title = " ".join((tags.get("citation_title") or [""])[0].split())
    if not title:
        return None
    resolved = requested
    for url in tags.get("og:url", []):
        if "/abs/" in url:
            candidate = parse_arxiv_id(url.split("/abs/", 1)[1])
            if candidate and base_id(candidate) == base_id(requested):
                resolved = candidate
    primary = PRIMARY_SUBJECT.search(page)
    published = _abs_date((tags.get("citation_date") or [""])[0])
    return {
        "arxiv_id": resolved,
        "title": title,
        "authors": [_abs_author(name) for name in tags.get("citation_author", [])],
        "abstract": " ".join((tags.get("citation_abstract") or [""])[0].split()),
        "published": published,
        "updated": _abs_date((tags.get("citation_online_date") or [published])[0]),
        "category": primary.group(1).strip() if primary else "",
        "abs_url": f"https://arxiv.org/abs/{resolved}",
    }


async def fetch_abs_metadata(client: httpx.AsyncClient, arxiv_id: str) -> dict:
    """Metadata from the abstract page, used when the export API is rate limited or down."""
    for delay in (*RETRY_DELAYS, None):
        try:
            response = await client.get(ABS_URL.format(arxiv_id))
            if response.status_code == 404:
                raise ArxivError(f"未找到 arXiv 论文 {arxiv_id}")
            response.raise_for_status()
            break
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            if delay is None or not _retryable(exc):
                raise
            await asyncio.sleep(_retry_delay(exc, delay))
    meta = parse_abs_page(response.text, arxiv_id)
    if not meta:
        raise ArxivError(f"无法从 arXiv 摘要页读取论文信息：{arxiv_id}")
    return meta


async def fetch_metadata(client: httpx.AsyncClient, arxiv_id: str) -> dict:
    try:
        entries, _ = await api_query(client, {"id_list": arxiv_id, "max_results": 1})
    except httpx.HTTPError:
        entries = []
    if entries:
        return entries[0]
    return await fetch_abs_metadata(client, arxiv_id)


async def fetch_many(client: httpx.AsyncClient, ids: list[str]) -> dict[str, dict]:
    """Metadata for many IDs, keyed by the base ID (without version)."""
    found: dict[str, dict] = {}
    unique = list(dict.fromkeys(base_id(item) for item in ids if item))
    for start in range(0, len(unique), 50):
        chunk = unique[start : start + 50]
        entries, _ = await api_query(client, {"id_list": ",".join(chunk), "max_results": len(chunk)})
        for entry in entries:
            found[base_id(entry["arxiv_id"])] = entry
    return found


async def search(
    client: httpx.AsyncClient, query: str, max_results: int = 10, sort: str = "relevance", start: int = 0
) -> tuple[list[dict], int]:
    params = {
        "search_query": query,
        "max_results": max_results,
        "start": start,
        "sortBy": sort,
        "sortOrder": "descending",
    }
    return await api_query(client, params)


async def download(client: httpx.AsyncClient, url: str, dest: Path) -> str:
    for delay in (*RETRY_DELAYS, None):
        try:
            return await _download_once(client, url, dest)
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            if delay is None or not _retryable(exc):
                raise
            await asyncio.sleep(_retry_delay(exc, delay))
    raise ArxivError(f"下载失败：{url}")


async def _download_once(client: httpx.AsyncClient, url: str, dest: Path) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    total = 0
    async with client.stream("GET", url) as response:
        if response.status_code == 404:
            raise ArxivError(f"arXiv 返回 404：{url}")
        response.raise_for_status()
        content_type = response.headers.get("content-type", "")
        with tmp.open("wb") as handle:
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    raise ArxivError("下载内容超过 300MB，已停止")
                handle.write(chunk)
    tmp.replace(dest)
    return content_type
