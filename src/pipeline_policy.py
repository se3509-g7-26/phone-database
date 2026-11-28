"""Shared M5 acquisition policy."""
from datetime import timedelta

# At eight seconds/request, 1,250 model pages take ~2h47m. The old 14,877
# model catalog fits in twelve daily batches, with two days of rotation slack.
MODEL_BUDGET = 1250
MODEL_WINDOW = timedelta(days=14)
SOURCE_WINDOW = timedelta(hours=36)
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
