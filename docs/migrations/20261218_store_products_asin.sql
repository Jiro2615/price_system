-- Run standalone with autocommit, outside any transaction block.
-- Cross-store ASIN lookups in the long-zero-stock and price checks.
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_store_products_asin
    ON public.store_products USING btree (asin);
