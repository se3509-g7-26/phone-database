"""Shared M5 acquisition policy."""
from datetime import timedelta

# The scheduler starts a run every eight hours (ops/crontab.txt). All three
# sources change continuously, and a run takes a little over two hours.
INTERVAL = timedelta(hours=8)
# At eight seconds/request, 420 model pages take ~56 min. Three runs a day
# fetch 1,260, so the 14,877-model catalog is re-read in twelve days, with two
# days of rotation slack.
MODEL_BUDGET = 420
MODEL_WINDOW = timedelta(days=14)
# Two intervals: one missed run is tolerated, two in a row are reported.
SOURCE_WINDOW = 2 * INTERVAL
# Models still listed by a brand page although their own page is gone (404 or
# 410). A few are normal; more than this means that the site has changed.
GONE_BUDGET = 20
CATALOG_PAGE_BUDGET = 600
WIKIDATA_PAGE_BUDGET = 20
WIKIPEDIA_ARTICLE_BUDGET = 5000
SOURCES = ('gsmarena', 'wikidata', 'wikipedia')


def source_freshness(con, now=None):
    return dict(con.execute("""
        SELECT source, MAX(retrieved_at)
        FROM raw_file WHERE (? IS NULL OR retrieved_at <= ?)
        GROUP BY source
    """, (now, now)))
