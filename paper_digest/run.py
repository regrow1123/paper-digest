"""paper-digest orchestrator.

Pipeline:
  1. arxiv + hf_papers fetchers → inbox/{date}/candidates/*.txt (abstracts)
  2. claude -p (scoring) → JSON array
  3. queue.add_batch + purge_expired
  4. queue.pop_top_unsent → Top-1
  5. download arxiv PDF → text → inbox/{date}/top1_{id}.txt
  6. claude -p (detail) → write NAS markdown + return telegram card
  7. telegram.send + queue.mark_sent

Usage:
    python -m paper_digest.run               # today (KST)
    python -m paper_digest.run --date 2026-04-17
    python -m paper_digest.run --dry-run     # no Telegram, in-memory queue, NAS → ./out
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import zoneinfo
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml
from dotenv import load_dotenv

from paper_digest.fetchers import arxiv, arxiv_pdf, hf_papers
from paper_digest.queue import PaperQueue
from paper_digest.summarize import summarize_detail, summarize_scoring
from paper_digest.telegram import TelegramConfig, send

PROJECT_DIR = Path(__file__).resolve().parent.parent
KST = zoneinfo.ZoneInfo("Asia/Seoul")


def setup_logging(date: str) -> logging.Logger:
    logs_dir = PROJECT_DIR / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / f"{date}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8"), logging.StreamHandler(sys.stdout)],
        force=True,
    )
    return logging.getLogger("paper_digest")


def load_config() -> dict:
    with open(PROJECT_DIR / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _yaml_front_matter(paper: arxiv.ArxivPaper) -> str:
    fields = {
        "arxiv_id": paper.arxiv_id,
        "title": paper.title,
        "authors": paper.authors,
        "published": paper.published,
        "url": paper.url,
        "pdf_url": paper.pdf_url,
        "primary_category": paper.primary_category,
        "source": paper.source,
    }
    lines = ["---"]
    for k, v in fields.items():
        s = str(v).replace("\n", " ").strip()
        lines.append(f'{k}: "{s}"')
    lines.append("---")
    return "\n".join(lines)


def gather_candidates(date: str, cfg: dict, since: datetime, log: logging.Logger) -> list[arxiv.ArxivPaper]:
    """Run both fetchers, dedupe by arxiv_id."""
    ua = os.environ.get("ARXIV_UA", "paper-digest/0.1 (+personal-use)")
    papers: dict[str, arxiv.ArxivPaper] = {}

    if cfg["arxiv"]["enabled"]:
        try:
            found = arxiv.fetch_recent(
                categories=cfg["arxiv"]["categories"],
                keywords=cfg["arxiv"]["keywords"],
                since=since,
                user_agent=ua,
                max_results=cfg["arxiv"]["max_results_per_request"],
                interval_sec=cfg["arxiv"]["request_interval_sec"],
            )
            for p in found:
                papers.setdefault(p.arxiv_id, p)
            log.info("arxiv: %d papers (cumulative %d)", len(found), len(papers))
        except Exception as exc:
            log.exception("arxiv fetch failed: %s", exc)

    if cfg["hf_papers"]["enabled"]:
        try:
            hf_ids = hf_papers.fetch_daily_arxiv_ids(date, cfg["hf_papers"]["user_agent"])
            new_ids = [i for i in hf_ids if i not in papers]
            if new_ids:
                hydrated = arxiv.fetch_by_ids(
                    new_ids,
                    user_agent=ua,
                    interval_sec=cfg["arxiv"]["request_interval_sec"],
                )
                for p in hydrated:
                    p.source = "hf_papers"
                    papers.setdefault(p.arxiv_id, p)
            log.info("hf_papers: %d new ids hydrated (cumulative %d)", len(new_ids), len(papers))
        except Exception as exc:
            log.exception("hf_papers fetch failed: %s", exc)

    return list(papers.values())


def write_candidate_files(papers: list[arxiv.ArxivPaper], inbox_day: Path) -> int:
    candidates_dir = inbox_day / "candidates"
    candidates_dir.mkdir(parents=True, exist_ok=True)
    for p in papers:
        path = candidates_dir / f"paper_{p.arxiv_id}.txt"
        if path.exists():
            continue
        content = _yaml_front_matter(p) + "\n\n" + p.abstract.strip() + "\n"
        path.write_text(content, encoding="utf-8")
    return sum(1 for p in papers if (candidates_dir / f"paper_{p.arxiv_id}.txt").exists())


def run(date: str, dry_run: bool) -> int:
    log = setup_logging(date)
    load_dotenv(PROJECT_DIR / ".env")
    cfg = load_config()
    since = datetime.now(timezone.utc) - timedelta(hours=cfg["arxiv"]["lookback_hours"])
    inbox_day = PROJECT_DIR / "inbox" / date
    inbox_day.mkdir(parents=True, exist_ok=True)

    nas_dir = PROJECT_DIR / "out" if dry_run else Path(cfg["nas_report_dir"])

    # Open queue first so we can filter out papers that were already scored
    # in a previous run. Re-scoring is wasted Claude spend (and the INSERT OR
    # IGNORE in add_batch would drop the result anyway).
    db_path = ":memory:" if dry_run else str(PROJECT_DIR / cfg["queue_db"])
    q = PaperQueue(db_path)
    if dry_run and (PROJECT_DIR / cfg["queue_db"]).exists():
        import sqlite3
        src = sqlite3.connect(str(PROJECT_DIR / cfg["queue_db"]))
        src.backup(q.conn)
        src.close()

    # 1. Gather candidates, then drop ones already in the queue
    all_candidates = gather_candidates(date, cfg, since, log)
    existing = q.existing_ids()
    candidates = [p for p in all_candidates if p.arxiv_id not in existing]
    log.info(
        "candidates: %d fetched, %d already in queue (skipped), %d new to score",
        len(all_candidates), len(all_candidates) - len(candidates), len(candidates),
    )
    written = write_candidate_files(candidates, inbox_day)
    log.info("wrote %d candidate files to inbox/%s/candidates/", written, date)

    # 2. Pass 1 scoring — only on genuinely new candidates
    entries: list[dict] = []
    scoring_usage = {}
    if candidates:
        entries, scoring_usage = summarize_scoring(
            date=date,
            project_dir=PROJECT_DIR,
            claude_cli=cfg["claude"]["cli_path"],
            allowed_tools=cfg["claude"]["allowed_tools"],
            permission_mode=cfg["claude"]["permission_mode"],
            timeout_sec=cfg["claude"]["scoring_timeout_sec"],
            max_budget_usd=cfg["claude"].get("max_budget_usd"),
        )
    log.info("scoring: %d scored entries, usage=%s", len(entries), scoring_usage)

    # Backfill abstract (Claude JSON may omit it) from the candidate texts
    abs_map = {p.arxiv_id: p.abstract for p in candidates}
    pub_map = {p.arxiv_id: p.published for p in candidates}
    for e in entries:
        e.setdefault("abstract", abs_map.get(e.get("arxiv_id", ""), ""))
        e.setdefault("published", pub_map.get(e.get("arxiv_id", ""), ""))

    # 2.5 Archive each new paper's PDF to NAS for durable access (URL decay protection)
    ua = os.environ.get("ARXIV_UA", "paper-digest/0.1 (+personal-use)")
    archive_root = Path(cfg["nas_report_dir"]) / "pdfs"
    if dry_run:
        archive_root = PROJECT_DIR / "out" / "pdfs"
    archive_interval = cfg["arxiv"]["request_interval_sec"]
    archived = 0
    for e in entries:
        pdf_path = arxiv_pdf.archive_pdf(
            arxiv_id=e["arxiv_id"],
            published=e.get("published", ""),
            archive_root=archive_root,
            user_agent=ua,
            interval_sec=archive_interval,
        )
        e["pdf_path"] = str(pdf_path) if pdf_path else ""
        if pdf_path:
            archived += 1
    log.info("archive: %d/%d PDFs stored under %s", archived, len(entries), archive_root)

    # 3. Queue update
    inserted = q.add_batch(entries)
    purged = q.purge_expired(cfg["queue_expire_days"])
    log.info("queue: +%d inserted, -%d purged, stats=%s", inserted, purged, q.stats())

    # 4. Top-1 selection
    top = q.pop_top_unsent()
    if top is None:
        log.warning("queue empty after scoring; nothing to send today")
        q.close()
        return 0
    log.info("top-1: %s score=%d title=%r", top.arxiv_id, top.score, top.title[:60])

    # 5. Text extraction — prefer locally archived PDF; fall back to live fetch.
    top1_filename = f"top1_{top.arxiv_id}.txt"
    top1_path = inbox_day / top1_filename
    body = ""
    local_pdf = Path(top.pdf_path) if top.pdf_path else None
    if local_pdf and local_pdf.exists():
        try:
            body = arxiv_pdf.extract_text(local_pdf, cfg["pdf"]["max_text_chars"])
            log.info("extract: from archived PDF %s", local_pdf)
        except Exception as exc:
            log.warning("archived PDF extract failed: %s", exc)
    if not body:
        try:
            pdf_tmp = inbox_day / f".{top.arxiv_id}.pdf"
            arxiv_pdf.download_pdf(top.arxiv_id, pdf_tmp, ua, cfg["arxiv"]["request_interval_sec"])
            body = arxiv_pdf.extract_text(pdf_tmp, cfg["pdf"]["max_text_chars"])
            pdf_tmp.unlink(missing_ok=True)
            log.info("extract: from live fetch (no archived copy)")
        except Exception as exc:
            log.warning("PDF fetch/extract failed for %s: %s", top.arxiv_id, exc)
            body = "(PDF 추출 실패 — abstract 만 사용)"
    header = (
        f"---\n"
        f'arxiv_id: "{top.arxiv_id}"\n'
        f'title: "{top.title}"\n'
        f'authors: "{top.authors}"\n'
        f'published: "{top.published}"\n'
        f'url: "{top.url}"\n'
        f'score: {top.score}\n'
        f'one_liner: "{top.one_liner}"\n'
        f'why: "{top.why}"\n'
        f'tags: {top.tags}\n'
        f"---\n\n"
        f"# Abstract\n{top.abstract}\n\n# Body\n{body}\n"
    )
    top1_path.write_text(header, encoding="utf-8")

    # 6. Pass 2 detail
    yyyy, mm, _ = date.split("-")
    detail_path = nas_dir / yyyy / mm / f"{date}.md"
    stats = q.stats()
    today_new = inserted  # new entries added this run
    card, detail_usage = summarize_detail(
        date=date,
        arxiv_id=top.arxiv_id,
        top1_filename=top1_filename,
        detail_path=detail_path,
        queue_pending=max(stats["pending"] - 1, 0),  # after today's send
        today_new=today_new,
        project_dir=PROJECT_DIR,
        claude_cli=cfg["claude"]["cli_path"],
        allowed_tools=cfg["claude"]["allowed_tools"],
        permission_mode=cfg["claude"]["permission_mode"],
        timeout_sec=cfg["claude"]["detail_timeout_sec"],
        max_budget_usd=cfg["claude"].get("max_budget_usd"),
        archived_pdf_path=top.pdf_path,
    )
    log.info("detail: %d chars, detail_path=%s, usage=%s", len(card), detail_path, detail_usage)
    # Cache card for debug / resend
    (PROJECT_DIR / "logs" / f"{date}_telegram.txt").write_text(card, encoding="utf-8")

    # 7. Telegram + mark_sent
    if not card:
        log.warning("claude returned empty card; not sending")
        q.close()
        return 1
    if dry_run:
        log.info("--dry-run: would send %d chars", len(card))
        print("---- TELEGRAM PREVIEW ----")
        print(card)
        q.close()
        return 0
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        log.error("TELEGRAM_BOT_TOKEN/CHAT_ID missing")
        q.close()
        return 1
    send(TelegramConfig(bot_token=token, chat_id=chat_id), card)
    q.mark_sent(top.arxiv_id)
    log.info("sent: %s", top.arxiv_id)
    q.close()
    return 0


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="paper-digest runner")
    p.add_argument("--date", help="YYYY-MM-DD (default: today KST)")
    p.add_argument("--dry-run", action="store_true")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    date = args.date or datetime.now(KST).strftime("%Y-%m-%d")
    return run(date=date, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
