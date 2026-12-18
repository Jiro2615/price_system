-- Apply once during maintenance, before enabling the policy in Price Rules.
-- No existing price, quantity, or order is changed by installation.
BEGIN;
SET LOCAL lock_timeout = '4s';
ALTER TABLE stores ADD COLUMN IF NOT EXISTS first_sale_enabled boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS first_sale_limit integer NOT NULL DEFAULT 1 CHECK (first_sale_limit > 0);
ALTER TABLE price_rules ADD COLUMN IF NOT EXISTS first_profit_amount integer CHECK (first_profit_amount >= 0);
ALTER TABLE store_products
    ADD COLUMN IF NOT EXISTS first_sale_version bigint NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS first_sale_target_profit integer,
    ADD COLUMN IF NOT EXISTS first_sale_live_profit integer,
    ADD COLUMN IF NOT EXISTS first_sale_recalc_at timestamptz,
    ADD COLUMN IF NOT EXISTS first_sale_priority_at timestamptz;
CREATE INDEX IF NOT EXISTS ix_first_sale_dirty ON store_products(store_id,first_sale_recalc_at)
    WHERE first_sale_recalc_at IS NOT NULL;

-- One entry per Rakuten order line. Keep the ASIN even if a listing is retired.
CREATE TABLE IF NOT EXISTS rakuten_sale_lines (
    order_row_id bigint PRIMARY KEY,
    store_id bigint NOT NULL,
    asin text NOT NULL,
    units integer NOT NULL CHECK (units > 0)
);
CREATE INDEX IF NOT EXISTS ix_sale_store_asin ON rakuten_sale_lines(store_id,asin) INCLUDE (units);
CREATE OR REPLACE VIEW rakuten_sold_units AS
    SELECT store_id,asin,sum(units) AS units FROM rakuten_sale_lines GROUP BY store_id,asin;

CREATE OR REPLACE FUNCTION sale_order_active(status text, progress text, qty integer)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
    SELECT COALESCE(qty,0)>0 AND lower(COALESCE(status,'')) NOT IN ('canceled','cancelled')
        AND COALESCE(progress,'') NOT IN ('800','900')
$$;

LOCK TABLE rakuten_orders IN SHARE ROW EXCLUSIVE MODE;
INSERT INTO rakuten_sale_lines(order_row_id,store_id,asin,units)
SELECT ro.id,ro.store_id,
    CASE WHEN ro.normalized_task_json->>'asin_identity_frozen'='true' THEN ro.asin
         ELSE COALESCE(NULLIF(sp.asin,''),ro.asin) END, ro.quantity
FROM rakuten_orders ro LEFT JOIN store_products sp ON sp.store_id=ro.store_id
    AND sp.mall_item_code=ro.mall_item_code AND COALESCE(sp.sku_code,'')=COALESCE(ro.sku_code,'')
