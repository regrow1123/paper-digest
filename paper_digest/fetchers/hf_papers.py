"""Hugging Face Daily Papers fetcher.

No official API. We scrape https://huggingface.co/papers/date/{YYYY-MM-DD}
for arXiv IDs only; full metadata is later resolved via arxiv.fetch_by_ids.

HF embeds the SPA data inside large data-props JSON attributes, which makes
direct parsing brittle. A pragmatic approach: regex-extract every /papers/{id}
link — the page surfaces each daily paper's arXiv id multiple times.
"""
from __future__ import annotations

import logging
import re

import requests

log = logging.getLogger(__name__)

BASE_URL = "https://huggingface.co/papers/date/{date}"
ARXIV_ID_RE = re.compile(r"/papers/(\d{4}\.\d{4,5})")


def fetch_daily_arxiv_ids(date: str, user_agent: str) -> list[str]:
    """Return a deduplicated list of arxiv_ids featured on HF Daily Papers for `date`."""
    url = BASE_URL.format(date=date)
    resp = requests.get(url, headers={"User-Agent": user_agent}, timeout=30)
    if resp.status_code == 404:
        log.info("hf_papers: no daily page for %s", date)
        return []
    resp.raise_for_status()
    ids = ARXIV_ID_RE.findall(resp.text)
    # preserve first-seen order, dedupe
    seen: set[str] = set()
    unique: list[str] = []
    for i in ids:
        if i not in seen:
            seen.add(i)
            unique.append(i)
    log.info("hf_papers: %s → %d unique arxiv ids", date, len(unique))
    return unique


def parse_arxiv_ids(html: str) -> list[str]:
    """Pure function for unit tests — extract unique arxiv_ids from HF page HTML."""
    ids = ARXIV_ID_RE.findall(html)
    seen: set[str] = set()
    unique: list[str] = []
    for i in ids:
        if i not in seen:
            seen.add(i)
            unique.append(i)
    return unique
