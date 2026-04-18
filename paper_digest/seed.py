"""Bulk-seed the queue with papers from a historical time window.

Phases (resumable — any already-queued arxiv_id is skipped):
  1. Fetch candidates via arxiv.fetch_range over the window
  2. Filter out arxiv_ids already in the queue
  3. Write abstracts to inbox/seed_{run_id}/batch_{N}/candidates/*.txt
  4. For each batch, call Claude Code scoring → JSON → queue.add_batch
  5. (Optional) archive every newly queued PDF to NAS

Usage:
    python -m paper_digest.seed --days 365 --max-papers 2000 --batch-size 150
    python -m paper_digest.seed --fetch-only            # count candidates without calling Claude
    python -m paper_digest.seed --skip-pdf              # queue without archiving PDFs
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml
from dotenv import load_dotenv

from paper_digest.fetchers import arxiv, arxiv_pdf
from paper_digest.queue import PaperQueue
from paper_digest.summarize import summarize_scoring

PROJECT_DIR = Path(__file__).resolve().parent.parent


def _yaml_front_matter(p: arxiv.ArxivPaper) -> str:
    fields = {
        "arxiv_id": p.arxiv_id, "title": p.title, "authors": p.authors,
        "published": p.published, "url": p.url, "pdf_url": p.pdf_url,
        "primary_category": p.primary_category, "source": p.source,
    }
    lines = ["---"]
    for k, v in fields.items():
        s = str(v).replace("\n", " ").strip()
        lines.append(f'{k}: "{s}"')
    lines.append("---")
    return "\n".join(lines)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Bulk-seed paper-digest queue")
    p.add_argument("--days", type=int, default=365, help="Lookback window in days")
    p.add_argument("--max-papers", type=int, default=2000, help="Hard cap on candidates to fetch")
    p.add_argument("--batch-size", type=int, default=60, help="Papers per Claude scoring call")
    p.add_argument("--fetch-only", action="store_true", help="Fetch + report count; no Claude, no queue changes")
    p.add_argument("--skip-pdf", action="store_true", help="Queue insertions only; no PDF archive")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[
            logging.FileHandler(PROJECT_DIR / "logs" / "seed.log", encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
        force=True,
    )
    log = logging.getLogger("seed")
    load_dotenv(PROJECT_DIR / ".env")
    with open(PROJECT_DIR / "config.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    ua = os.environ.get("ARXIV_UA", "paper-digest/0.1 (+personal-use)")

    now = datetime.now(timezone.utc)
    since = now - timedelta(days=args.days)

    # 1. Fetch — split keywords into smaller groups to avoid overloading arxiv's query engine.
    # 25 OR-clauses in a single query + 1-year date range reliably times out.
    keyword_groups = [
        # Group 1: LLM inference
        ["LLM inference", "speculative decoding", "kv cache", "paged attention",
         "continuous batching", "flash attention", "quantization"],
        # Group 2: distributed / serving
        ["tensor parallel", "pipeline parallel", "expert parallel", "disaggregated",
         "offloading", "ZeRO", "FSDP", "mixture of experts"],
        # Group 3: compression
        ["pruning", "distillation", "sparsity", "LoRA"],
        # Group 4: GPU utilization
        ["GPU utilization", "GPU scheduling", "multi-tenant", "MIG", "MPS", "kernel fusion"],
    ]
    log.info("fetch_range: %s → %s, max=%d, %d keyword groups",
             since.date(), now.date(), args.max_papers, len(keyword_groups))
    all_papers: dict[str, arxiv.ArxivPaper] = {}
    for idx, kws in enumerate(keyword_groups):
        if len(all_papers) >= args.max_papers:
            break
        remaining = args.max_papers - len(all_papers)
        log.info("  group %d/%d: %d keywords", idx + 1, len(keyword_groups), len(kws))
        try:
            batch = arxiv.fetch_range(
                categories=cfg["arxiv"]["categories"],
                keywords=kws,
                since=since,
                until=now,
                user_agent=ua,
                max_total=remaining,
                per_request=cfg["arxiv"]["max_results_per_request"],
                interval_sec=cfg["arxiv"]["request_interval_sec"],
            )
        except Exception as exc:
            log.warning("  group %d failed: %s — continuing", idx + 1, exc)
            continue
        added = 0
        for p in batch:
            if p.arxiv_id not in all_papers:
                all_papers[p.arxiv_id] = p
                added += 1
        log.info("  group %d: %d fetched, +%d new (cumulative %d)", idx + 1, len(batch), added, len(all_papers))
    papers = list(all_papers.values())
    log.info("fetch_range: %d unique candidates total", len(papers))

    # 2. Dedupe against queue
    q = PaperQueue(PROJECT_DIR / cfg["queue_db"])
    existing = q.existing_ids()
    new_papers = [p for p in papers if p.arxiv_id not in existing]
    log.info("dedupe: %d already in queue, %d new to score", len(papers) - len(new_papers), len(new_papers))

    if args.fetch_only:
        log.info("--fetch-only: stopping before Claude scoring")
        q.close()
        return 0
    if not new_papers:
        log.info("nothing to seed")
        q.close()
        return 0

    # 3. Write candidates per batch + 4. score per batch
    run_id = now.strftime("%Y%m%dT%H%M%S")
    seed_root = PROJECT_DIR / "inbox" / f"seed_{run_id}"
    abs_map = {p.arxiv_id: p.abstract for p in new_papers}
    pub_map = {p.arxiv_id: p.published for p in new_papers}

    total_inserted = 0
    total_archived = 0
    archive_root = Path(cfg["nas_report_dir"]) / "pdfs"

    for batch_idx in range(0, len(new_papers), args.batch_size):
        batch = new_papers[batch_idx:batch_idx + args.batch_size]
        batch_no = batch_idx // args.batch_size
        batch_dir = seed_root / f"batch_{batch_no:03d}" / "candidates"
        batch_dir.mkdir(parents=True, exist_ok=True)
        for p in batch:
            path = batch_dir / f"paper_{p.arxiv_id}.txt"
            if not path.exists():
                path.write_text(_yaml_front_matter(p) + "\n\n" + p.abstract.strip() + "\n", encoding="utf-8")

        # The scoring prompt references inbox/{date}/candidates/. For seeding,
        # we supply a custom relative path via a dedicated instruction below.
        log.info("batch %d: scoring %d papers", batch_no, len(batch))
        entries, usage = summarize_scoring_for_path(
            candidates_relpath=str(batch_dir.relative_to(PROJECT_DIR)),
            project_dir=PROJECT_DIR,
            claude_cli=cfg["claude"]["cli_path"],
            allowed_tools=cfg["claude"]["allowed_tools"],
            permission_mode=cfg["claude"]["permission_mode"],
            timeout_sec=cfg["claude"]["scoring_timeout_sec"],
            max_budget_usd=cfg["claude"].get("max_budget_usd"),
            model=cfg["claude"].get("scoring_model"),
        )
        log.info("batch %d: %d scored, usage=%s", batch_no, len(entries), usage)

        for e in entries:
            e.setdefault("abstract", abs_map.get(e.get("arxiv_id", ""), ""))
            e.setdefault("published", pub_map.get(e.get("arxiv_id", ""), ""))
            e.setdefault("pdf_path", "")

        # 5. Archive PDFs before insert so pdf_path is populated
        if not args.skip_pdf:
            for e in entries:
                pdf = arxiv_pdf.archive_pdf(
                    arxiv_id=e["arxiv_id"],
                    published=e.get("published", ""),
                    archive_root=archive_root,
                    user_agent=ua,
                    interval_sec=cfg["arxiv"]["request_interval_sec"],
                )
                e["pdf_path"] = str(pdf) if pdf else ""
                if pdf:
                    total_archived += 1

        inserted = q.add_batch(entries)
        total_inserted += inserted
        log.info("batch %d: +%d inserted (cumulative: %d inserted, %d archived)",
                 batch_no, inserted, total_inserted, total_archived)

    log.info("seed complete: %d inserted, %d archived, queue stats=%s",
             total_inserted, total_archived, q.stats())
    q.close()
    return 0


def summarize_scoring_for_path(
    candidates_relpath: str,
    project_dir: Path,
    claude_cli: str,
    allowed_tools: str,
    permission_mode: str,
    timeout_sec: int,
    max_budget_usd: float | None = None,
    model: str | None = None,
) -> tuple[list[dict], dict]:
    """Scoring variant that accepts an arbitrary candidates directory (relative to project root)."""
    import json
    import subprocess

    instruction = (
        f"mode: scoring. "
        f"{candidates_relpath}/ 의 모든 .txt 파일을 Read 하고, "
        f"CLAUDE.md 규칙대로 각 논문에 점수·요약을 매겨 JSON 배열로만 stdout 에 출력해라. "
        f"첫 글자는 '['. Write/Edit 금지."
    )
    cmd = [
        claude_cli, "-p", instruction,
        "--allowed-tools", allowed_tools,
        "--permission-mode", permission_mode,
        "--output-format", "json",
        "--no-session-persistence",
    ]
    if model:
        cmd += ["--model", model]
    if max_budget_usd is not None:
        cmd += ["--max-budget-usd", str(max_budget_usd)]
    proc = subprocess.run(
        cmd, cwd=str(project_dir), capture_output=True, text=True,
        check=False, timeout=timeout_sec,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"claude -p failed (code {proc.returncode}): {proc.stderr[:400]}")
    payload = json.loads(proc.stdout)
    text = (payload.get("result") or payload.get("response") or "").strip()
    usage = payload.get("usage") or {}
    idx = text.find("[")
    if idx > 0:
        text = text[idx:]
    try:
        entries = json.loads(text)
    except json.JSONDecodeError:
        return [], usage
    return entries if isinstance(entries, list) else [], usage


if __name__ == "__main__":
    sys.exit(main())