WHERE sale_order_active(ro.order_status,ro.raw_order_json #>> '{order,orderProgress}',ro.quantity::integer)
    AND CASE WHEN ro.normalized_task_json->>'asin_identity_frozen'='true' THEN NULLIF(ro.asin,'')
             ELSE COALESCE(NULLIF(sp.asin,''),NULLIF(ro.asin,'')) END IS NOT NULL
ON CONFLICT (order_row_id) DO NOTHING;

-- Remember which profit actually reached RMS, not just a pending target.
CREATE OR REPLACE FUNCTION track_first_sale_live_price() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.asin IS DISTINCT FROM OLD.asin THEN
        NEW.first_sale_live_profit := NULL;
        NEW.first_sale_target_profit := NULL;
        NEW.first_sale_priority_at := NULL;
        NEW.first_sale_recalc_at := NULL;
    ELSIF NEW.current_price = NEW.target_price THEN
        NEW.first_sale_live_profit := NEW.first_sale_target_profit;
        NEW.first_sale_priority_at := NULL;
    ELSIF NEW.current_price IS DISTINCT FROM OLD.current_price THEN
        NEW.first_sale_live_profit := NULL;
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS first_sale_live ON store_products;
CREATE TRIGGER first_sale_live BEFORE UPDATE OF current_price,asin,target_price,first_sale_target_profit
ON store_products FOR EACH ROW EXECUTE FUNCTION track_first_sale_live_price();

-- BEFORE INSERT also runs during ON CONFLICT. Only a genuinely new row may
-- acquire a first-price stamp; an older order must never be relabelled.
CREATE OR REPLACE FUNCTION snapshot_first_sale_profit() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE profit integer; cap jsonb;
BEGIN
    IF TG_OP='UPDATE' THEN
        IF OLD.normalized_task_json ? 'first_sale_profit' THEN
            profit := (OLD.normalized_task_json->>'first_sale_profit')::integer;
        ELSIF NEW.normalized_task_json ? 'first_sale_profit' THEN
            NEW.normalized_task_json := NEW.normalized_task_json - 'first_sale_profit';
            IF OLD.normalized_task_json ? 'amazon_purchase_cap' THEN
                NEW.normalized_task_json := jsonb_set(NEW.normalized_task_json,'{amazon_purchase_cap}',
                    OLD.normalized_task_json->'amazon_purchase_cap');
            END IF;
        END IF;
    ELSIF NEW.quantity > 0 AND NEW.order_amount > 0 THEN
        SELECT sp.first_sale_live_profit INTO profit FROM store_products sp
        WHERE sp.store_id=NEW.store_id AND sp.mall_item_code=NEW.mall_item_code
          AND COALESCE(sp.sku_code,'')=COALESCE(NEW.sku_code,'')
          AND sp.first_sale_live_profit IS NOT NULL
          AND sp.current_price::bigint * NEW.quantity = NEW.order_amount
          AND (NEW.normalized_task_json->>'asin_identity_frozen' IS DISTINCT FROM 'true' OR NEW.asin=sp.asin);
    END IF;
    IF profit IS NOT NULL THEN
        NEW.normalized_task_json := COALESCE(NEW.normalized_task_json,'{}') ||
            jsonb_build_object('first_sale_profit',profit);
        cap := NEW.normalized_task_json->'amazon_purchase_cap';
        IF jsonb_typeof(cap)='object' THEN
            NEW.normalized_task_json := jsonb_set(NEW.normalized_task_json,'{amazon_purchase_cap}',
                cap || jsonb_build_object('desired_profit_total',profit*NEW.quantity,
                'profit_target_amazon_total',(cap->>'break_even_amazon_total')::bigint-profit*NEW.quantity));
        END IF;
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS zz_first_sale_snapshot ON rakuten_orders;
CREATE TRIGGER zz_first_sale_snapshot BEFORE INSERT OR UPDATE OF normalized_task_json,quantity ON rakuten_orders
    FOR EACH ROW EXECUTE FUNCTION snapshot_first_sale_profit();

CREATE OR REPLACE FUNCTION maintain_rakuten_sale_line() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE prev rakuten_sale_lines%ROWTYPE; a text; sid bigint; k bigint;
BEGIN
    IF TG_OP='UPDATE' AND (OLD.store_id,OLD.mall_item_code,OLD.sku_code,OLD.asin,OLD.quantity)
        IS NOT DISTINCT FROM (NEW.store_id,NEW.mall_item_code,NEW.sku_code,NEW.asin,NEW.quantity)
        AND sale_order_active(OLD.order_status,OLD.raw_order_json #>> '{order,orderProgress}',OLD.quantity::integer)
          = sale_order_active(NEW.order_status,NEW.raw_order_json #>> '{order,orderProgress}',NEW.quantity::integer)
    THEN RETURN NULL; END IF;
    k := CASE WHEN TG_OP='DELETE' THEN OLD.id ELSE NEW.id END;
    SELECT * INTO prev FROM rakuten_sale_lines WHERE order_row_id=k;
    IF TG_OP<>'DELETE' AND sale_order_active(NEW.order_status,NEW.raw_order_json #>> '{order,orderProgress}',NEW.quantity::integer) THEN
        sid := NEW.store_id;
        IF NEW.normalized_task_json->>'asin_identity_frozen'='true' THEN
            a := NULLIF(NEW.asin,'');
        ELSE
            SELECT NULLIF(sp.asin,'') INTO a FROM store_products sp
            WHERE sp.store_id=sid AND sp.mall_item_code=NEW.mall_item_code
              AND COALESCE(sp.sku_code,'')=COALESCE(NEW.sku_code,'');
            a := COALESCE(a,NULLIF(NEW.asin,''));
        END IF;
    END IF;
    IF a IS NULL THEN
        IF prev.order_row_id IS NULL THEN RETURN NULL; END IF;
        DELETE FROM rakuten_sale_lines WHERE order_row_id=k;
    ELSE
        INSERT INTO rakuten_sale_lines(order_row_id,store_id,asin,units) VALUES(k,sid,a,NEW.quantity)
        ON CONFLICT(order_row_id) DO UPDATE SET store_id=excluded.store_id, asin=excluded.asin, units=excluded.units;
    END IF;
    -- Invalidate in-flight calculations. The price worker drains this even if
    -- the importer is interrupted after committing the order.
    UPDATE store_products sp SET first_sale_recalc_at=clock_timestamp(), first_sale_version=first_sale_version+1,
        first_sale_priority_at=COALESCE(first_sale_priority_at,clock_timestamp())
    FROM stores s WHERE s.id=sp.store_id AND s.first_sale_enabled
        AND ((sp.store_id=sid AND sp.asin=a) OR (sp.store_id=prev.store_id AND sp.asin=prev.asin))
        AND sp.enabled AND NOT COALESCE(sp.no_price_change,false) AND NOT COALESCE(sp.force_stop,false)
        AND COALESCE(sp.current_status,'') NOT IN ('deleted','rms_deleted','delete_pending');
    RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS rakuten_sale_line_changed ON rakuten_orders;
CREATE TRIGGER rakuten_sale_line_changed AFTER INSERT OR UPDATE OR DELETE ON rakuten_orders
    FOR EACH ROW EXECUTE FUNCTION maintain_rakuten_sale_line();
COMMIT;
