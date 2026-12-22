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

All three questions describe the catalog as observed in the latest available snapshots. Corrections can therefore change a previously printed cohort result after a rebuild. The question for each attribute is whether last month's answer should change if the value changed tomorrow; the evidence below shows what the source actually changed in its first week of scheduled re-reads.

| Attribute | Policy | Reason |
| --- | --- | --- |
| Model name | Type 1 | Use the latest published spelling for the same model ID. No name changed in 6,611 re-read pairs. |
| Brand | Type 1 | Derive the brand from the current name prefix, matching M4. A corrected prefix moves the model to the corrected brand. No brand prefix changed. |
| Announcement year | Type 1 | Use the source's corrected announcement cohort. The 17 text changes only appended a release date; the parsed year changed in none. |
| OS family | Type 1 | Use the current cleaned OS mapping to evaluate cohort membership. The 193 text changes were newer upgrade versions ("upgradable to iOS 27" → "27.2"); the mapped family changed in none. |
| EUR catalog amount | Type 1 | The questions ask for the current listed price, and the source's price is a shop quote, not a launch price, so a newer quote should replace the older one. 44 cleaned EUR amounts changed, 15 of them in the cohort. Every earlier amount stays in `phone_snapshot` and `specification_clean`, so a type 2 price can be built from the core if a question needs the price as of a date. |
| RAM and storage | Type 1 | Use the current unambiguous configuration text for the same model. The 8 text changes added configurations to models that already had several, which the single-pair rule does not use; no cleaned value changed. |
| Display size | Type 1 | Use the latest parsed measurement for the same model. The 5 text changes recomputed the area and screen-to-body ratio; the size in inches changed in none. |
| Retrieval timestamp | Type 1 | Identifies the latest observation used by this rebuild. Earlier timestamps are preserved in the core snapshots. |
| Coverage, price and pair indicators | Derived each rebuild | They follow the current observations and the documented cohort rules. |

### Evidence from the landed snapshots

[m6_history.sql](../sql/queries/m6_history.sql) compares successive raw observations for each ID, including transitions between an absent field and a reported value. The comparison uses ordered arrays so repeated cells are visible. The full result is in the measurement output. A model with a single usable snapshot gives no before-and-after evidence. An observed text change establishes what had changed by the next retrieval. The effective date and reason require separate source evidence.

The schedule re-reads 420 models every eight hours, so by 8 December 2026 the core held 21,601 snapshots of 14,990 models: 6,611 pairs of successive snapshots of the same model, most of them an October M1 page and a December page. Two queries compare them, both printed by `measure.py`:

- [m6_history.sql](../sql/queries/m6_history.sql) compares the raw text of each field, below.
- [m6_cleaned_changes.sql](../sql/queries/m6_cleaned_changes.sql) compares the cleaned values the serving table uses, with the same flags and currency as the build.

| Field | Raw text changed | Cleaned value changed | Changed in `serving_phone` | What changed |
| --- | ---: | ---: | ---: | --- |
| name, brand | 0 | 0 | 0 | — |
| announcement year | 17 | 0 | 0 | ". Released 2021, July" appended to the announcement date |
| OS | 193 | 0 | 0 | the newest upgrade version, e.g. "iOS 15, upgradable to iOS 27" → "… 27.2" |
| price | 229 | 44 | 15 | shop prices, e.g. "$ 158.99 / € 168.99 / £ 144.00" → "$ 169.99 / € 161.90 / £ 159.00" |
| RAM and storage | 8 | 0 | 0 | a configuration added to the list |
| display | 5 | 0 | 0 | area and screen-to-body ratio recomputed |

Most raw price changes are in cells that list several currencies. M3 leaves those unresolved, so the change never reaches a cleaned EUR amount. The reverse also happens: GSMArena 13804's "About 2300 EUR" became "$ 2,699.00 / € 2,299.00 / £ 1,999.00", so its EUR amount left the cleaned layer. A changed cleaned price can therefore be a price that appeared or disappeared, not only a new amount. The 15 cohort changes did move the answers: between the 6 December build on the M1 archive and 8 December, Q1's Sony mean went from EUR 256.455 (145 priced models) to EUR 252.014 (144), and Xiaomi's from 283.154 (375) to 282.906 (378). For a question about the current listed price that is the intended behaviour, and the change is visible because the core keeps every snapshot. The reviewed identity map has zero aliases.

