"""Domain classifications shared by clustering, feed cards and briefing audits."""

# Syndication/aggregator hosts: a story known ONLY through one of these has no
# original reporting behind it in the briefing's inputs.
AGGREGATORS = {"article.wn.com", "wn.com", "msn.com", "news.google.com", "newsbreak.com",
               "flipboard.com", "ground.news", "yahoo.com", "news.yahoo.com", "headtopics.com",
               "newsnow.co.uk", "inkl.com", "dailyhunt.in", "newsbreakapp.com"}

# Source authority tiers for representative selection.
TIER1 = {
    "reuters.com", "apnews.com", "bloomberg.com", "nytimes.com", "wsj.com",
    "washingtonpost.com", "bbc.com", "bbc.co.uk", "theguardian.com", "ft.com",
    "cnn.com", "npr.org", "aljazeera.com", "abcnews.go.com", "cnbc.com",
    "politico.com", "axios.com", "economist.com", "apnews.com",
}
TIER2 = {
    "forbes.com", "businessinsider.com", "thehill.com", "usatoday.com",
    "latimes.com", "time.com", "newsweek.com", "fortune.com", "nbcnews.com",
    "cbsnews.com", "theverge.com", "techcrunch.com", "arstechnica.com",
}


def authority(domain):
    """Inherit the publisher's tier only across complete DNS labels."""
    host = (domain or "").lower().removeprefix("www.")
    while host:
        if host in TIER1:
            return 3
        if host in TIER2:
            return 2
        host = host.partition(".")[2]
    return 1
