"""Look-alike agencies and products are kept out of the feeds named for the real ones."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
sys.path.insert(0, str(ROOT / "tests"))

import briefing_evidence as be  # noqa: E402
from test_briefing_now_routes import client, users_db  # noqa: E402, F401
from test_now_integrity import fact, item, picks, run, story, writer  # noqa: E402, F401


def scoped(view, title, description="", url="https://news.test/a"):
    return be.in_desk_scope(view, {"title": title, "description": description, "url": url})


@pytest.mark.parametrize(("view", "title"), [
    ("fda-agency", "Taiwan FDA warns consumers about imported snack contamination"),
    ("fda-agency", "Quezon City shop raided after FDA warning on cosmetics"),
    ("fda-agency", "Food and Drug Administration of the Philippines flags unregistered syrup"),
    ("fda-agency", "Ghana: FDA Ghana seizes expired medicines in Accra"),
    ("fda-agency", "FDA approves new infusion pump"),
    ("fda-agency", "Maharashtra state FDA seizes American-branded syrup"),
    ("cms-news", "New CMS software release simplifies website editing"),
    ("cms-news", "Medicare premiums rise for many seniors next year"),
    ("cms-news", "Medicaid recipients describe long waits for care"),
    ("fda-agency", "US regulators fine large bank over lending failures"),
    ("fda-agency", "Taiwan FDA warns Americans about tainted snacks"),
    ("fda-agency", "FDA breakthrough therapy designation sought from China regulator"),
    ("nih-news", "Pakistan NIH warns Americans travelling to the region"),
    ("nih-news", "NIH of India tells U.S. visitors about dengue"),
    ("va-news", "Australian Veterans Affairs reaches out to Americans"),
    ("va-news", "Veterans Affairs Canada updates benefits for U.S. residents"),
    ("va-news", "Richmond, VA council approves new parking rules"),
    ("va-news", "Australian Veterans Affairs department updates veterans benefits"),
    ("nih-news", "Pakistan NIH issues dengue advisory"),
    ("nih-news", "National Institute of Health in Islamabad warns of measles"),
    ("medical-devices", "MRI Software reports rise in retail footfall over the holidays"),
    ("medical-devices", "New AI smart glasses promise better photos for shoppers"),
])
def test_look_alikes_are_out(view, title):
    assert not scoped(view, title)


@pytest.mark.parametrize(("view", "title"), [
    ("fda-agency", "Indian drugmaker wins US FDA approval for generic injection"),
    ("fda-agency", "Taipei company says U.S. Food and Drug Administration cleared its scanner"),
    ("fda-agency", "Chinese biotech receives clearance from US regulators for its therapy"),
    ("fda-agency", "US drug regulator extends review"),
    ("fda-agency", "Company wins FDA breakthrough therapy designation"),
    ("cms-news", "CMS finalizes Medicare payment rule"),
    ("fda-agency", "Device maker announces 510(k) clearance for wound sensor"),
    ("fda-agency", "Company sets PDUFA date for rare disease drug"),
    ("fda-agency", "Biotech announces BLA submission for gene therapy"),
    ("fda-agency", "FDA expands warning to American shoppers over recalled lettuce"),
    ("cms-news", "Centers for Medicare & Medicaid Services proposes payment rule"),
    ("va-news", "Veterans Affairs hospital opens new clinic"),
    ("va-news", "VA benefits claims backlog falls"),
    ("nih-news", "NIH grant cuts hit university laboratories"),
    ("medical-devices", "Smart glasses cleared as a medical aid for patients with low vision"),
    ("medical-devices", "Hospital installs new MRI scanner"),
    ("semiconductors", "Taiwan FDA warns consumers about imported snack contamination"),
])
def test_real_reports_and_other_feeds_stay(view, title):
    assert scoped(view, title)


@pytest.mark.parametrize(("url", "kept"), [
    ("https://www.fda.gov/news/x", True), ("https://open.fda.gov/x", True),
    ("https://fda.gov.example.test/x", False), ("https://notfda.gov/x", False),
    ("https://example.test/fda.gov", False),
])
def test_only_the_real_host_counts(url, kept):
    assert scoped("fda-agency", "Agency posts update on supplies", url=url) is kept


def test_the_prompts_say_which_agency(monkeypatch):
    assert "United States Food and Drug Administration counts" in be._editorial_scope("FDA", "x")
    assert "state of Virginia" in be._editorial_scope("VA", "x")
    assert "medical purpose" in be._editorial_scope("Medical Devices", "x")


def test_look_alikes_never_reach_a_prompt_or_a_number(run):
    events = [story("tw", "Taiwan FDA warns consumers about imported snack contamination"),
              story("us", "U.S. FDA approves a new infusion pump for home use")]
    _, calls, (_, meta, sources, _) = run(events, picks(1), [fact(1)], writer(item(1, "Pump approved")),
                                          view="FDA", view_id="fda-agency")
    assert meta["desk_filtered"] == {"candidates": 1, "carried": 0}
    assert all("Taiwan" not in c for c in calls) and [s["link"] for s in sources] == ["https://site.test/us"]
    assert "curious reader, not an executive checklist" in calls[2]
    assert "one to three sentences, attribution preserved" in calls[2] and "publisher: Wire" in calls[2]
    assert calls[2].index("curious reader") < calls[2].index("HARD RULES")
