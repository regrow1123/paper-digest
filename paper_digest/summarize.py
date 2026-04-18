"""Claude Code headless invocations for paper-digest.

Two modes:
  - summarize_scoring(date) — Pass 1: abstract → JSON score list
  - summarize_detail(date, arxiv_id, queue_pending, today_new, detail_path)
      Pass 2: Top-1 full-text → NAS markdown + telegram card in stdout
"""
from __future__ import annotations

import json
import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)


@dataclass
class ClaudeCallResult:
    stdout_text: str
    usage: dict
    session_id: str


def _run_claude(
    instruction: str,
    project_dir: Path,
    claude_cli: str,
    allowed_tools: str,
    permission_mode: str,
    timeout_sec: int,
    max_budget_usd: float | None = None,
) -> ClaudeCallResult:
    cmd = [
        claude_cli,
        "-p",
        instruction,
        "--allowed-tools",
        allowed_tools,
        "--permission-mode",
        permission_mode,
        "--output-format",
        "json",
        "--no-session-persistence",
    ]
    if max_budget_usd is not None:
        cmd += ["--max-budget-usd", str(max_budget_usd)]
    log.info("claude -p (timeout=%ds): %s", timeout_sec, instruction[:80])
    proc = subprocess.run(
        cmd,
        cwd=str(project_dir),
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout_sec,
    )
    if proc.returncode != 0:
        log.error("claude stderr: %s", proc.stderr[:500])
        raise RuntimeError(f"claude -p failed (code {proc.returncode})")
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        log.error("claude stdout not JSON:\n%s", proc.stdout[:800])
        raise
    return ClaudeCallResult(
        stdout_text=(payload.get("result") or payload.get("response") or "").strip(),
        usage=payload.get("usage") or {},
        session_id=payload.get("session_id", ""),
    )


def summarize_scoring(
    date: str,
    project_dir: Path,
    claude_cli: str,
    allowed_tools: str,
    permission_mode: str,
    timeout_sec: int,
    max_budget_usd: float | None = None,
) -> tuple[list[dict], dict]:
    """Pass 1: score every candidate. Returns (list of entries, usage)."""
    instruction = (
        f"mode: scoring. "
        f"오늘 날짜는 {date}이다. "
        f"inbox/{date}/candidates/ 의 모든 .txt 파일을 Read 하고, "
        f"CLAUDE.md 규칙대로 각 논문에 점수·요약을 매겨 JSON 배열로만 stdout 에 출력해라. "
        f"첫 글자는 '['. Write/Edit 금지."
    )
    res = _run_claude(
        instruction, project_dir, claude_cli, allowed_tools, permission_mode,
        timeout_sec, max_budget_usd,
    )
    text = res.stdout_text
    # Trim any prefatory chatter; JSON array must start with '['
    idx = text.find("[")
    if idx > 0:
        text = text[idx:]
    try:
        entries = json.loads(text)
    except json.JSONDecodeError as exc:
        log.error("scoring JSON parse failed: %s\nfirst 400: %s", exc, text[:400])
        return [], res.usage
    if not isinstance(entries, list):
        log.error("scoring returned non-list: %s", type(entries))
        return [], res.usage
    return entries, res.usage


def summarize_detail(
    date: str,
    arxiv_id: str,
    top1_filename: str,
    detail_path: Path,
    queue_pending: int,
    today_new: int,
    project_dir: Path,
    claude_cli: str,
    allowed_tools: str,
    permission_mode: str,
    timeout_sec: int,
    max_budget_usd: float | None = None,
    archived_pdf_path: str = "",
) -> tuple[str, dict]:
    """Pass 2: write detail md + return telegram card text. Returns (card_text, usage)."""
    detail_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_line_instruction = (
        f"카드의 arXiv 링크 줄 바로 아래에 '📁 PDF: {archived_pdf_path}' 라인을 추가해라. "
        if archived_pdf_path else "PDF 아카이브 경로 라인은 포함하지 말라. "
    )
    instruction = (
        f"mode: detail. "
        f"오늘 날짜는 {date}. arxiv_id 는 {arxiv_id}. "
        f"inbox/{date}/{top1_filename} 한 파일만 Read 해라. "
        f"CLAUDE.md 규칙대로 상세본 마크다운을 Write 툴로 {detail_path} 에 저장해라. "
        f"stdout 에는 텔레그램 plain text 카드만 출력해라. 첫 글자는 '📄'. "
        f"카드의 큐 상태 줄은 정확히 이 값으로 써라: '📊 큐: 대기 {queue_pending}편 · 오늘 신규 {today_new}편'. "
        f"상세 경로 줄은 '📂 상세: {detail_path}' 로 써라. "
        f"{pdf_line_instruction}"
    )
    res = _run_claude(
        instruction, project_dir, claude_cli, allowed_tools, permission_mode,
        timeout_sec, max_budget_usd,
    )
    text = res.stdout_text
    marker = "📄"
    idx = text.find(marker)
    if idx > 0:
        text = text[idx:]
    return text.strip(), res.usage
