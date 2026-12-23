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
    monkeypatch.setattr(ft, "_bounded_download", fetch)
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


@pytest.mark.parametrize("notice", [
    "<button>Subscribe to continue reading</button>",
    "<aside>Subscribe to continue reading</aside>",
    "<div>Sign in <strong>to keep reading</strong></div>",
    "<button>Subscribe to read the rest.</button>",
    "<button>Subscribe to unlock the rest of this story.</button>",
    "<button>Subscribe to read the rest of the article.</button>",
    "<section><h2>Subscribe to continue</h2><p>Already a subscriber? Sign in.</p></section>",
    "<section><h2>Sign in to read this story</h2><p>Join the discussion below.</p></section>",
    "<section><h2>Subscribe to continue reading</h2>"
    "<p>Subscribers can also join the conversation.</p></section>",
    '<p><a href="/subscribe">Subscribe to continue reading</a>. Already a subscriber? Sign in.</p>',
    "<section><h2>Subscribe to continue</h2><p>Subscribers also get access to comments.</p></section>",
    "<section><h2>Subscribe to</h2><p>continue reading</p></section>",
    "<section><h2>Subscribe now</h2><p>Already a subscriber? Sign in.</p></section>",
    "<section><button>Subscribe now</button><p>Already a subscriber? Sign in.</p></section>",
    "<p>This content is for subscribers.</p>",
    "<p>Sign in to your account to continue reading.</p>",
    "<p>Create an account to keep reading.</p>",
    "<section><h2>Comments</h2><p>Sign in to continue reading.</p>"
    "<p>Subscribers can also post a comment.</p></section>",
    "<section><h2>Comments</h2></section><section><p>Sign in to continue.</p></section>",
])
def test_paywall_outside_preview_paragraphs(notice):
    preview = page("article").replace("</article>", f"{notice}</article>")
    assert ft.extract(preview) == {"error": "paywall"}


@pytest.mark.parametrize("extra", [
    "<section><button>Sign in to read comments</button></section>",
    "<button>Sign in to read the rest of the comments.</button>",
    "<button>Sign in to read more comments.</button>",
    "<button>Sign in to continue reading the comments.</button>",
    "<button>Sign in to unlock the rest of the comments.</button>",
    "<section><h2>Sign in to continue</h2><p>Join the discussion below.</p></section>",
    "<section><p>Sign in to continue</p><p>Read the comments below.</p></section>",
    "<section><h2>Comments</h2><p>Sign in to continue.</p></section>",
    "<section><h2>Discussion</h2><p>Log in to continue.</p></section>",
    "<section><h2>Comments</h2><button>Sign in to continue.</button></section>",
    "<section><p>Sign in to continue.</p><p>You must be signed in to post a comment.</p></section>",
    "<section><p>You must be signed in to post a comment.</p><p>Sign in to continue.</p></section>",
    "<section><h2>Subscribe now</h2><p>Get our free newsletter.</p></section>",
    "<footer hidden>Subscribe to continue reading</footer>",
    '<button aria-hidden="true">Sign in to read this story</button>',
    "<nav>Sign in to unlock rewards</nav>",
    "<button>Subscribe to</button><button>Continue reading</button>",
])
def test_free_report_with_unrelated_or_hidden_gate(extra):
    article = page("article")
    assert ft.extract(article.replace("</body>", extra + "</body>")) == ft.extract(article)


@pytest.mark.parametrize("location", ["site", "header", "nav", "footer"])
def test_subscription_navigation_is_outside_the_report(location):
    article = page("article")
    offer = "<button>Subscribe now</button><p>Already a subscriber? Sign in</p>"
    if location == "site":
        html = article.replace("<main>", offer + "<main>")
    else:
        html = article.replace("<article>", f"<article><{location}>{offer}</{location}>")
    assert ft.extract(html) == ft.extract(article)


