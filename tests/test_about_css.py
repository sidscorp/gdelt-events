"""The shared About stylesheet serves documentation and Daily Recap pages."""
import re
from pathlib import Path


DASH = Path(__file__).resolve().parents[1] / "dashboard"
CSS = (DASH / "static/css/about.css").read_text(encoding="utf-8")
SEC_CLASS = re.compile(r"\.(?:sec|m|bs)-[\w-]+")


def test_sec_styles_stay_out_of_about():
    assert not SEC_CLASS.findall(CSS)
    assert "td.up" in CSS and "td.down" in CSS


def test_documentation_and_daily_templates_use_live_styles():
    classes = set(re.findall(r"\.([a-z][\w-]*)", CSS))
    for name in ("about", "methodology", "daily_archive", "daily_recap"):
        template = (DASH / "templates" / f"{name}.html").read_text(encoding="utf-8")
        assert "/static/css/about.css" in template
        used = {token for value in re.findall(r'class="([^"]*)"', template)
                for token in value.split()}
        assert not any(SEC_CLASS.fullmatch("." + token) for token in used)
        if name in ("about", "methodology"):
            assert used <= classes
    for selector in (".note-form textarea", ".note-form button", ".note-status",
                     ".note-thanks", ".hp", ".ai-note", ".tech-list", ".subtitle"):
        assert selector in CSS
