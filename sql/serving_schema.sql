-- Grain: one row per canonical catalog model in the M4 Android cohort.
CREATE TABLE serving_phone (
    phone_key INTEGER PRIMARY KEY NOT NULL REFERENCES phone_clean(phone_key) DEFERRABLE INITIALLY DEFERRED,
    retrieved_at TEXT NOT NULL,
    name TEXT NOT NULL,
    brand TEXT NOT NULL,
    announcement_year INTEGER NOT NULL,
    price_eur_sum REAL NOT NULL,
    price_n INTEGER NOT NULL CHECK(price_n IN (0, 1)),
    ram_gb REAL,
    storage_gb REAL,
    display_in REAL,
    ram_price_n INTEGER GENERATED ALWAYS AS (ram_gb IS NOT NULL AND price_n = 1) STORED,
    valid_brand_year INTEGER NOT NULL CHECK(valid_brand_year IN (0, 1)),
    CHECK((price_n = 0 AND price_eur_sum = 0) OR (price_n = 1 AND price_eur_sum > 0)),
    CHECK((ram_gb IS NULL) = (storage_gb IS NULL))
) STRICT;
