-- Compare successive snapshots of each repeated model on the cleaned values the
-- serving layer uses, with the same flag rules as m4_cohort.sql. A raw text
-- change that leaves these values unchanged does not change any answer.
WITH repeated AS (
    SELECT phone_key FROM phone_snapshot GROUP BY phone_key HAVING COUNT(*) > 1
), snapshots AS (
    SELECT s.phone_key, s.retrieved_at,
           MAX(CASE WHEN s.source_field = 'os' AND s.category_flag = 'mapped' THEN s.category END) AS os,
           MAX(CASE WHEN s.source_field = 'year' AND s.number_flag = 'ok'
                    THEN CAST(s.number AS INTEGER) END) AS year,
           MAX(CASE WHEN s.source_field = 'price' AND s.unit = :currency
                     AND s.number_flag IN (SELECT value FROM json_each(:flags)) THEN s.number END) AS price,
           MAX(CASE WHEN s.source_field = 'internalmemory'
                     AND s.number_flag IN (SELECT value FROM json_each(:flags)) THEN s.ram_gb END) AS ram,
           MAX(CASE WHEN s.source_field = 'internalmemory'
                     AND s.number_flag IN (SELECT value FROM json_each(:flags)) THEN s.number END) AS storage,
           MAX(CASE WHEN s.source_field = 'displaysize' AND s.unit = 'inch'
                     AND s.number_flag IN (SELECT value FROM json_each(:flags)) THEN s.number END) AS display_in
    FROM specification_clean s JOIN repeated USING (phone_key)
    GROUP BY s.phone_key, s.retrieved_at
), pairs AS (
    SELECT *,
           LAG(retrieved_at) OVER w AS previous_at,
           LAG(os) OVER w AS previous_os, LAG(year) OVER w AS previous_year,
           LAG(price) OVER w AS previous_price, LAG(ram) OVER w AS previous_ram,
           LAG(storage) OVER w AS previous_storage, LAG(display_in) OVER w AS previous_display_in,
           phone_key IN (SELECT phone_key FROM serving_phone) AS served
    FROM snapshots
    WINDOW w AS (PARTITION BY phone_key ORDER BY retrieved_at)
), compared AS (
    SELECT * FROM pairs WHERE previous_at IS NOT NULL
)
SELECT 'os family' AS value, COUNT(*) AS pairs, SUM(os IS NOT previous_os) AS changed,
       SUM(served AND os IS NOT previous_os) AS changed_in_serving FROM compared
UNION ALL
SELECT 'announcement year', COUNT(*), SUM(year IS NOT previous_year),
       SUM(served AND year IS NOT previous_year) FROM compared
UNION ALL
SELECT 'EUR price', COUNT(*), SUM(price IS NOT previous_price),
       SUM(served AND price IS NOT previous_price) FROM compared
UNION ALL
SELECT 'RAM GB', COUNT(*), SUM(ram IS NOT previous_ram),
       SUM(served AND ram IS NOT previous_ram) FROM compared
UNION ALL
SELECT 'storage GB', COUNT(*), SUM(storage IS NOT previous_storage),
       SUM(served AND storage IS NOT previous_storage) FROM compared
UNION ALL
SELECT 'display inches', COUNT(*), SUM(display_in IS NOT previous_display_in),
       SUM(served AND display_in IS NOT previous_display_in) FROM compared;
