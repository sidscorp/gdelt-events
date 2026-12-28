import json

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


TITLE = "City starts work on its bridge"


@pytest.mark.parametrize("excerpt", [
    "", "Officials said there was no evidence of an imminent bridge work...",
    "They told the city that bridge work would close the road for weeks.",
    "If approved, it would fund bridge work across the whole city next year.",
    "According to him, the city bridge work will take until the summer.",
    "But the city says work on the bridge may still be delayed for months.",
    "Photo: crews at work on the city bridge near the river on Monday.",
    "By a staff writer covering city bridge work and transport since 2010.",
    "Subscribe for the latest on city bridge work and other local projects.",
    "Crews began city bridge work, see https://news.test for the full story.",
    "City starts work on its bridge, officials confirmed in a statement today.",
    "The weather was unusually warm across the whole region on Monday afternoon.",
    "Punëtorët kanë nisur punën për urën e re të qytetit, thanë zyrtarët.",
    "La ciudad ha comenzado las obras del puente, según city bridge work.",
    "Городские власти начали work on the city bridge в понедельник.",
])
def test_no_fabricated_excerpt_or_sentence_fragment(excerpt):
    assert not ed._leads(excerpt, TITLE)


def test_quotes_are_whole_sentences_exactly_as_written():
    whole = "City crews met U.S. Army engineers before bridge work; costs, they say, rose 5%."
    assert ed._leads(whole + " Lanes reopen in May.", TITLE) == [whole]
    assert ed._leads("(The Center Square) - " + QUOTE, TITLE) == [QUOTE]


def test_a_generic_or_oversized_first_sentence_yields_to_the_second():
    for first in ("Here is what you need to know about the city bridge work.",
                  "The city bridge work " + "and the surrounding roads " * 8 + "will take years."):
        chosen, = ed.curate([dict(pick(1, "us"), original_title=TITLE, excerpt=f"{first} {QUOTE}")])
        assert chosen["body"] == f"“{QUOTE}”"
    third = "Nothing to see here at all today. Nor here, as it happens today. " + QUOTE
    assert not ed._leads(third, TITLE)


def test_the_headline_is_attributed_when_no_sentence_adds_context_and_why_is_never_used():
    p = dict(pick(1, "us"), original_title=TITLE + " - Coastal Times", outlet="Coastal Times",
             excerpt=TITLE + ".", why="Unsupported claim of a $10 million overrun.")
    chosen, = ed.curate([p])
    assert chosen["hook"] == TITLE and chosen["body"] == f"Coastal Times reports:\n\n“{TITLE}”"
    assert "10 million" not in ed.reply_text(chosen, 1, 1)[0]


@pytest.mark.parametrize("outlet", ["94.1 Duke FM Plays the Legends of Country",
                                    "DailyRidge.com - Fast-Factual-Free", "", "gdeltmonitor.com"])
def test_outlet_chrome_gives_way_to_the_reporting_host(outlet):
    chosen, = ed.curate([dict(pick(1, "us"), excerpt="", outlet=outlet)])
    assert chosen["body"].startswith("news.test reports:")


def test_an_event_without_a_source_name_is_not_attributed_to_this_site():
    p = dict(pick(1, "us"), is_event=True, url="https://gdeltmonitor.com/event/c1", excerpt="")
    assert not ed.curate([p])
    chosen, = ed.curate([dict(p, domain="paper.test")])
    assert chosen["body"].startswith("paper.test reports:")


@pytest.mark.parametrize("title", [
    "Gjykata lë në burg të akuzuarin për vrasje", "El gobierno anuncia un plan de vivienda",
    "Gobierno anuncia nuevo plan de vivienda", "Власти объявили о новом плане",
    "Best deals on bridge models this week",
])
def test_non_english_and_promotional_headlines_are_left_out(title):
    assert not ed.curate([dict(pick(1, "us"), original_title=title, excerpt="")])


def test_a_terse_english_headline_is_kept_on_the_evidence_of_its_excerpt():
    title = "Zürich bridge reopens"
    excerpt = "Traffic returned to the Zürich bridge on Monday after months of repairs."
    assert not ed.curate([dict(pick(1, "us"), original_title=title, excerpt="")])
    chosen, = ed.curate([dict(pick(1, "us"), original_title=title, excerpt=excerpt)])
    assert chosen["body"] == f"“{excerpt}”"


def test_a_repeated_lead_beat_stays_out_of_the_opening_and_the_cap_is_eighteen():
    picks = [pick(i, "us" if i < 3 else "asia") for i in range(1, 25)]
    selected = ed.curate(picks)
    assert len(selected) == 18
    assert [p["view_id"] for p in selected[:2]] == ["us", "asia"]
    assert len({p["url"] for p in selected}) == 18


