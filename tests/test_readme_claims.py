"""README must not advertise retired infrastructure or drifting counts (#68)."""
from pathlib import Path
import re

README = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")


def test_no_retired_provider_names():
    assert not re.search(r"Gemini|OpenRouter", README, re.IGNORECASE)


def test_no_hardcoded_article_count_or_retention():
    assert not re.search(r"~\d+(?:\.\d+)?M\s+articles", README, re.IGNORECASE)
    assert "60-day rolling" not in README
    assert "/methodology" in README


def test_no_universal_verification_claim():
    assert "Every claim in an AI briefing is checked" not in README
