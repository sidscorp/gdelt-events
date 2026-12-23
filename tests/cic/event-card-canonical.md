# Canonical event cards (#54)

Use a fixture feed with three multi-member events. Include an aggregator,
two publishers with different authority tiers and a tie by authority.

1. Compare each primary card on first paint and after the feed loads.
2. Open the headline link and match the URL to a single stored member.
   Check its headline, outlet or domain, description and image against the card.
   Missing photos and descriptions must stay absent.
3. Expect a non-aggregator first, then the higher authority tier, then
   the newest crawl. The event time may reflect more recent coverage.
4. Repeat on a topic feed and in date order using the matching articles.
