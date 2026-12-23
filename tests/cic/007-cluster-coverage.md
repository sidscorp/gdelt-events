# Cluster coverage (#10)

Pending browser check. Open Explore source articles on the global feed in
Top stories and find an event with multiple articles.

1. Expand the source count by click or Enter. Expect the URL to stay put.
2. Compare the count with the distinct domains listed, including the
   headline source. Repeated articles from one domain count once.
3. Collapse the list and follow View event. Expect the same event at
   `/event/<cluster_id>`. Return and check a singleton for an absent count
   and event link.

Pending live golden query. Choose a known multi-source event in the same
window and confirm the ranked feed returns one card for its ID, with
`size > 1` and a source count matching its distinct member domains.