A change is dated by the snapshot that first saw it, not by when the source made it. The error is bounded by the time since the previous snapshot of that model: up to eight weeks for an October page re-read in December, and about 12 days (14 at most) once the rotation has re-read every model.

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

On 8 December 2026 the database is 411,312,128 bytes. The largest tables are `specification` and `specification_clean`, with 868,683 rows each; `serving_phone` has 1,625. In the seven days before the last landing (7 December, 21:06 UTC) the schedule landed 270,400 specification rows, 38,629 a day: about 17,000 per eight-hour run, because each run re-reads 420 model pages of about 40 cells. The week includes the two runs missed on purpose on 2 December and one run that failed on a Wikidata timeout on 6 December, so a full week of 21 runs is closer to 51,000 rows a day. At the measured rate the largest table reaches 100 times its size in 2,226 more days, about six years; at 51,000 a day, in about four and a half. The rate stays flat as long as the model budget does, because it depends on pages re-read, not on catalog growth. `serving_phone` does not grow with the run count at all: it has one row per current model.

| Question | SQLite plan | Median of five after warm-up | What it does |
| --- | --- | ---: | --- |
| Q1 | `SCAN serving_phone \| USE TEMP B-TREE FOR GROUP BY` | 0.503 ms | Reads all models and groups them by brand. |
| Q2 | `SCAN serving_phone \| USE TEMP B-TREE FOR GROUP BY` | 1.074 ms | Reads all models and groups them by brand and year. |
| Q3 | `SCAN serving_phone` | 0.671 ms | Scans model-key order and filters by the stored pair counter. |

The core and serving versions agree on all three outputs. Q1's four brand means are printed below. Q2 returns 61 observed brand-years, 27 below the threshold. Q3 returns 560 complete pairs. The plans and timings cover the SQL query and retrieval of all its rows.

### Indexes and storage

The serving table has its integer primary key and zero secondary indexes. The three queries scan the table, and each takes under 1.1 ms on this build. The inherited core indexes support normalized tables and do not appear in these serving plans.

SQLite fits the current 1,625-row serving table and keeps builds and queries in the pipeline's existing database. A scratch table with the same serving schema and 162,500 synthetic rows occupied 13,963,264 bytes. Q2 used the same grouping plan and took about 139 ms. The scratch copy repeats the observed distribution and coverage flags for timing. If annual coverage starts running on every dashboard request at that size, first benchmark a brand-year summary with additive counts. Consider a columnar store once several recurring queries need to scan much larger fact tables.

### Table or view

`serving_phone` is a materialized table because the pipeline can reconcile its stored values and annual flags before treating a run as successful, and repeated reads avoid the core pivot.
Consumers should read after the runner reports success. The serving table is committed before the validator starts because the validator runs in its own process.

### Measurement output

From the scheduled database on 8 December 2026, 04:17 Istanbul time (SQLite 3.46.1, Linux); it is replaced by the output from a fresh `--skip-ingest` build on the day we tag.

~~~text
SQLite 3.46.1 | phones.db: 411,312,128 bytes
  article_revision              2,522 rows
  currency_map                      7 rows
  field_rule_map                    6 rows
  os_category_map                  43 rows
  phone                        14,990 rows
  phone_clean                  14,990 rows
  phone_identity_map                0 rows
  phone_item_link               2,582 rows
  phone_snapshot               21,601 rows
  quarantine                      159 rows
  raw_file                     29,451 rows
  serving_phone                 1,625 rows
  specification               868,683 rows
  specification_clean         868,683 rows
  wikidata_item                 2,554 rows
  wikipedia_article             1,825 rows
  Serving secondary indexes: none
