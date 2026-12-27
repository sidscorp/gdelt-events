"""The reader's time zone on the server paint. Synthetic data."""
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))

from routes import pages  # noqa: E402
from test_ssr_server import client, warm  # noqa: E402, F401

YEAR = datetime.now(timezone.utc).year


@pytest.mark.parametrize(("cookie", "zone"), [
    (None, "America/New_York"), ("Nowhere/Else", "America/New_York"), ("UTC", "UTC"),
    ("Asia/Kolkata", "Asia/Kolkata"),
])
def test_the_server_clock_uses_the_chosen_zone_or_eastern(client, warm, cookie, zone):
    if cookie:
        client.set_cookie("dashClockTz", cookie)
    html = client.get("/").get_data(as_text=True)
    shown = re.search(r'id="headerClockTime"[^>]*>([^<]*)<', html).group(1)
    assert shown.endswith(datetime.now(ZoneInfo(zone)).strftime("%Z"))
    assert f'<option value="{zone}" selected>' in html.split('id="readingZone"')[1].split("</select>")[0]


@pytest.mark.parametrize(("stamp", "written", "zone", "shown"), [
    (f"{YEAR}0701023000", "Jul 1, 02:30", "America/New_York", "Jun 30, 22:30 EDT"),
    (f"{YEAR}0115023000", "Jan 15, 02:30", "America/New_York", "Jan 14, 21:30 EST"),
    (f"{YEAR}1226224600", "Dec 26, 22:46", "UTC", "Dec 26, 22:46 UTC"),
    (f"{YEAR}0101023000", "Jan 1, 02:30", "America/New_York", f"Dec 31, {YEAR - 1}, 21:30 EST"),
])
def test_cached_coverage_dates_are_painted_in_the_zone(stamp, written, zone, shown):
    sources = [{"carried": True, "latest_seen": stamp, "link": "https://a.test/x"}]
    text = f"## Now\n\n- **Head** — [ONGOING] {written} UTC · Words [1]\n"
    painted = pages._render_briefing_markdown(text, sources, zone)
    assert f">{shown}</time>" in painted and f"{written} UTC ·" not in painted.replace(shown, "")
    assert f"{written} UTC" in pages._render_briefing_markdown(text, sources)
    assert "<time" not in pages._render_briefing_markdown(text, [dict(sources[0], carried=False)], zone)


def test_shipped_scripts_in_node():
    import subprocess

    subprocess.run(["node", str(ROOT / "tests/js/reader_zone.mjs")], check=True, timeout=60)
