# Serving Layer Design — Cellphone Catalog Prices and Specifications

## 1. Questions

| Question | Who and when | Rules applied on each core query |
| --- | --- | --- |
| Q1. What is the average listed euro price for each brand in the Android cohort? | The team when it refreshes the EDA brand comparison | Current canonical observations, mapped Android, valid announcement year and trusted EUR prices. The mean uses only priced models. |
| Q2. In which announcement years does each brand have enough price data, and how many models also have RAM data? | The team whenever it refreshes the coverage table or selects years for a comparison | The same cohort and price rules, a single explicit storage/RAM pair, and the minimum annual coverage rule. The denominator includes unpriced models. |
| Q3. How does the listed euro price vary with RAM across the four brands? | The team when it refreshes the EDA scatter and when it checks which pairs are available for modeling | The same cohort and price rules, with both price and RAM present. Keep screen size for the sensitivity check. |

For each question, the existing core query is [m4_cohort.sql](../sql/queries/m4_cohort.sql). It pivots cleaned cells from the latest snapshot and takes parameters from the cohort policy in the measurement output below. The post-query operations in M4 and their corresponding serving queries are:

| Question | Cleaned core after the shared query | Serving layer |
| --- | --- | --- |
| Q1 | Group by brand, count all models and priced models, and average the non-null `price` values. | Sum the stored price amounts and observation counts separately. |
| Q2 | Group by brand and year, count models, usable prices and RAM-price pairs, then apply the coverage rule. | Sum the two availability counters and read the stored brand-year flag. |
| Q3 | Return model key, brand, year, RAM, price and screen size where both RAM and price are present. | Select the same fields from models with the stored pair flag. |

The cohort year is the source's announcement year. Retrieval timestamps are UTC and select the latest observation within a model's history. The analysis groups by the published year as written. This catalog spans markets, and the questions use annual cohorts, so market-specific holidays, weekends and local-day conversions have no role.

## 2. Design

```mermaid
flowchart LR
    P["phone_clean and core model identity"] --> B["build_serving.py"]
    C["specification_current<br/>cleaned current cells"] --> B
    B --> S["serving_phone<br/>PK and FK: phone_key<br/>current snapshot, brand, year<br/>price sum and counts, RAM, storage, display<br/>annual coverage flag"]
    S --> V["validate.py --serving"]
```

| Table | Grain | Source | Rebuild |
| --- | --- | --- | --- |
| `serving_phone` | One row per canonical catalog model in the M4 Android cohort. | Current cleaned specifications and the canonical model's current identity | Every pipeline run, in one SQLite transaction |

| Numeric column or expression | Additivity | How to use it |
| --- | --- | --- |
| `COUNT(*)` | Additive | One catalog model per row within the current build |
| `price_eur_sum`, `price_n` | Additive | Sum on the same currency and cohort. Each priced model contributes its amount and a count of one. An unpriced model contributes zero to both. |
| `ram_price_n` | Additive | One if the model has both an accepted single memory pair and a usable price |
| Mean price, price coverage, pair coverage | Non-additive | Divide the applicable sums by the price count or the model count |
| `ram_gb`, `storage_gb`, `display_in` | Non-additive | Per-model measurements for comparisons and features |
| `valid_brand_year` | Non-additive | Shared by all rows in the brand-year. Read it once per period using `MIN`. Use the underlying counts to evaluate any different grouping or threshold. |
| `announcement_year`, `phone_key` | Non-additive | Calendar label and identifier |

The build accepts mapped Android OS, an `ok` announcement year from 2010 to 2025, and the Samsung, Xiaomi, Huawei and Sony cohorts. Trusted numeric flags are `ok`, `unit_converted`, `unusual_low` and `unusual_high`. Price must explicitly be EUR. Memory requires an unambiguous RAM and storage pair from the cleaned layer. The pivot rejects repeated analytical fields that would otherwise be collapsed by `MAX`. A reviewed identity alias is excluded in favor of the canonical ID's own latest observation. The build flags each observed brand-year as valid when it has at least 20 models, at least 10 prices, and at least 50% price coverage. Both unpriced models and observed periods below threshold remain queryable.

