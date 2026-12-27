"""Reports about an agency's remit that the topic tagger did not catch.

Read only, for related reporting on the four agency pages. Nothing here reaches
the main or earlier candidate lists.
"""
import logging
from datetime import timedelta

import duckdb

log = logging.getLogger("dashboard.requests")

DAYS = 7
_QUERY = '''WITH matched AS (
 SELECT g.url, g.crawled_at, coalesce(nullif(g.outlet_name,''),g.domain) AS outlet, g.title, left(g.description,400) AS description,
 regexp_matches(g.title||' '||coalesce(left(g.description,400),''), ?) AS terminology
 FROM gal g ANTI JOIN (SELECT article_id FROM article_tags WHERE category=? AND source_type='gal') t ON t.article_id=g.url
 WHERE g.language='en' AND g.crawled_at BETWEEN ? AND ? AND g.title IS NOT NULL
 AND (regexp_matches(g.title||' '||coalesce(left(g.description,400),''), ?) OR (regexp_matches(g.title||' '||coalesce(left(g.description,400),''), ?) AND (EXISTS(SELECT 1 FROM article_tags z WHERE z.article_id=g.url AND z.source_type='gal' AND z.category IN ('medical_devices','public_health','fda_agency','cms_news','nih_news','va_news')) OR {company_g})))
), origins AS (
 SELECT m.*, EXISTS(SELECT 1 FROM article_tags a WHERE a.source_type='gal' AND a.article_id=m.url AND a.category IN ('medical_devices','public_health','fda_agency','cms_news','nih_news','va_news')) AS adjacent,
 {company} AS company FROM matched m
), ranked AS (
 SELECT *, row_number() OVER (PARTITION BY terminology,adjacent,company ORDER BY crawled_at DESC,url) AS pos FROM origins)
SELECT url,crawled_at,outlet,title,description,adjacent,company,terminology FROM ranked WHERE pos<=80 ORDER BY crawled_at DESC,url'''
# Companies named in the device registry, which only the FDA page draws on.
_COMPANY = "EXISTS(SELECT 1 FROM fda_match_cache f WHERE f.source_type='gal' AND f.article_id=m.url)"
_TERMS = {
    'fda-agency': r'\b(FDA|USFDA|PDUFA|Food and Drug Administration|510\(k\)|(?i:new drug application|biologics license application|premarket approval|drug approval|drug recall|food recall|medical device recall|drug regulator|health regulators|voluntary recall|recalls? .*salmonella))',
    'nih-news': r'\b(NIH|National Institutes of Health|National (Cancer|Eye|Human Genome Research) Institute|National Library of Medicine|National Heart, Lung|National Institute (of|on)|(?i:federal (biomedical|health|medical) research))\b',
    'cms-news': r'\b((?i:medicare|medicaid)|CHIP|Centers for Medicare)\b',
    'va-news': r"\b(VA (?i:hospitals?|medical|health|claims?|benefits?|clinics?|disability|announces|proposes|launches|expands)|Veterans Affairs|(?i:veterans?['’]? (care|health|benefits|claims|housing|services|disability|mental health)))\b",
}
# Narrower names that count only beside a health topic tag or a registry match.
_BRIDGE = {
    'fda-agency': r'(?i)\b(premarket|investigational new drug|breakthrough (device|therapy) designation|U\.?S\.? (clearance|approval|recall)|IND application|biologics licen[cs]e)\b',
    'nih-news': r'\b(NCI|NIMH|NIAID|NHLBI|NIDA)\b',
    'va-news': r'\b(VHA|Veterans Health Administration|Veterans Benefits Administration|Veterans Health Care)\b',
    'cms-news': r'\b(CHIP|Children.s Health Insurance Program|Part D premiums|Part B premiums|Medigap)\b',
}


def _event(row):
    url, crawled_at, outlet, title, description, adjacent, company, terminology = row
    return {"title": title, "description": description or "", "url": url, "link": url, "outlet": outlet,
            "n_sources": 1, "first_seen": crawled_at, "latest_seen": crawled_at, "_interest_only": True,
            "_paths": ["terminology"] * bool(terminology) + ["adjacent"] * bool(adjacent)
                      + ["registry"] * bool(company)}


def _failure(partial=False):
    return {"_interest_only": True, "_interest_failed": True, "_interest_partial": partial}


def retrieve(con, view_id, category, now):
    """The last week's matching reports not tagged for this desk. ``now`` is naive UTC.

    A failed or incomplete query is reported as an entry without a report in it.
    """
    if view_id not in _TERMS:
        return []
    parameters = [_TERMS[view_id], category, int((now - timedelta(days=DAYS)).strftime('%Y%m%d%H%M%S')),
                  int(now.strftime('%Y%m%d%H%M%S')), _TERMS[view_id], _BRIDGE[view_id]]

    def run(company):
        query = _QUERY.replace("{company_g}", company.replace("m.url", "g.url")).replace("{company}", company)
        return [_event(row) for row in con.execute(query, parameters).fetchall()]

    try:
        if view_id != "fda-agency":
            return run("FALSE")
        try:
            return run(_COMPANY)
        except duckdb.CatalogException:      # no registry match table on this install
            return run("FALSE") + [_failure(partial=True)]
    except Exception:
        log.warning("agency retrieval failed for %s", view_id, exc_info=True)
        return [_failure()]
