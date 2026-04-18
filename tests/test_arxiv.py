from pathlib import Path

from paper_digest.fetchers.arxiv import _parse_feed, _strip_version, _build_search_query

FIXTURE = Path(__file__).parent / "fixtures" / "arxiv_search.xml"


def test_parse_feed_returns_expected_papers():
    xml = FIXTURE.read_text(encoding="utf-8")
    papers = _parse_feed(xml)
    assert len(papers) == 5


def test_parse_feed_first_paper_fields():
    xml = FIXTURE.read_text(encoding="utf-8")
    p = _parse_feed(xml)[0]
    assert p.arxiv_id == "2604.14626"
    assert "ELMoE-3D" in p.title
    assert "Yuseon Choi" in p.authors
    assert p.published == "2026-04-16"
    assert p.primary_category == "cs.LG"
    assert p.url == "https://arxiv.org/abs/2604.14626"
    assert p.pdf_url.endswith("2604.14626v1")
    assert "Mixture-of-Experts" in p.abstract
    assert p.source == "arxiv"


def test_strip_version():
    assert _strip_version("2604.14626v1") == "2604.14626"
    assert _strip_version("2604.14626") == "2604.14626"
    assert _strip_version("2604.14626v12") == "2604.14626"


def test_build_search_query_with_keywords():
    q = _build_search_query(["cs.LG", "cs.DC"], ["speculative decoding", "kv cache"])
    assert "cat:cs.LG" in q and "cat:cs.DC" in q
    assert 'all:"speculative decoding"' in q
    assert 'all:"kv cache"' in q


def test_build_search_query_no_keywords():
    q = _build_search_query(["cs.LG"], [])
    assert q == "(cat:cs.LG)"
