from paper_digest.queue import PaperQueue


def test_existing_ids_includes_sent_and_unsent(tmp_path):
    q = PaperQueue(tmp_path / "q.db")
    q.add_batch([
        {"arxiv_id": "a", "title": "A", "score": 10, "tags": []},
        {"arxiv_id": "b", "title": "B", "score": 20, "tags": []},
    ])
    q.mark_sent("a")
    assert q.existing_ids() == {"a", "b"}


def test_existing_ids_empty_on_fresh_db(tmp_path):
    q = PaperQueue(tmp_path / "q.db")
    assert q.existing_ids() == set()
