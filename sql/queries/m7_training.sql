-- One row per priced serving model. The brand history joins on the calendar
-- year before the announcement year, so a brand with no priced model that year
-- gets no history (brand_prev_n = 0) instead of an older year's prices.
WITH history AS (
    SELECT brand, announcement_year AS year, COUNT(*) AS n, AVG(price_ln(price_eur_sum)) AS mean_log
    FROM serving_phone
    WHERE price_n = 1
    GROUP BY brand, announcement_year
)
INSERT INTO training_phone (phone_key, brand, target_year, price_eur, log_price, display_in,
                            ram_gb, storage_gb, feature_year, brand_prev_n, brand_prev_log_price)
SELECT s.phone_key, s.brand, s.announcement_year, s.price_eur_sum, price_ln(s.price_eur_sum),
       s.display_in, s.ram_gb, s.storage_gb, s.announcement_year - 1,
       COALESCE(h.n, 0), h.mean_log
FROM serving_phone s
LEFT JOIN history h ON h.brand = s.brand AND h.year = s.announcement_year - 1
WHERE s.price_n = 1
ORDER BY s.phone_key
