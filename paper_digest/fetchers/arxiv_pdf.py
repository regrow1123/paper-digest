"""Download an arXiv PDF and extract text for the Pass-2 detail summary."""
from __future__ import annotations

import logging
import time
from pathlib import Path

import requests

log = logging.getLogger(__name__)

PDF_URL = "https://arxiv.org/pdf/{arxiv_id}"


def download_pdf(arxiv_id: str, out_path: Path, user_agent: str, interval_sec: float = 3.5) -> Path:
    url = PDF_URL.format(arxiv_id=arxiv_id)
    with requests.get(url, headers={"User-Agent": user_agent}, timeout=60, stream=True) as r:
        r.raise_for_status()
        with open(out_path, "wb") as f:
            for chunk in r.iter_content(8192):
                f.write(chunk)
    time.sleep(interval_sec)
    return out_path


def archive_pdf(
    arxiv_id: str,
    published: str,
    archive_root: Path,
    user_agent: str,
    interval_sec: float = 3.5,
) -> Path | None:
    """Download PDF into {archive_root}/{YYYY}/{MM}/{arxiv_id}.pdf if not present.

    `published` is "YYYY-MM-DD"; used to partition storage for easy browsing.
    Returns the absolute path on success, None on failure (caller logs).
    """
    if not published or len(published) < 7:
        yyyy, mm = "unknown", "unknown"
    else:
        yyyy, mm = published[:4], published[5:7]
    out_dir = archive_root / yyyy / mm
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{arxiv_id}.pdf"
    if out_path.exists() and out_path.stat().st_size > 0:
        return out_path
    try:
        download_pdf(arxiv_id, out_path, user_agent, interval_sec)
    except Exception as exc:
        log.warning("archive_pdf failed for %s: %s", arxiv_id, exc)
        if out_path.exists() and out_path.stat().st_size == 0:
            out_path.unlink()
        return None
    return out_path


def extract_text(pdf_path: Path, max_chars: int) -> str:
    pdf_path = Path(pdf_path)
    text = ""
    try:
        from pdfminer.high_level import extract_text as pm_extract
        text = pm_extract(str(pdf_path)) or ""
    except Exception as exc:
        log.warning("pdfminer failed on %s: %s; trying pypdf", pdf_path.name, exc)
    if not text.strip():
        try:
            from pypdf import PdfReader
            reader = PdfReader(str(pdf_path))
            text = "\n".join((p.extract_text() or "") for p in reader.pages)
        except Exception as exc:
            log.warning("pypdf failed on %s: %s", pdf_path.name, exc)
            return ""
    text = text.strip()
    if len(text) > max_chars:
        text = text[:max_chars] + "\n...(truncated)"
    return text
