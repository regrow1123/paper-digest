from pathlib import Path

from paper_digest.fetchers.hf_papers import parse_arxiv_ids

FIXTURE = Path(__file__).parent / "fixtures" / "hf_daily.html"


def test_parse_arxiv_ids_dedup():
    html = FIXTURE.read_text(encoding="utf-8")
    ids = parse_arxiv_ids(html)
    # Known minimum from inspection of this fixture
    assert len(ids) >= 10
    assert len(ids) == len(set(ids))  # unique
    assert all(len(i) >= 9 for i in ids)  # YYYY.NNNNN or YYYY.NNNN
    assert "2604.14268" in ids