def test_event_evidence_comes_only_from_the_member_with_that_headline(tmp_path):
    db = tmp_path / "news.duckdb"
    members = [
        {"title": "Another paper's angle", "desc": "Wrong description.", "outlet": "Other"},
        {"title": "City  starts work on its bridge", "desc": QUOTE, "outlet": "Paper", "domain": "paper.test"},
    ]
    with duckdb.connect(str(db)) as c:
        c.execute("CREATE TABLE clusters(cluster_id VARCHAR, members_json VARCHAR)")
        c.executemany("INSERT INTO clusters VALUES (?, ?)", [("c1", json.dumps(members)), ("c2", "broken")])
    event = dict(pick(1, "us"), excerpt="", is_event=True, original_title=TITLE, outlet="Cached",
                 url="https://gdeltmonitor.com/event/c1?src=bsky")
    rows = ed.with_evidence([
        event, dict(event, original_title="Unmatched headline"),
        dict(event, url="https://gdeltmonitor.com/event/c2"),
        dict(event, url="https://elsewhere.test/event/c1"),
    ], db)
    assert (rows[0]["excerpt"], rows[0]["outlet"], rows[0]["domain"], rows[0]["url"]) == (
        QUOTE, "Paper", "paper.test", event["url"])
    assert [(r["excerpt"], r["outlet"]) for r in rows[1:]] == [("", "Cached")] * 3


def test_a_locked_database_leaves_the_picks_as_they_were(tmp_path, monkeypatch):
    db = tmp_path / "news.duckdb"
    db.write_bytes(b"")

    def locked(*a, **k):
        raise duckdb.IOException("Could not set lock on file")

    monkeypatch.setattr(ed.duckdb, "connect", locked)
    picks = [dict(pick(1, "us"), excerpt="")]
    assert ed.with_evidence(picks, db) == picks
    assert ed.with_evidence([], db) == []


def test_exact_url_and_title_and_no_open_reader(tmp_path):
    db = tmp_path / "news.duckdb"
    p = dict(pick(1, "us"), excerpt="")
    with duckdb.connect(str(db)) as c:
        c.execute("CREATE TABLE gal_recent AS SELECT ? AS url, ? AS title, 'report' AS description, "
                  "1 AS crawled_at, 'en' AS language",
                  [p["url"], "City 1 starts  work on its bridge "])
    enriched = ed.with_evidence([p, dict(p, original_title="Other"), dict(p, url="https://other.test")], db)
    assert [r["excerpt"] for r in enriched] == ["report", "", ""]
    with duckdb.connect(str(db)) as c:
        c.execute("INSERT INTO gal_recent SELECT * FROM gal_recent")


@pytest.mark.parametrize("bad", ["They fled the country.", "A report about…", "A report about", "X" * 300 + "."])
def test_event_copy_is_never_truncated(bad):
    with pytest.raises(ValueError):
        ed.event_text(bad, 3)


def test_cached_excerpts_need_no_database_and_only_the_rest_are_queried(tmp_path, monkeypatch):
    db = tmp_path / "news.duckdb"
    with duckdb.connect(str(db)) as c:
        c.execute("CREATE TABLE gal_recent(url VARCHAR, title VARCHAR, description VARCHAR, "
                  "crawled_at BIGINT, language VARCHAR)")
        for i in (1, 2):
            c.execute("INSERT INTO gal_recent VALUES (?, ?, 'from database', 1, 'en')",
                      [pick(i, "us")["url"], pick(i, "us")["original_title"]])
    cached, missing = pick(1, "us"), dict(pick(2, "us"), excerpt="")
    assert [p["excerpt"] for p in ed.with_evidence([cached, missing], db)] == [QUOTE, "from database"]
    monkeypatch.setattr(ed.duckdb, "connect", lambda *a, **k: pytest.fail("opened"))
    assert ed.with_evidence([cached], db) == [cached]


def test_a_repeated_headline_is_recognised_in_any_alphabet():
    assert not ed._leads("The Zürich bridge reopens to the public on Monday after repairs.",
                         "Zürich bridge reopens")


@pytest.mark.parametrize("title", ["LA firefighters battle wildfires", "De Jong wins race",
                                   "El Paso shelter opens doors"])
def test_one_name_that_looks_foreign_does_not_drop_a_headline(title):
    assert ed.curate([dict(pick(1, "us"), original_title=title, excerpt="")])


def test_promotions_and_breaking_news_suffixes():
    assert not ed.curate([dict(pick(1, "us"), original_title="Discover new care options at City Clinic")])
    chosen, = ed.curate([dict(pick(1, "us"), excerpt="", outlet=None,
                              original_title="City starts work on its bridge — Breaking News")])
    assert chosen["hook"] == "City starts work on its bridge"


def test_an_old_year_end_article_is_dropped_whole():
    stale = dict(pick(1, "us"), original_title="Recent log4j flaw puts servers at risk",
                 excerpt="Well don\u2019t worry 2021 is looking to go out with a serious log4j flaw in servers.")
    assert not ed.curate([stale])


@pytest.mark.parametrize("excerpt", [
    "Well don\u2019t worry, the city has more bridge work planned for the spring.",
    "The new city bridge work is nothing short of a miracle for local drivers.",
    "The tools are believed to have been deployed against city bridge work systems.",
])
def test_stale_openers_sales_talk_and_unnamed_subjects_are_not_quoted(excerpt):
    assert not ed._leads(excerpt, TITLE)
    chosen, = ed.curate([dict(pick(1, "us"), original_title=TITLE, excerpt=excerpt, outlet="News")])
    assert chosen["body"] == f"News reports:\n\n\u201c{TITLE}\u201d"