@pytest.mark.parametrize("panel, gated", [
    ("<button>Sign in to continue</button><button>Read the comments</button>", True),
    ("<button>Read the comments</button><button>Sign in to continue</button>", True),
    ("<button>Subscribe to continue reading</button><button>Read the comments</button>", True),
    ("<h2>Sign in to continue</h2><button>Read the comments</button>", True),
    ("<h2>Sign in to continue</h2><h3>Read the comments</h3>", True),
    ("<h2>Subscribe to continue</h2>"
     "<p>Subscribers also get newsletters and can log in to post a comment.</p>", True),
    ("<h2>Sign in to continue</h2>"
     "<p>Subscribers also get newsletters and can log in to post a comment.</p>", True),
    ("<h2>Comments</h2><p>Sign in to read more</p><p>comments from other readers</p>", False),
    ("<h2>Comments</h2><p>Sign in to read</p><p>more comments from other readers</p>", False),
    ("<p>Subscribe now. Already a subscriber? Sign in.</p>", True),
    ("<h2>Comments</h2><h3>Sign in to continue</h3>", True),
    ("<h2>Comments</h2><p>Sign in to read more</p><button>Read the comments</button>", True),
    ("<h2>Comments</h2><button>Sign in to continue</button>", False),
    ("<p>Sign in to continue</p><p>You must be signed in to post a comment.</p>", False),
    ("<p>You must be signed in to post a comment.</p><p>Sign in to continue</p>", False),
    ("<h2>Sign in to continue</h2><p>Join the discussion below.</p>", False),
    ("<button>Subscribe to</button><button>Continue reading</button>", False),
    ("<button>Sign in to continue reading</button><p>comments from other readers</p>", True),
    ("<h2>Comments</h2><h3>Subscriber access</h3><p>Sign in to continue</p>", True),
    ("<h2>Comments</h2></section><section><p>Sign in to continue</p>", True),
])
def test_access_target_in_content_panel(panel, gated):
    article = page("article")
    html = article.replace("</article>", f"</article><section>{panel}</section>")
    assert ft.extract(html) == ({"error": "paywall"} if gated else ft.extract(article))


@pytest.mark.parametrize("navigation", [
    "<nav><ul><li hidden>Members<li>News</ul></nav>",
    "<nav><ol><li hidden>Members</ol></nav>",
    "<nav><ul><li hidden><ul><li>Subscribe to continue reading</ul></ul></nav>",
    "<nav><p hidden>Members</nav>",
])
def test_hidden_navigation_with_implicit_end_keeps_the_report(navigation):
    article = page("article")
    assert ft.extract(article.replace("<main>", navigation + "<main>")) == ft.extract(article)


@pytest.mark.parametrize("wrapped", [True, False])
def test_sidebar_article_cannot_replace_report(wrapped):
    article = page("article")
    if not wrapped:
        article = article.replace("<article>", "").replace("</article>", "")
    sidebar = "<aside><article><p>Related story</p></article></aside>"
    assert ft.extract(article.replace("</main>", sidebar + "</main>")) == ft.extract(article)


def test_implicit_paragraph_end_keeps_all_prose():
    article = page("article")
    assert ft.extract(article.replace("</p>", "")) == ft.extract(article)


def test_declared_publisher_charset(monkeypatch):
    pool = MagicMock()
    monkeypatch.setattr(ft.urllib3, "HTTPSConnectionPool", pool)
    monkeypatch.setattr(ft.socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("8.8.8.8", 0))])
    response = pool.return_value.urlopen.return_value.__enter__.return_value
    response.status = 200
    response.headers = {"Content-Type": 'text/html; Charset="windows-1252"'}
    html = page("article").replace("The city", "The city’s transit agency")
    response.read.return_value = html.encode("cp1252")
    assert ft._download("https://paper.test/encoded") == html


def test_same_prompt_excerpt_with_different_credits_needs_another_body(monkeypatch):
    common = page("article").replace("</article>", "<p>" + "prose " * 1100 + "</p></article>")
    reports = [common.replace("</article>", f"<p>Credit {i}</p></article>") for i in (1, 2)]
    fetch = MagicMock(side_effect=[*reports, page("second")])
    monkeypatch.setattr(ft, "_bounded_download", fetch)
    urls = [f"https://paper.test/{i}" for i in range(3)]
    event = {"n": 1, "url": urls[0], "latest_coverage": [{"url": u} for u in urls[1:]]}
    selected, records = ft.enrich([event])
    assert [b["url"] for b in selected[0]["bodies"]] == [urls[0], urls[2]]
    assert records["1"]["failures"] == [{"url": urls[1], "error": "duplicate_body"}]
    assert "Mill Creek" in ft.prompt_block(selected[0])


def test_overall_budget_stops_later_requests(monkeypatch):
    fetch = MagicMock(return_value=page("article"))
    monkeypatch.setattr(ft, "_bounded_download", fetch)
    monkeypatch.setattr(ft, "MAX_EXTRACTION_SECONDS", 0)
    event = {"n": 1, "url": "https://first.test", "latest_coverage": [{"url": "https://second.test"}]}
    selected, records = ft.enrich([event])
    fetch.assert_not_called()
    assert not selected
    assert records["1"]["failures"][0]["error"] == "deadline_exceeded"


def test_wall_clock_deadline_stops_a_slow_worker(tmp_path, monkeypatch):
    # Simulate a response which keeps making progress past the deadline.
    worker = tmp_path / "slow.py"
    worker.write_text("import time\nfor _ in range(50):\n    print('chunk', flush=True)\n    time.sleep(0.05)\n")
    monkeypatch.setattr(ft, "__file__", str(worker))
    with pytest.raises(TimeoutError):
        ft._bounded_download("https://paper.test", timeout=0.3)