### Serving queries

```sql
-- Q1
SELECT brand, COUNT(*) AS catalog_n, SUM(price_n) AS price_n,
       SUM(price_eur_sum) / NULLIF(SUM(price_n), 0) AS mean_eur
FROM serving_phone GROUP BY brand ORDER BY brand;

-- Q2
SELECT brand, announcement_year, COUNT(*) AS catalog_n, SUM(price_n) AS price_n,
       SUM(ram_price_n) AS joint_n, 1.0 * SUM(price_n) / COUNT(*) AS price_coverage,
       MIN(valid_brand_year) AS eligible
FROM serving_phone GROUP BY brand, announcement_year ORDER BY brand, announcement_year;

-- Q3
SELECT phone_key, brand, announcement_year, ram_gb, price_eur_sum, display_in
FROM serving_phone WHERE ram_price_n = 1 ORDER BY phone_key;
```

### Why a single table

All three questions use the same model-level observation and group by brand or a single year label. Separate brand and date dimensions would normalize repeated labels but add joins without supplying additional attributes the queries need. A model dimension would pay off when independently verified prices arrive at a different grain, such as one price per model configuration, market and launch date. A market/date dimension could then support local launch calendars and currency comparisons across multiple fact tables.

## 3. History

All three questions describe the catalog as observed in the latest available snapshots. Corrections can therefore change a previously printed cohort result after a rebuild.

| Attribute | Policy | Reason |
| --- | --- | --- |
| Model name | Type 1 | Use the latest published spelling for the same model ID. |
| Brand | Type 1 | Derive the brand from the current name prefix, matching M4. A corrected prefix moves the model to the corrected brand. |
| Announcement year | Type 1 | Use the source's corrected announcement cohort. |
| OS family | Type 1 | Use the current cleaned OS mapping to evaluate cohort membership. |
| EUR catalog amount | Type 1 | Answers describe the latest catalog amount. Landed snapshots preserve prior observed amounts. |
| RAM and storage | Type 1 | Use the current unambiguous configuration text for the same model. |
| Display size | Type 1 | Use the latest parsed measurement for the same model. |
| Retrieval timestamp | Type 1 | Identifies the latest observation used by this rebuild. Earlier timestamps are preserved in the core snapshots. |
| Coverage, price and pair indicators | Derived each rebuild | They follow the current observations and the documented cohort rules. |

### Evidence from the landed snapshots

[m6_history.sql](../sql/queries/m6_history.sql) compares successive raw observations for each ID, including transitions between an absent field and a reported value. The comparison uses ordered arrays so repeated cells are visible. The full result is in the measurement output. A model with a single usable snapshot gives no before-and-after evidence. An observed text change establishes what had changed by the next retrieval. The effective date and reason require separate source evidence.

The landed extract has four successive snapshot pairs. None shows a change in the audited fields, and the reviewed identity map has zero aliases. The limited repeat coverage supports a current-observation design for these questions. It leaves identity reuse and longer-term attribute stability open.

```sql
WITH repeated AS (
    SELECT phone_key FROM phone_snapshot GROUP BY phone_key HAVING COUNT(*) > 1
), attributes(field) AS (
    VALUES ('name'), ('brand'), ('price'), ('year'), ('os'), ('internalmemory'), ('displaysize')
), observations AS (
    SELECT o.phone_key, o.retrieved_at, a.field,
           CASE WHEN a.field = 'name' THEN json_array(o.name)
                WHEN a.field = 'brand' THEN json_array(substr(o.name, 1, instr(o.name || ' ', ' ') - 1))
                ELSE (SELECT json_group_array(value_text) FROM (
                    SELECT s.value_text FROM specification s
                    WHERE s.phone_key = o.phone_key AND s.retrieved_at = o.retrieved_at
                      AND s.source_field = a.field
                    ORDER BY s.row_number
                ))
           END AS observed
    FROM phone_snapshot o JOIN repeated USING (phone_key) CROSS JOIN attributes a
), compared AS (
    SELECT *, LAG(observed) OVER (
        PARTITION BY phone_key, field ORDER BY retrieved_at
    ) AS previous
    FROM observations
)
SELECT a.field, COUNT(c.previous) AS compared_pairs,
       COUNT(CASE WHEN c.previous IS NOT NULL AND c.observed IS NOT c.previous THEN 1 END) AS changed_pairs,
       GROUP_CONCAT(CASE WHEN c.previous IS NOT NULL AND c.observed IS NOT c.previous
                         THEN p.source_id END) AS changed_source_ids
FROM attributes a LEFT JOIN compared c USING (field) LEFT JOIN phone p USING (phone_key)
GROUP BY a.field ORDER BY a.field;
```

