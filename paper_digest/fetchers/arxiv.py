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


def _get(url: str, user_agent: str, interval_sec: float) -> str:
    resp = requests.get(url, headers={"User-Agent": user_agent}, timeout=30)
    resp.raise_for_status()
    time.sleep(interval_sec)
    return resp.text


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
