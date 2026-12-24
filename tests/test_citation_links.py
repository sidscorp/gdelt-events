"""Offline parity checks for the shipped citation renderers."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
MARKER = "[1]"


def anchor(href, tip="source"):
    return (f'<sup class="cite"><a href="{href}" target="_blank" '
            f'rel="noopener" title="{tip}">1</a></sup>')


CASES = [
    ([{"link": "https://news.example/path"}], anchor("https://news.example/path")),
    ([{"link": "HTTP://news.example"}], anchor("HTTP://news.example")),
    ([{"link": "/event/42"}], anchor("/event/42")),
    ([{"link": "https://news.example/?a=1&b=2", "outlet": "A & B",
       "title": """<News> "Today" 'Here'""", "n_sources": 3}],
     anchor("https://news.example/?a=1&amp;b=2",
            "A &amp; B · 3 articles — &lt;News&gt; &quot;Today&quot; &#x27;Here&#x27;")),
    *[([{"link": link}], MARKER) for link in (
        "", None, 123, [], "mailto:reader@example.test", "event/42",
        "javascript:alert(1)", "data:text/html,<script>alert(1)</script>",
        "vbscript:msgbox(1)", "\x01javascript:alert(1)",
        'https://ok.example/" onmouseover="alert(1)" x="',
        "https://ok.example/<script>alert(1)</script>",
        "JaVaScRiPt:", "data:", "vbscript:", "file:///example.txt",
        "//news.example", "///event/42", "https://", "https:///path", "http://:80",
        "https://@/path", " https://news.example", "https://news.example ",
        "https://news.example/a b", "https://news.example/a\tb",
        "https://news.example/\x7f", "https://news.example/\u0085",
        "https://news.example/\u2009", "https://news.example/news'letters",
        'https://news.example/"news"', "https://news.example/<news>",
        "/\\news.example",
    )],
    *[(sources, MARKER) for sources in (
        [], [{}], [None], ["news"], [42], [[{"link": "/event/42"}]],
        None, {"0": {"link": "/event/42"}},
    )],
]


@pytest.fixture(scope="module")
def client_markup():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for client citation rendering")
    payload = [{"sources": sources} for sources, _ in CASES]
    output = subprocess.check_output(
        [node, str(ROOT / "tests/js/citation_links.mjs"), json.dumps(payload)],
        text=True,
        encoding="utf-8",
    )
    return json.loads(output)


@pytest.mark.parametrize("index", range(len(CASES)))
def test_citation_link(index, client_markup, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "dashboard"))
    from routes.pages import _md_inline

    sources, expected = CASES[index]
    assert _md_inline(MARKER, sources) == expected
    assert client_markup[index] == f"<p>{expected}</p>"
