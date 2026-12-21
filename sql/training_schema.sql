-- Grain: one row per priced catalog model in serving_phone, i.e. one prediction
-- per phone model, made when the model is announced (announcement year = target_year).
-- Features describe the announced spec sheet and the brand's prices of the
-- previous calendar year (feature_year = target_year - 1), never the same year.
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
