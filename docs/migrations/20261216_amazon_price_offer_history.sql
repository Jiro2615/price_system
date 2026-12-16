-- One row per priced check. checked_at has the same local time as amazon_products.
-- No changes to the active product, order or price-rule tables.
CREATE TABLE IF NOT EXISTS amazon_price_offer_history (
    asin TEXT NOT NULL,
    checked_at TIMESTAMP NOT NULL,
    amazon_price INTEGER NOT NULL CHECK (amazon_price > 0),
    seller TEXT,
    ships_from TEXT,
    delivery_date DATE,
    source TEXT NOT NULL,
    selection_reason TEXT NOT NULL,
    business_ng BOOLEAN NOT NULL,
    worker_id TEXT,
    store_code TEXT,
    PRIMARY KEY (asin, checked_at)
);