Growth: specification, 270,400 rows landed in the 7 days before 2026-12-07T21:06Z, 38,628.57 rows/day; 2,226 more days to 100x at this rate
Snapshot changes (raw field, successive pairs, changed pairs, GSMArena IDs):
  brand 6611 0 None
  displaysize 6611 5 14874,14801,14800,14897,14283
  internalmemory 6611 8 13503,10976,12931,14897,14971,14949,14683,14215
  name 6611 0 None
  os 6611 193 9848,9847,9846,11103,11102,11089,11861,12557,13317,13395,7242,7243,8064,8065,8573,8131,13804,7969,8858,9320,9318,9319,12540,13979,13987,14014,13988,14474,11037,10918,11229,11903,11908,12170,12546,12545,13219,13218,13220,13217,13478,12583,12584,13265,13662,14066,12637,12638,13346,14041,12176,12555,13679,11429,12705,13497,14378,6761,11268,12070,12824,14379,12833,13680,11290,13967,13801,10626,10954,10596,11253,11251,12082,12520,12024,12773,13262,12771,13610,14042,13322,12252,13192,13712,10906,12418,13147,13826,12389,12626,13472,12689,13444,12750,14323,10217,10509,10510,10508,10237,11104,11862,11860,11773,12559,12558,12548,13316,13315,13123,14050,13502,14049,13964,14487,14934,14716,14133,13318,13319,14131,14132,14937,14936,12561,12562,12560,14130,14935,14229,14837,14838,13050,13049,13799,13742,13798,14605,14522,14604,12786,13480,14232,14231,14940,14518,11991,13897,12756,14897,13490,14176,11177,11856,13518,14311,13521,14314,11503,13466,13465,12192,12943,12942,12940,13947,13946,13944,14607,12451,12962,14044,13889,14497,13461,14006,14003,14683,14806,13460,13705,13701,13793,13747,14498,14499,14528,14421,13290,13276,13347,13505,13504
  price 6611 229 13885,9848,9846,11103,11102,11089,11861,12557,13317,13395,13804,9320,13653,13955,13979,13987,14014,13988,14474,14799,14874,11059,11037,10918,11903,11908,12170,12546,12545,12937,13219,13218,13220,13217,13478,12265,14088,14860,13224,12543,13151,11234,11893,12725,12727,13477,10747,10806,10289,10960,12135,13200,13166,13407,11684,10810,12159,11244,12583,12584,13265,13662,14066,12151,12004,12637,12638,13346,14041,10948,10873,11373,12555,13679,10149,10753,10648,11429,12705,13497,14378,10641,10631,11039,11268,12070,12824,14379,12833,13967,12896,13801,10081,10040,10626,10954,10596,11253,11251,12082,12520,12024,12773,13262,12771,13610,14042,13322,11600,12784,12252,13192,13712,12418,13147,13826,11521,12263,13003,13843,14660,10851,11838,11099,11285,12013,12389,12626,13329,13328,13472,14134,10758,10802,11060,12328,13102,12689,13291,14037,14005,13737,10247,11336,12188,12750,14323,10217,10509,10510,10508,10237,11104,11862,11860,11773,12559,12558,12548,13316,13315,13123,14050,13502,14049,13964,14487,14934,14716,14133,13318,14131,14132,14937,14936,12560,14130,14935,12780,12746,13503,12820,14854,14735,14801,14800,13304,13153,13050,12948,13049,13281,13799,13742,13798,14605,14522,14604,14738,12297,12377,12148,12786,13581,13480,14341,14231,13202,13982,14518,14897,14971,13938,12721,12748,13490,13138,13465,12172,12943,12942,12940,13946,13944,14114,14167,12733,14499,14304
  year 6611 17 12140,10715,10784,10785,11054,11053,11647,11882,11986,11648,11881,11880,14857,10976,11141,11766,11300
Cleaned value changes (value, successive pairs, changed pairs, changed in serving_phone):
  os family 6611 0 0
  announcement year 6611 0 0
  EUR price 6611 44 15
  RAM GB 6611 0 0
  storage GB 6611 0 0
  display inches 6611 0 0
