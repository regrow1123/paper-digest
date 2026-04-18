"""arXiv API fetcher.

Two entry points:
  - fetch_recent(categories, keywords, since_iso, ua) — keyword-broad search
      restricted to given categories, sorted by submittedDate desc.
  - fetch_by_ids(ids, ua) — resolve full metadata for a list of arxiv_ids
      (used for Hugging Face Daily Papers hydration).

Output: list[ArxivPaper]. Respect 3s+ rate-limit between requests.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from xml.etree import ElementTree as ET

import requests

log = logging.getLogger(__name__)

BASE_URL = "https://export.arxiv.org/api/query"
NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
}


@dataclass
class ArxivPaper:
    arxiv_id: str            # without version suffix, e.g. "2604.14626"
    title: str
    authors: str             # comma-separated
    published: str           # YYYY-MM-DD
    abstract: str
    url: str                 # abstract page
    pdf_url: str
    primary_category: str
    source: str = "arxiv"


def _strip_version(arxiv_id: str) -> str:
    return re.sub(r"v\d+$", "", arxiv_id)


def _parse_feed(xml: str) -> list[ArxivPaper]:
    root = ET.fromstring(xml)
    papers: list[ArxivPaper] = []
    for entry in root.findall("atom:entry", NS):
        id_el = entry.find("atom:id", NS)
        if id_el is None or id_el.text is None:
            continue
        arxiv_id_full = id_el.text.rsplit("/", 1)[-1]
        arxiv_id = _strip_version(arxiv_id_full)
        title = (entry.findtext("atom:title", default="", namespaces=NS) or "").strip()
        summary = (entry.findtext("atom:summary", default="", namespaces=NS) or "").strip()
        published = (entry.findtext("atom:published", default="", namespaces=NS) or "")[:10]
        authors = [
            (a.findtext("atom:name", namespaces=NS) or "").strip()
            for a in entry.findall("atom:author", NS)
        ]
        authors_str = ", ".join(a for a in authors if a)
        pdf_url = ""
        abs_url = f"https://arxiv.org/abs/{arxiv_id}"
        for link in entry.findall("atom:link", NS):
            if link.get("type") == "application/pdf":
                pdf_url = link.get("href", "")
        if not pdf_url:
            pdf_url = f"https://arxiv.org/pdf/{arxiv_id}"
        primary = ""
        pc = entry.find("arxiv:primary_category", NS)
        if pc is not None:
            primary = pc.get("term", "") or ""
        papers.append(
            ArxivPaper(
                arxiv_id=arxiv_id,
                title=re.sub(r"\s+", " ", title),
                authors=authors_str,
                published=published,
                abstract=re.sub(r"\s+", " ", summary),
                url=abs_url,
                pdf_url=pdf_url,
                primary_category=primary,
            )
        )
    return papers


def _get(url: str, user_agent: str, interval_sec: float, timeout: int = 120) -> str:
    last_exc: Exception | None = None
    for attempt in range(4):
        try:
            resp = requests.get(url, headers={"User-Agent": user_agent}, timeout=timeout)
            if resp.status_code == 429:
                raise requests.exceptions.HTTPError(
                    f"429 rate limited", response=resp,
                )
            resp.raise_for_status()
            time.sleep(interval_sec)
            return resp.text
        except (
            requests.exceptions.ReadTimeout,
            requests.exceptions.ConnectionError,
            requests.exceptions.HTTPError,
        ) as exc:
            last_exc = exc
            # Longer baseline for rate limits; arxiv typically clears in 1–3 min.
            base = 30.0 if "429" in str(exc) else interval_sec
            backoff = base * (2 ** attempt)
            log.warning("arxiv request failed (attempt %d): %s; sleeping %.1fs", attempt + 1, exc, backoff)
            time.sleep(backoff)
    raise RuntimeError(f"arxiv request failed after 4 attempts: {last_exc}")


def _build_search_query(categories: list[str], keywords: list[str]) -> str:
    cat = " OR ".join(f"cat:{c}" for c in categories)
    if not keywords:
        return f"({cat})"
    kw = " OR ".join(f'all:"{k}"' for k in keywords)
    return f"({cat}) AND ({kw})"


def fetch_recent(
    categories: list[str],
    keywords: list[str],
    since: datetime,
    user_agent: str,
    max_results: int = 100,
    interval_sec: float = 3.5,
) -> list[ArxivPaper]:
    """Search arxiv for recent papers in categories matching any keyword; filter by submittedDate >= since."""
    query = _build_search_query(categories, keywords)
    params = {
        "search_query": query,
        "sortBy": "submittedDate",
        "sortOrder": "descending",
        "max_results": str(max_results),
        "start": "0",
    }
    url = BASE_URL + "?" + "&".join(f"{k}={requests.utils.quote(v)}" for k, v in params.items())
    log.info("arxiv: GET %s", url)
    xml = _get(url, user_agent, interval_sec)
    papers = _parse_feed(xml)
    # post-filter by published date
    cutoff = since.astimezone(timezone.utc).date().isoformat()
    return [p for p in papers if p.published >= cutoff]


def fetch_range(
    categories: list[str],
    keywords: list[str],
    since: datetime,
    until: datetime,
    user_agent: str,
    max_total: int = 2000,
    per_request: int = 100,
    interval_sec: float = 3.5,
) -> list[ArxivPaper]:
    """Paginated search within a submittedDate range. Used for bulk seeding."""
    since_str = since.astimezone(timezone.utc).strftime("%Y%m%d0000")
    until_str = until.astimezone(timezone.utc).strftime("%Y%m%d2359")
    base_query = _build_search_query(categories, keywords)
    query = f"{base_query} AND submittedDate:[{since_str} TO {until_str}]"
    collected: dict[str, ArxivPaper] = {}
    start = 0
    while len(collected) < max_total:
        params = {
            "search_query": query,
            "sortBy": "submittedDate",
            "sortOrder": "descending",
            "max_results": str(min(per_request, max_total - len(collected))),
            "start": str(start),
        }
        url = BASE_URL + "?" + "&".join(f"{k}={requests.utils.quote(v)}" for k, v in params.items())
        log.info("arxiv fetch_range: start=%d (collected %d)", start, len(collected))
        xml = _get(url, user_agent, interval_sec)
        batch = _parse_feed(xml)
        if not batch:
            break
        added_this_batch = 0
        for p in batch:
            if p.arxiv_id not in collected:
                collected[p.arxiv_id] = p
                added_this_batch += 1
        # Stop if arxiv returned a partial page or no new ids
        if len(batch) < int(params["max_results"]) or added_this_batch == 0:
            break
        start += per_request
    return list(collected.values())


def fetch_by_ids(
    ids: list[str],
    user_agent: str,
    interval_sec: float = 3.5,
    batch_size: int = 50,
) -> list[ArxivPaper]:
    """Resolve metadata for a list of arxiv_ids (used to hydrate HF Daily Papers)."""
    if not ids:
        return []
    ids = [_strip_version(i) for i in ids]
    papers: list[ArxivPaper] = []
    for i in range(0, len(ids), batch_size):
        batch = ids[i:i + batch_size]
        id_list = ",".join(batch)
        url = f"{BASE_URL}?id_list={id_list}&max_results={len(batch)}"
        log.info("arxiv: id_list batch %d (%d ids)", i // batch_size, len(batch))
        xml = _get(url, user_agent, interval_sec)
        papers.extend(_parse_feed(xml))
    return papers
