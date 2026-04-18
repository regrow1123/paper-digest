from paper_digest.queue import PaperQueue


def make_entry(arxiv_id: str, score: int, published: str = "2026-04-17"):
    return {
        "arxiv_id": arxiv_id,
        "title": f"Paper {arxiv_id}",
        "authors": "Alice, Bob",
        "published": published,
        "url": f"https://arxiv.org/abs/{arxiv_id}",
        "abstract": "abs",
        "source": "arxiv",
        "score": score,
        "one_liner": "한 줄 요약",
        "why": "중요한 이유",
        "tags": ["LLM 추론 최적화"],
    }


def test_add_batch_dedup_by_arxiv_id(tmp_path):
    q = PaperQueue(tmp_path / "q.db")
    assert q.add_batch([make_entry("1.1", 80), make_entry("1.2", 60)]) == 2
    # Re-inserting the same id is a no-op
    assert q.add_batch([make_entry("1.1", 99)]) == 0
    assert q.stats()["total"] == 2


def test_pop_top_unsent_ordering(tmp_path):
    q = PaperQueue(tmp_path / "q.db")
    q.add_batch([
        make_entry("a", 50, "2026-04-15"),
        make_entry("b", 80, "2026-04-16"),
        make_entry("c", 80, "2026-04-17"),  # tie on score, latest published wins
    ])
    top = q.pop_top_unsent()
    assert top is not None and top.arxiv_id == "c"


def test_mark_sent_excludes_from_pop(tmp_path):
    q = PaperQueue(tmp_path / "q.db")
    q.add_batch([make_entry("a", 50), make_entry("b", 80)])
    top = q.pop_top_unsent()
    assert top.arxiv_id == "b"
    q.mark_sent("b")
    next_top = q.pop_top_unsent()
    assert next_top.arxiv_id == "a"


def test_pop_returns_none_on_empty(tmp_path):
    q = PaperQueue(tmp_path / "q.db")
    assert q.pop_top_unsent() is None


def test_stats_counts(tmp_path):
    q = PaperQueue(tmp_path / "q.db")
    q.add_batch([make_entry("a", 50), make_entry("b", 80)])
    q.mark_sent("a")
    s = q.stats()
    assert s == {"pending": 1, "sent": 1, "total": 2}


def test_purge_expired(tmp_path):
    import sqlite3
    db = tmp_path / "q.db"
    q = PaperQueue(db)
    q.add_batch([make_entry("a", 50), make_entry("b", 80)])
    # Backdate "a" 200 days
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE papers SET added_at='2025-01-01T00:00:00+00:00' WHERE arxiv_id='a'")
    conn.commit()
    conn.close()
    deleted = q.purge_expired(days=180)
    assert deleted == 1
    assert q.stats()["total"] == 1
    assert q.pop_top_unsent().arxiv_id == "b"