Reviewed identity aliases: 0
Cohort policy: {"brands": ["Samsung", "Xiaomi", "Huawei", "Sony"], "currency": "EUR", "end_year": 2025, "flags": ["ok", "unit_converted", "unusual_low", "unusual_high"], "min_coverage": 0.5, "min_models": 20, "min_prices": 10, "os": "Android", "start_year": 2010}
Q1 core = serving (brand, catalog n, price n, mean EUR)
  Huawei: 303, 298, 283.054
  Samsung: 715, 624, 266.113
  Sony: 156, 144, 252.014
  Xiaomi: 451, 378, 282.906
Q2 core = serving: 61 observed brand-years, 27 below coverage
Q3 core = serving: 560 paired models
Q1 Brand mean EUR catalog price
  plan: SCAN serving_phone | USE TEMP B-TREE FOR GROUP BY
  median: 0.503 ms
Q2 Annual price and RAM-price coverage
  plan: SCAN serving_phone | USE TEMP B-TREE FOR GROUP BY
  median: 1.074 ms
Q3 RAM and EUR catalog price pairs
  plan: SCAN serving_phone
  median: 0.671 ms
Synthetic Q2 at 100x: 162,500 rows, 13,963,264 bytes
  plan: SCAN serving_phone | USE TEMP B-TREE FOR GROUP BY
  median: 139.365 ms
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

## 7. Training table (M7)

`training_phone` is the input of the price model. `src/build_training.py` rebuilds it from `serving_phone` on every pipeline run, right after the serving build, with [m7_training.sql](../sql/queries/m7_training.sql). It reads no other table, so it covers the same four brands, Android and EUR cohort.

**Grain.** One row per priced catalog model in `serving_phone` (`price_n = 1`). A row stands for one prediction, made when the model is announced. Unpriced models have no target and get no row.

| Column | Content | Role |
| --- | --- | --- |
| `phone_key` | Key of the same model in `serving_phone` | Identifier |
| `brand` | `serving_phone.brand` | Feature, through the brand's mean price level only |
| `target_year` | `serving_phone.announcement_year` | Splits training years from test years. Not a feature. |
| `price_eur` | `serving_phone.price_eur_sum` | The listed price behind the target, used for the EUR error |
| `log_price` | Natural logarithm of `price_eur` | Target |
| `display_in` | `serving_phone.display_in`, NULL if unknown | Feature |
| `ram_gb`, `storage_gb` | The same columns of `serving_phone`, NULL without a single unambiguous pair | Features |
| `feature_year` | `target_year - 1` | The calendar year the brand history describes. Read by the STOP check, not by the model. |
| `brand_prev_n` | Number of the brand's priced models announced in `feature_year` | Tells "no history" (0) from a mean. Not a feature. |
| `brand_prev_log_price` | Mean `ln(price)` of those models, NULL when `brand_prev_n = 0` | Feature |

The history joins on the calendar year, not on the brand's previous row. A brand with no priced model in `feature_year` gets no history instead of an older year's prices.

### Schema

From [training_schema.sql](../sql/training_schema.sql):

```sql
CREATE TABLE training_phone (
    phone_key INTEGER PRIMARY KEY NOT NULL,
    brand TEXT NOT NULL,
    target_year INTEGER NOT NULL,
    price_eur REAL NOT NULL CHECK(price_eur > 0),
    log_price REAL NOT NULL,
    display_in REAL,
    ram_gb REAL,
    storage_gb REAL,
    feature_year INTEGER NOT NULL,
    brand_prev_n INTEGER NOT NULL CHECK(brand_prev_n >= 0),
    brand_prev_log_price REAL,
    CHECK((brand_prev_n = 0) = (brand_prev_log_price IS NULL))
) STRICT;
```

`training_build` ([training_build_schema.sql](../sql/training_build_schema.sql)) holds one row for the last build: `run_id`, `built_at` and `row_count`. The model card takes its `built_from_run_id` from the same run, and training refuses a table built by another run.

Both tables are replaced in one transaction, so a failed build keeps the previous ones. `src/validate_training.py` then compares the table with `serving_phone`, and a STOP ends the run before the model is trained. The checks, the failure drill and the leakage audit are in the [model report](model_report.md).
