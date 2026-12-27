import duckdb
import pytest

from pipeline import social_editor as ed

QUOTE = "City officials confirmed that work on the bridge began on Monday."


def pick(i, view):
    return dict(view_id=view, topic_label=view, url=f"https://news.test/{i}", is_event=False,
                original_title=f"City {i} starts work on its bridge", title="Earlier model draft", excerpt=QUOTE,
                why="This generated text must not be evidence.")


def test_order_and_source_binding():
    picks = [pick(i, view) for i, view in enumerate(
        ["ai-general", "semiconductors", "ai-defense", "asia", "public-health", "europe", "us", "cms-news"], 1)]
    selected = ed.curate(picks)
    assert len(selected) == len(picks)
    assert all(p["body"] == f"“{QUOTE}”" for p in selected)
    assert [p["url"] for p in selected[:3]] == [picks[i]["url"] for i in (0, 3, 4)]
    assert [line[2:] for line in ed.root_text(selected).splitlines() if line.startswith("• ")] == [
        p["hook"] for p in selected[:3]]


def test_no_new_claims_when_source_excerpt_is_missing():
    p = dict(pick(1, "us"), excerpt="", outlet="News", why="Officials say repairs cost $10 million.")
    first, = ed.curate([p])
    assert first["body"] == 'News reports:\n\n“City 1 starts work on its bridge”'
    assert not ed.curate([dict(p, original_title="")])
    assert not ed.curate([dict(p, original_title="City cancels...")])


def test_legacy_punctuation_preserves_postable_copy():
    assert ed.event_text("The mayor opened the new bridge", 3).startswith("The mayor opened the new bridge.")


@pytest.mark.parametrize("excerpt", ["", "Officials said there was no evidence of an imminent...",
                                    "They told the authorities they planned to close the bridge.",
                                    "Local officials met with U.S. Representatives about the vote."])
def test_no_fabricated_excerpt_or_sentence_fragment(excerpt):
    assert not ed._lead(excerpt)


def test_exact_url_and_title_and_no_open_reader(tmp_path):
    db = tmp_path / "news.duckdb"
    p = pick(1, "us")
    with duckdb.connect(str(db)) as c:
        c.execute("CREATE TABLE gal_recent AS SELECT ? AS url, ? AS title, 'report' AS description, 1 AS crawled_at",
                  [p["url"], p["original_title"]])
    enriched = ed.with_evidence([p, dict(p, original_title="Other"), dict(p, url="https://other.test")], db)
    assert [r["excerpt"] for r in enriched] == ["report", "", ""]
    with duckdb.connect(str(db)) as c:
        c.execute("INSERT INTO gal_recent SELECT * FROM gal_recent")


@pytest.mark.parametrize("bad", ["They fled the country.", "A report about…", "A report about", "X" * 300 + "."])
def test_event_copy_is_never_truncated(bad):
    with pytest.raises(ValueError):
        ed.event_text(bad, 3)
