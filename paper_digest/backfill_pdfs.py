"""One-off CLI: archive PDFs for queue rows that have no pdf_path yet.

Usage:
    python -m paper_digest.backfill_pdfs
"""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import yaml
from dotenv import load_dotenv

from paper_digest.fetchers import arxiv_pdf
from paper_digest.queue import PaperQueue

PROJECT_DIR = Path(__file__).resolve().parent.parent


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    log = logging.getLogger("backfill_pdfs")
    load_dotenv(PROJECT_DIR / ".env")
    with open(PROJECT_DIR / "config.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    ua = os.environ.get("ARXIV_UA", "paper-digest/0.1 (+personal-use)")
    archive_root = Path(cfg["nas_report_dir"]) / "pdfs"
    interval = cfg["arxiv"]["request_interval_sec"]

    q = PaperQueue(PROJECT_DIR / cfg["queue_db"])
    missing = q.entries_missing_pdf()
    log.info("backfill: %d entries missing pdf_path", len(missing))
    ok = 0
    for e in missing:
        p = arxiv_pdf.archive_pdf(
            arxiv_id=e.arxiv_id,
            published=e.published,
            archive_root=archive_root,
            user_agent=ua,
            interval_sec=interval,
        )
        if p:
            q.set_pdf_path(e.arxiv_id, str(p))
            ok += 1
            log.info("  ✓ %s → %s", e.arxiv_id, p)
        else:
            log.warning("  ✗ %s (skipped)", e.arxiv_id)
    log.info("backfill done: %d/%d archived", ok, len(missing))
    q.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
