"""Offline contracts for both shipped dashboard source-list renderers."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parent / "js/source_links.mjs"
CASES = [
    ([{"link": link, "title": """A & <B> "C" 'D'""", "chosen": True}],
     href, "A &amp; &lt;B&gt; &quot;C&quot; 'D'", "A &amp; &lt;B&gt; &quot;C&quot; 'D'")
    for link, href in [
        ("https://ok.example/article", "https://ok.example/article"),
        ("http://ok.example", "http://ok.example"),
        ("/event/42", "/event/42"),
        ("/event/42?a=1&b=2", "/event/42?a=1&amp;b=2"),
    ]
] + [
    ([{"link": link}], None, text, text)
    for link, text in [
        ("JaVaScRiPt:", "JaVaScRiPt:"),
        ("data:", "data:"),
        ("vbscript:", "vbscript:"),
        ("file:///news.txt", "file:///news.txt"),
        ("//news.example", "//news.example"),
        ("/\\news.example", "/\\news.example"),
        (" https://ok.example", " https://ok.example"),
        ("\thttps://ok.example", "\thttps://ok.example"),
        ("https://ok.example/\u2009news", "https://ok.example/\u2009news"),
        ('https://ok.example/"news"', 'https://ok.example/&quot;news&quot;'),
        ("<news>", "&lt;news&gt;"),
        ("https://", "https://"),
    ]
] + [
    ([{"title": "No & link"}], None, "No &amp; link", "No &amp; link"),
    ([{"link": "", "title": "Empty"}], None, "Empty", "Empty"),
    ([{"link": None}], None, "Untitled event", ""),
    ([{"link": 42}], None, "Untitled event", ""),
    ([None], None, "Untitled event", ""),
    (["not an object"], None, "Untitled event", ""),
    ([[]], None, "Untitled event", ""),
    ({"link": "/event/42"}, None, None, None),
]


@pytest.fixture(scope="module")
def rendered():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for source-list rendering")
    payload = [sources for sources, _, _, _ in CASES]
    return json.loads(subprocess.check_output(
        [node, str(SCRIPT), json.dumps(payload)], encoding="utf-8",
    ))


@pytest.mark.parametrize("index", range(len(CASES)))
def test_source_links(index, rendered):
    _, href, coverage_text, modal_text = CASES[index]
    output = rendered[index]
    assert "error" not in output, output
    coverage, rows, inline = (output[k] for k in ("coverage", "candidateRows", "inline"))
    if href is None:
        assert "<a href=" not in coverage
        assert "<a href=" not in rows
        assert inline == "[1]"
        if coverage_text is None:
            assert coverage == rows == ""
        else:
            assert f"<li>{coverage_text}<span>" in coverage
            assert f"<td>{modal_text}</td>" in rows
    else:
        start = f'<a href="{href}" target="_blank" rel="noopener">'
        assert coverage.count("<a href=") == 2  # considered and selected
        assert coverage.count(f"<li>{start}{coverage_text}</a><span>") == 2
        assert rows.count("<a href=") == 1
        assert f"<td>{start}{modal_text}</a></td>" in rows
        assert start[:-1] + ' title="' in inline
