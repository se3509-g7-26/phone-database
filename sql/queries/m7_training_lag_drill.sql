-- FAILURE DRILL ONLY (build_training.py --drill lag). "Yesterday" taken from the
-- previous row instead of the calendar: LAG over the brand's priced years skips
-- years with no priced model, so the feature can come from two or more years back.
WITH history AS (
    SELECT brand, announcement_year AS year, COUNT(*) AS n, AVG(price_ln(price_eur_sum)) AS mean_log
    FROM serving_phone
    WHERE price_n = 1
    GROUP BY brand, announcement_year
), lagged AS (
    SELECT brand, year,
           LAG(year) OVER (PARTITION BY brand ORDER BY year) AS prev_year,
           LAG(n) OVER (PARTITION BY brand ORDER BY year) AS prev_n,
           LAG(mean_log) OVER (PARTITION BY brand ORDER BY year) AS prev_mean
    FROM history
)
INSERT INTO training_phone (phone_key, brand, target_year, price_eur, log_price, display_in,
                            ram_gb, storage_gb, feature_year, brand_prev_n, brand_prev_log_price)
SELECT s.phone_key, s.brand, s.announcement_year, s.price_eur_sum, price_ln(s.price_eur_sum),
       s.display_in, s.ram_gb, s.storage_gb, COALESCE(l.prev_year, s.announcement_year - 1),
       COALESCE(l.prev_n, 0), l.prev_mean
FROM serving_phone s
JOIN lagged l ON l.brand = s.brand AND l.year = s.announcement_year
WHERE s.price_n = 1
ORDER BY s.phone_key