A change confirmed as a correction stays with the same ID. A confirmed reuse of an ID for different hardware would need a separate canonical entity and an explicit snapshot-to-entity mapping before serving both sides of the break. The reviewed alias CSV remains the source of deliberate same-entity mappings. Similar names and Wikidata links are insufficient to merge models.

## 4. Physical design

### Size, growth, plans and timings

The fresh offline build is 279,486,464 bytes. The largest tables are `specification` and `specification_clean`, with 598,283 rows each. The initial capture landed a mean of 199,427.67 specification cells per UTC day over its three calendar days. Sustaining that rate would put the largest table at 100 times its size after another 297 days. This is a capture-rate scenario. The archive covers the initial crawl, so the result gives no estimate of steady scheduled acquisition.

| Question | SQLite plan | Median of five after warm-up | What it does |
| --- | --- | ---: | --- |
| Q1 | `SCAN serving_phone \| USE TEMP B-TREE FOR GROUP BY` | 0.771 ms | Reads all models and groups them by brand. |
| Q2 | `SCAN serving_phone \| USE TEMP B-TREE FOR GROUP BY` | 1.307 ms | Reads all models and groups them by brand and year. |
| Q3 | `SCAN serving_phone` | 0.939 ms | Scans model-key order and filters by the stored pair counter. |

The core and serving versions agree on all three outputs. Q1's four brand means are printed below. Q2 returns 61 observed brand-years, 27 below the threshold. Q3 returns 560 complete pairs. The plans and timings cover the SQL query and retrieval of all its rows.

### Indexes and storage

The serving table has its integer primary key and zero secondary indexes. The three queries scan the table, and each takes under 1.4 ms on this build. The inherited core indexes support normalized tables and do not appear in these serving plans.

SQLite fits the current 1,625-row serving table and keeps builds and queries in the pipeline's existing database. A scratch table with the same serving schema and 162,500 synthetic rows occupied 13,987,840 bytes. Q2 used the same grouping plan and took about 145 ms. The scratch copy repeats the observed distribution and coverage flags for timing. If annual coverage starts running on every dashboard request at that size, first benchmark a brand-year summary with additive counts. Consider a columnar store once several recurring queries need to scan much larger fact tables.

### Table or view

`serving_phone` is a materialized table because the pipeline can reconcile its stored values and annual flags before treating a run as successful, and repeated reads avoid the core pivot.
Consumers should read after the runner reports success. The serving table is committed before the validator starts because the validator runs in its own process.

### Measurement output

~~~text
SQLite 3.53.4 | phones.db: 279,486,464 bytes
  article_revision              1,806 rows
  currency_map                      7 rows
  field_rule_map                    6 rows
  os_category_map                  43 rows
  phone                        14,877 rows
  phone_clean                  14,877 rows
  phone_identity_map                0 rows
  phone_item_link               2,566 rows
  phone_snapshot               14,881 rows
  quarantine                       11 rows
  raw_file                     15,565 rows
  serving_phone                 1,625 rows
  specification               598,283 rows
  specification_clean         598,283 rows
  wikidata_item                 2,539 rows
  wikipedia_article             1,806 rows
  Serving secondary indexes: none
Growth: specification, 2026-10-09 to 2026-10-11 UTC inclusive (3 days), 199,427.67 rows/day; 297 more days to 100x at this rate
Snapshot changes (raw field, successive pairs, changed pairs, GSMArena IDs):
  brand 4 0 None
  displaysize 4 0 None
  internalmemory 4 0 None
  name 4 0 None
  os 4 0 None
  price 4 0 None
  year 4 0 None
