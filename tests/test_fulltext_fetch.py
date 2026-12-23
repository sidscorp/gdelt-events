"""Isolated article HTML and transport fixtures. No publisher requests."""
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
import fulltext_fetch as ft  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures/fulltext"


def page(name):
    return (FIXTURES / f"{name}.html").read_text(encoding="utf-8")


def test_article_keeps_prose_only():
    text = ft.extract(page("article"))["text"]
    assert "Oak Street" in text and text.endswith("rush hour ends.")
    assert "Unrelated headlines" not in text
    assert "Related content" not in text
    assert "hidden script" not in text


@pytest.mark.parametrize("name,error", [("paywall", "paywall"), ("js-only", "no_article")])
def test_failure_marker_instead_of_empty_content(name, error):
    assert ft.extract(page(name)) == {"error": error}


def test_default_off(monkeypatch):
    monkeypatch.delenv("GDELT_BRIEFING_FULLTEXT", raising=False)
    assert not ft.enabled()


def test_distinct_bodies_and_bounded_retries(monkeypatch):
    urls = [f"https://paper.test/{i}" for i in range(5)]
    fetch = MagicMock(side_effect=[page("article"), page("article"), TimeoutError(), page("second")])
    monkeypatch.setattr(ft, "_download", fetch)
    event = {"n": 3, "url": urls[0], "new_coverage": [{"url": u} for u in urls]}
    selected, meta = ft.enrich([event, event])
    assert [call.args[0] for call in fetch.call_args_list] == urls[:4]
    assert [x["error"] for x in meta["3"]["failures"]] == ["duplicate_body", "fetch_or_parse_failed"]
    assert [b["url"] for b in selected[0]["bodies"]] == [urls[0], urls[3]]
    assert "bodies" not in event


def test_private_destinations_and_redirects_are_refused(monkeypatch):
    pool = MagicMock()
    monkeypatch.setattr(ft.urllib3, "HTTPSConnectionPool", pool)
    monkeypatch.setattr(ft.socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("127.0.0.1", 0))])
    with pytest.raises(ValueError):
        ft._download("https://paper.test/private")
    pool.assert_not_called()
    monkeypatch.setattr(ft.socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("8.8.8.8", 0))])
    response = pool.return_value.urlopen.return_value.__enter__.return_value
    response.status = 302
    response.headers = {"Location": "https://localhost/"}
    with pytest.raises(ValueError):
        ft._download("https://paper.test/public")
    pool.assert_called_once_with("8.8.8.8", server_hostname="paper.test", assert_hostname="paper.test")
    assert pool.return_value.urlopen.call_args.kwargs["redirect"] is False
    response.status = 200
    response.headers = {"Content-Type": "text/html; charset=UTF-8"}
    response.read.return_value = page("article").encode()
    assert ft._download("https://paper.test/story") == page("article")
    response.read.return_value = b"x" * (ft.MAX_PAGE_BYTES + 1)
    with pytest.raises(ValueError):
        ft._download("https://paper.test/long")


def test_do_not_join_multiple_teasers_or_use_hidden_text():
    snippets = page("article").split("<p>Crews")[0] + "</article></main>"
    assert ft.extract(snippets * 3) == {"error": "multiple_articles"}
    assert "text" not in ft.extract(page("article").replace("<article>", "<article hidden>"))
