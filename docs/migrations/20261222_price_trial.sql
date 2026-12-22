-- Requires 20261218_first_sale_pricing.sql. Installation never starts an experiment.
BEGIN;
SET LOCAL lock_timeout='4s';
CREATE TABLE IF NOT EXISTS price_trial_settings(
    store_id bigint PRIMARY KEY REFERENCES stores(id), rules jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS price_trials(
    id bigserial PRIMARY KEY, store_id bigint NOT NULL REFERENCES stores(id),
    rules jsonb NOT NULL, seed text NOT NULL,
    prepared_at timestamptz NOT NULL DEFAULT now(), started_at timestamptz,
    ends_at timestamptz, closed_at timestamptz,
    CHECK((started_at IS NULL)=(ends_at IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS price_trial_open ON price_trials(store_id) WHERE closed_at IS NULL;
CREATE TABLE IF NOT EXISTS price_trial_members(
    trial_id bigint NOT NULL REFERENCES price_trials(id) ON DELETE CASCADE,
    product_id bigint NOT NULL, asin text NOT NULL, arm char(1) NOT NULL CHECK (arm IN ('A','B')),
    band bigint NOT NULL, units30 int NOT NULL, units90 int NOT NULL, sales30 bigint NOT NULL,
    initial boolean NOT NULL, cost int NOT NULL, offline jsonb NOT NULL DEFAULT '[]',
    PRIMARY KEY(trial_id,asin), UNIQUE(trial_id,product_id)
);
ALTER TABLE store_products ADD COLUMN IF NOT EXISTS trial_target_profit integer,
                           ADD COLUMN IF NOT EXISTS trial_live_profit integer;

-- Pairs of [timestamp, isAvailable]. The first interval starts at activation.
CREATE OR REPLACE FUNCTION trial_stock_events() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE ready boolean;
BEGIN
    ready := COALESCE(NEW.current_stock,0)>0 AND NEW.enabled AND NOT COALESCE(NEW.force_stop,false)
        AND NOT COALESCE(NEW.no_price_change,false)
        AND COALESCE(NEW.current_status,'') NOT IN ('warehouse','deleted','rms_deleted','delete_pending');
    UPDATE price_trial_members m SET offline=m.offline ||
        jsonb_build_array(jsonb_build_array(extract(epoch FROM clock_timestamp()),COALESCE(ready AND m.asin=NEW.asin,false)))
    FROM price_trials t WHERE t.id=m.trial_id AND t.store_id=OLD.store_id
      AND t.closed_at IS NULL AND now()>=t.started_at AND now()<t.ends_at
      AND m.product_id=OLD.id AND COALESCE((m.offline->-1->>1)::boolean,true)
        IS DISTINCT FROM COALESCE(ready AND m.asin=NEW.asin,false);
    RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS trial_availability ON store_products;
CREATE TRIGGER trial_availability AFTER UPDATE OF current_stock,current_status,enabled,force_stop,no_price_change,asin
ON store_products FOR EACH ROW WHEN (
    (OLD.current_stock>0) IS DISTINCT FROM (NEW.current_stock>0) OR
    (OLD.current_status,OLD.enabled,OLD.force_stop,OLD.no_price_change,OLD.asin) IS DISTINCT FROM
    (NEW.current_status,NEW.enabled,NEW.force_stop,NEW.no_price_change,NEW.asin)
) EXECUTE FUNCTION trial_stock_events();

CREATE OR REPLACE FUNCTION trial_track_live() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.asin IS DISTINCT FROM OLD.asin THEN
        NEW.trial_live_profit:=NULL;
        NEW.trial_target_profit:=NULL;
    ELSIF NEW.current_price=NEW.target_price THEN
        NEW.trial_live_profit:=NEW.trial_target_profit;
    ELSIF NEW.current_price IS DISTINCT FROM OLD.current_price THEN
        NEW.trial_live_profit:=NULL;
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS trial_live ON store_products;
CREATE TRIGGER trial_live BEFORE UPDATE OF current_price,asin,target_price,trial_target_profit
ON store_products FOR EACH ROW EXECUTE FUNCTION trial_track_live();

-- Keep the applied margin separate from the introductory-price flag. Run after
-- zz_first_sale_snapshot, including the UPDATE half of an order re-import.
CREATE OR REPLACE FUNCTION trial_snapshot_order() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE profit int; cap jsonb;
BEGIN
    IF TG_OP='UPDATE' THEN
        profit:=(OLD.normalized_task_json->>'trial_profit')::int;
    ELSIF NEW.quantity>0 AND NEW.order_amount>0 THEN
        SELECT sp.trial_live_profit INTO profit FROM store_products sp
          WHERE sp.store_id=NEW.store_id AND sp.mall_item_code=NEW.mall_item_code
          AND COALESCE(sp.sku_code,'')=COALESCE(NEW.sku_code,'')
          AND sp.current_price::bigint*NEW.quantity=NEW.order_amount
          AND (NEW.normalized_task_json->>'asin_identity_frozen' IS DISTINCT FROM 'true' OR NEW.asin=sp.asin);
    END IF;
    IF profit IS NOT NULL THEN
        NEW.normalized_task_json:=COALESCE(NEW.normalized_task_json,'{}') || jsonb_build_object('trial_profit',profit);
        cap:=NEW.normalized_task_json->'amazon_purchase_cap';
        IF jsonb_typeof(cap)='object' THEN
            NEW.normalized_task_json:=jsonb_set(NEW.normalized_task_json,'{amazon_purchase_cap}',cap ||
                jsonb_build_object('desired_profit_total',profit::bigint*NEW.quantity,
                   'profit_target_amazon_total',(cap->>'break_even_amazon_total')::bigint-profit::bigint*NEW.quantity));
        END IF;
    ELSIF NEW.normalized_task_json ? 'trial_profit' THEN
        NEW.normalized_task_json:=NEW.normalized_task_json-'trial_profit';
        IF TG_OP='UPDATE' AND OLD.normalized_task_json ? 'amazon_purchase_cap' THEN
            NEW.normalized_task_json:=jsonb_set(NEW.normalized_task_json,'{amazon_purchase_cap}',OLD.normalized_task_json->'amazon_purchase_cap');
        END IF;
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS zzz_trial_order ON rakuten_orders;
CREATE TRIGGER zzz_trial_order BEFORE INSERT OR UPDATE OF normalized_task_json,quantity ON rakuten_orders
FOR EACH ROW EXECUTE FUNCTION trial_snapshot_order();

-- Existing first-sale trigger already queues sales and cancellations when ON.
CREATE OR REPLACE FUNCTION trial_sale_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE store_products p SET first_sale_version=p.first_sale_version+1,
        first_sale_recalc_at=clock_timestamp(),first_sale_priority_at=clock_timestamp()
    FROM price_trials t JOIN stores s ON s.id=t.store_id JOIN price_trial_members m ON t.id=m.trial_id
    WHERE NOT s.first_sale_enabled AND t.closed_at IS NULL AND now()>=t.started_at AND now()<t.ends_at
      AND m.arm='B' AND p.id=m.product_id AND p.asin=m.asin AND p.store_id=t.store_id
      AND ((p.store_id=OLD.store_id AND p.asin=OLD.asin) OR (p.store_id=NEW.store_id AND p.asin=NEW.asin));
    RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS trial_sale_change ON rakuten_sale_lines;
CREATE TRIGGER trial_sale_change AFTER INSERT OR UPDATE OR DELETE ON rakuten_sale_lines
FOR EACH ROW EXECUTE FUNCTION trial_sale_changed();

-- Called from the existing price worker and manual stop, never from a GET.
CREATE OR REPLACE FUNCTION close_price_trial(code text, manual_id bigint DEFAULT NULL)
RETURNS bigint LANGUAGE plpgsql AS $$
DECLARE finished bigint;
BEGIN
    UPDATE price_trials t SET closed_at=LEAST(t.ends_at,clock_timestamp())
    FROM stores s WHERE t.store_id=s.id AND s.store_code=code AND t.started_at IS NOT NULL AND t.closed_at IS NULL
        AND (t.id=manual_id OR (manual_id IS NULL AND t.ends_at<=now()))
    RETURNING t.id INTO finished;
    IF finished IS NOT NULL THEN
        UPDATE store_products p SET first_sale_version=p.first_sale_version+1,
            first_sale_recalc_at=clock_timestamp(),first_sale_priority_at=NULL
        FROM price_trial_members m WHERE m.trial_id=finished AND m.arm='B' AND p.id=m.product_id AND p.asin=m.asin
            AND p.enabled AND NOT COALESCE(p.no_price_change,false) AND NOT COALESCE(p.force_stop,false)
            AND COALESCE(p.current_status,'') NOT IN ('deleted','rms_deleted','delete_pending');
    END IF;
    RETURN finished;
END $$;
COMMIT;