Reviewed identity aliases: 0
Cohort policy: {"brands": ["Samsung", "Xiaomi", "Huawei", "Sony"], "currency": "EUR", "end_year": 2025, "flags": ["ok", "unit_converted", "unusual_low", "unusual_high"], "min_coverage": 0.5, "min_models": 20, "min_prices": 10, "os": "Android", "start_year": 2010}
Q1 core = serving (brand, catalog n, price n, mean EUR)
  Huawei: 303, 298, 283.054
  Samsung: 715, 624, 266.177
  Sony: 156, 145, 256.455
  Xiaomi: 451, 375, 283.154
Q2 core = serving: 61 observed brand-years, 27 below coverage
Q3 core = serving: 560 paired models
Q1 Brand mean EUR catalog price
  plan: SCAN serving_phone | USE TEMP B-TREE FOR GROUP BY
  median: 0.771 ms
Q2 Annual price and RAM-price coverage
  plan: SCAN serving_phone | USE TEMP B-TREE FOR GROUP BY
  median: 1.307 ms
Q3 RAM and EUR catalog price pairs
  plan: SCAN serving_phone
  median: 0.939 ms
Synthetic Q2 at 100x: 162,500 rows, 13,987,840 bytes
  plan: SCAN serving_phone | USE TEMP B-TREE FOR GROUP BY
  median: 144.736 ms
~~~

## 5. Validation

The runner invokes `validate.py --serving`. Running `validate.py` without the flag still supports the M3 workflow on a cleaned-only database. A foreign key enforces the cleaned model reference. It is deferred because the cleaning transaction replaces the referenced rows in place. The provenance check additionally verifies each serving row points to that model's current snapshot. There are no serving dimensions or Type 2 intervals to validate.

The five drills ran through the real runner on a landed fixture with 21 eligible models and a separate database and log. Each case reached `src/validate.py`, which logged the STOP before the runner returned exit 1.

| Level | Drill | Validator output | Runner exit |
| --- | --- | --- | --- |
| STOP | `drop`, remove one eligible model | `serving row reconciliation  serving=20 core=21` | 1 |
| STOP | `swap`, exchange an eligible key for an out-of-cohort key | `serving keys exactly once  missing=1 unexpected=1 duplicate_rows=0`. Row reconciliation still passed, 21 against 21. | 1 |
| STOP | `snapshot`, replace the timestamp with a nonexistent observation | `serving snapshot references  invalid_snapshots=1` | 1 |
| STOP | `amount`, add EUR 1 to one priced row | `serving values and additive parts  row_value_mismatches=1 brand_year_mean_mismatches=1` | 1 |
| STOP | `coverage`, flip one row's flag | `serving coverage flags  flag_mismatches=1` | 1 |
| WARN | Observed periods below the coverage threshold | The log prints the invalid period count and the total. | 0 for this warning alone |

Two offline pipeline runs at `2026-12-06T13:00:00Z` against the same landed archive produced identical values across all 1,625 serving rows, ordered by primary key. The replay used a copy of the fresh database and its own log. In the fixture, a fault injected after the old table was dropped and its replacement created verified that rolling back the build restored every previous row.

To repeat a drill with landed data, use a disposable database and run log. Each normal rebuild restores serving contents from the cleaned layer.

```sh
python src/run_pipeline.py --skip-ingest --db tmp/drill.db --log tmp/drill-log.db --serving-drill swap
python -m unittest discover -s tests -p test_serving.py -v
```

## 6. Limits

The amounts are catalog quotes in explicit EUR. Questions about original launch MSRP, country-specific prices, configuration prices or device-class comparisons require additional verified evidence. The latest-snapshot design also cannot answer what the analyst would have seen at an arbitrary past date. That question would justify a separate snapshot-grain fact, with retrieval time clearly identified as observation time. Counts cover the landed Android cohort. Unobserved brand-years have no serving rows, and the source's mix of tablets, foldables and phones limits device-class interpretations.
