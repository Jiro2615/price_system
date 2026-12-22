import argparse
import math
from typing import Optional

from db_config import connect_db
from price_trial import TRIAL_FIELD, margin


def ceil_to_unit(value: int, unit: int) -> int:
    if unit <= 1:
        return int(value)
    return int(math.ceil(value / unit) * unit)


def to_int(value, default: Optional[int] = None) -> Optional[int]:
    if value is None or value == "":
        return default
    try:
        return int(float(value))
    except Exception:
        return default


def to_float(value, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except Exception:
        return default


def calc_price(
    *,
    amazon_price: int,
    amazon_point: int,
    use_amazon_point: bool,
    fee_rate: float,
    profit_mode: str,
    profit_rate: float,
    profit_amount: int,
    fixed_cost: int,
    rounding_unit: int,
) -> int:
    if fee_rate < 0 or fee_rate >= 1:
        raise ValueError(f"fee_rate is invalid: {fee_rate}")

    amazon_cost = amazon_price
    if use_amazon_point:
        amazon_cost = max(0, amazon_price - amazon_point)

    fixed_cost = int(fixed_cost or 0)
    rounding_unit = int(rounding_unit or 10)
    profit_mode = (profit_mode or "amount").strip().lower()

    if profit_mode == "rate":
        calculated_profit = math.ceil(amazon_cost * float(profit_rate or 0))
        base_cost = amazon_cost + fixed_cost + calculated_profit
    else:
        base_cost = amazon_cost + fixed_cost + int(profit_amount or 0)

    raw_price = base_cost / (1 - fee_rate)
    return ceil_to_unit(int(math.ceil(raw_price)), rounding_unit)


def parse_asin_args(single_asin: str, asin_list: str) -> list[str] | None:
    asins: list[str] = []

    if single_asin.strip():
        asins.append(single_asin.strip())

    if asin_list.strip():
        for asin in asin_list.split(","):
            value = asin.strip()
            if value:
                asins.append(value)

    if not asins:
        return None

    unique_asins: list[str] = []
    seen = set()
    for asin in asins:
        if asin not in seen:
            seen.add(asin)
            unique_asins.append(asin)
    return unique_asins


def has_table_column(conn, table_name: str, column_name: str) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = %s
              AND column_name = %s
            """,
            (table_name, column_name),
        )
        return cur.fetchone() is not None


def has_table(conn, table_name: str) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT 1
            FROM information_schema.tables
            WHERE table_schema = 'public' AND table_name = %s
            """,
            (table_name,),
        )
        return cur.fetchone() is not None


def fetch_target_schema(conn) -> tuple[set[str], set[tuple[str, str]]]:
    """Read all calculation capabilities together, without caching settings.

    Use the same permission-aware catalog views as has_table/has_table_column.
    Query afresh on every calculation so migrations and optional capabilities
    are observed immediately; DB failures must still propagate to the caller.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT 'table' AS kind, table_name, NULL::text AS column_name
            FROM information_schema.tables
            WHERE table_schema = 'public' AND (table_name = ANY(%s) OR table_name='price_trials')
            UNION ALL
            SELECT 'column' AS kind, table_name, column_name
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND ((table_name = 'stores' AND column_name = 'max_stock')
                   OR (table_name = 'store_settings' AND column_name = ANY(%s)))
            """,
            (["store_settings", "rakuten_competitor_price_snapshots", "asin_fixed_price_settings", "rakuten_sale_lines"],
             ["rakuten_competitor_price_enabled", "rakuten_competitor_floor_enabled",
              "rakuten_competitor_undercut_enabled", "rakuten_competitor_undercut_yen",
              "rakuten_competitor_min_profit_amount"]),
        )
        rows = cur.fetchall()
    return ({table for kind, table, _ in rows if kind == "table"},
            {(table, column) for kind, table, column in rows if kind == "column"})


def apply_rakuten_competitor_price_floor(
    base_target_price: int,
    competitor_price_enabled: bool,
    competitor_lowest_price: Optional[int],
) -> tuple[int, bool]:
    """Prevent unnecessary underpricing without lowering a profit-based target."""
    competitor_price = to_int(competitor_lowest_price)
    if not competitor_price_enabled or competitor_price is None or competitor_price <= base_target_price:
        return base_target_price, False
    return competitor_price, True


def apply_rakuten_target_price_floor(
    target_price: Optional[int],
    configured_floor: Optional[int],
) -> tuple[Optional[int], bool]:
    """Apply an optional per-store Rakuten target-price lower bound."""
    floor = to_int(configured_floor)
    if target_price is None or floor is None or floor <= 0 or target_price >= floor:
        return target_price, False
    return floor, True


def calculate_profit_amount(
    selling_price: int,
    amazon_price: int,
    amazon_point: int,
    use_amazon_point: bool,
    fee_rate: float,
    fixed_cost: int,
) -> int:
    amazon_cost = amazon_price - amazon_point if use_amazon_point else amazon_price
    return int(math.floor(selling_price * (1 - fee_rate) - amazon_cost - fixed_cost))


def apply_fixed_price_loss_guard(
    *,
    fixed_price: int,
    amazon_price: int,
    amazon_point: int,
    use_amazon_point: bool,
    fee_rate: float,
    fixed_cost: int,
    rounding_unit: int,
) -> tuple[int, bool]:
    """Raise an operator fixed price only when keeping it would make a loss."""
    configured_price = int(fixed_price)
    profit = calculate_profit_amount(
        configured_price,
        amazon_price,
        amazon_point,
        use_amazon_point,
        fee_rate,
        fixed_cost,
    )
    if profit >= 0:
        return configured_price, False

    break_even_price = calc_price(
        amazon_price=amazon_price,
        amazon_point=amazon_point,
        use_amazon_point=use_amazon_point,
        fee_rate=fee_rate,
        profit_mode="amount",
        profit_rate=0,
        profit_amount=0,
        fixed_cost=fixed_cost,
        rounding_unit=rounding_unit,
    )
    return max(configured_price, break_even_price), True


def apply_rakuten_competitor_price_rules(
    *,
    base_target_price: int,
    competitor_price_enabled: bool,
    competitor_lowest_price: Optional[int],
    competitor_undercut_yen: int,
    competitor_floor_enabled: bool,
    competitor_undercut_enabled: bool,
    competitor_min_profit_amount: int,
    amazon_price: int,
    amazon_point: int,
    use_amazon_point: bool,
    fee_rate: float,
    fixed_cost: int,
) -> tuple[int, str]:
    competitor_price = to_int(competitor_lowest_price)
    if not competitor_price_enabled or competitor_price is None:
        return base_target_price, ""
    market_price = max(1, competitor_price - max(0, int(competitor_undercut_yen or 0)))
    if competitor_undercut_enabled:
        profit = calculate_profit_amount(market_price, amazon_price, amazon_point, use_amazon_point, fee_rate, fixed_cost)
        if profit >= max(0, int(competitor_min_profit_amount or 0)):
            return market_price, f"rakuten_competitor_undercut={market_price}/profit={profit}"
    if competitor_floor_enabled and market_price > base_target_price:
        return market_price, f"rakuten_competitor_floor={market_price}"
    return base_target_price, ""


def resolve_store_max_stock(store_code: str, store_max_stock: Optional[int]) -> int:
    max_stock = to_int(store_max_stock)
    if max_stock is None:
        raise ValueError(f"max_stock is not configured: store_code={store_code}")
    if max_stock < 0:
        raise ValueError(f"max_stock is invalid: store_code={store_code}, max_stock={max_stock}")
    return max_stock


def fetch_calc_targets(conn, store_code: str | None = None, asins: list[str] | None = None):
    where = [
        "sp.enabled = TRUE",
        "sp.asin IS NOT NULL",
    ]
    params = []

    if store_code:
        where.append("s.store_code = %s")
        params.append(store_code)

    if asins:
        where.append("sp.asin = ANY(%s)")
        params.append(asins)

    schema_tables, schema_columns = fetch_target_schema(conn)
    has_store_max_stock = ("stores", "max_stock") in schema_columns
    if not has_store_max_stock:
        raise RuntimeError("stores.max_stock column is required for safe target_stock calculation")

    has_store_settings = "store_settings" in schema_tables
    has_competitor_setting = ("store_settings", "rakuten_competitor_price_enabled") in schema_columns
    has_competitor_snapshots = "rakuten_competitor_price_snapshots" in schema_tables
    has_fixed_price_settings = "asin_fixed_price_settings" in schema_tables
    first_fields = ""
    if "rakuten_sale_lines" in schema_tables:
        first_fields = """,
            CASE WHEN s.first_sale_enabled AND s.profit_mode='amount'
                  AND pr.first_profit_amount BETWEEN 0 AND pr.profit_amount
                  AND NOT COALESCE(sp.no_price_change,false)
                  AND COALESCE(sp.current_status,'') NOT IN ('delete_pending','deleted','rms_deleted')
                 THEN CASE WHEN COALESCE((SELECT SUM(l.units) FROM rakuten_sale_lines l
                          WHERE l.store_id=sp.store_id AND l.asin=sp.asin),0) < s.first_sale_limit
                       THEN pr.first_profit_amount END END AS first_profit,
            sp.first_sale_version"""
        if "price_trials" in schema_tables:
            first_fields += TRIAL_FIELD
    competitor_setting_select = (
        "COALESCE(ss.rakuten_competitor_price_enabled, FALSE)"
        if has_competitor_setting
        else "FALSE"
    )
    store_settings_join = "LEFT JOIN store_settings ss ON ss.store_id = s.id" if has_store_settings else ""
    competitor_snapshot_select = "rcp.item_price" if has_competitor_snapshots else "NULL::integer"
    competitor_snapshot_join = """
        LEFT JOIN LATERAL (
            SELECT rcp.item_price
            FROM rakuten_competitor_price_snapshots rcp
            WHERE rcp.asin = sp.asin
              AND rcp.postage_included = TRUE
              AND rcp.availability = TRUE
              AND rcp.fetched_at >= CURRENT_TIMESTAMP - INTERVAL '24 hours'
            ORDER BY rcp.item_price, rcp.fetched_at DESC
            LIMIT 1
        ) rcp ON TRUE
    """ if has_competitor_snapshots else ""
    fixed_price_select = "afps.fixed_price" if has_fixed_price_settings else "NULL::integer"
    fixed_price_join = """
        LEFT JOIN asin_fixed_price_settings afps
          ON afps.store_id = sp.store_id
         AND afps.asin = sp.asin
         AND afps.enabled = TRUE
    """ if has_fixed_price_settings else ""
    def setting_select(column_name: str, default: str) -> str:
        return f"COALESCE(ss.{column_name}, {default})" if ("store_settings", column_name) in schema_columns else default

    target_price_floor_select = (
        "CASE WHEN COALESCE(ss.order_fulfillment_settings_json->>'rakuten_target_price_floor', '') ~ '^[0-9]+$' "
        "THEN (ss.order_fulfillment_settings_json->>'rakuten_target_price_floor')::integer ELSE NULL END"
        if has_store_settings
        else "NULL::integer"
    )

    sql = f"""
        SELECT
            sp.id AS store_product_id,
            s.store_code,
            s.price_modify_enabled,
            s.price_rule_type,
            s.profit_mode,
            s.use_amazon_point,
            s.fee_rate AS store_fee_rate,
            s.rounding_unit AS store_rounding_unit,
            s.fixed_cost AS store_fixed_cost,
            s.max_stock AS store_max_stock,
            sp.asin,
            sp.mall_item_code,
            sp.sku_code,
            sp.current_price,
            sp.current_stock,
            sp.force_stop,
            ap.amazon_price,
            ap.amazon_point,
            ap.available_qty,
            ap.business_ng,
            ap.system_error,
            ap.ng_reason,
            ap.checked_at,
            pr.id AS rule_id,
            pr.rule_name,
            pr.priority AS rule_priority,
            pr.min_amazon_price,
            pr.max_amazon_price,
            pr.profit_rate,
            pr.profit_amount,
            pr.fee_rate AS rule_fee_rate,
            pr.fixed_cost AS rule_fixed_cost,
            pr.rounding_unit AS rule_rounding_unit,
            {competitor_setting_select} AS rakuten_competitor_price_enabled,
            {competitor_snapshot_select} AS rakuten_competitor_lowest_price,
            {setting_select('rakuten_competitor_floor_enabled', 'FALSE')} AS rakuten_competitor_floor_enabled,
            {setting_select('rakuten_competitor_undercut_enabled', 'FALSE')} AS rakuten_competitor_undercut_enabled,
            {setting_select('rakuten_competitor_undercut_yen', '0')} AS rakuten_competitor_undercut_yen,
            {setting_select('rakuten_competitor_min_profit_amount', '0')} AS rakuten_competitor_min_profit_amount,
            {target_price_floor_select} AS rakuten_target_price_floor,
            {fixed_price_select} AS fixed_price{first_fields}
        FROM store_products sp
        JOIN stores s ON s.id = sp.store_id
        JOIN amazon_products ap ON ap.asin = sp.asin
        {store_settings_join}
        LEFT JOIN LATERAL (
            SELECT pr.*
            FROM price_rules pr
            WHERE pr.store_id = sp.store_id
              AND pr.enabled = TRUE
              AND (
                    (
                        s.price_rule_type = 'uniform'
                    )
                    OR
                    (
                        COALESCE(s.price_rule_type, 'default') = 'default'
                        AND ap.amazon_price IS NOT NULL
                        AND pr.min_amazon_price IS NOT NULL
                        AND ap.amazon_price >= pr.min_amazon_price
                        AND (pr.max_amazon_price IS NULL OR ap.amazon_price <= pr.max_amazon_price)
                    )
                  )
            ORDER BY pr.priority, pr.id
            LIMIT 1
        ) pr ON TRUE
        {competitor_snapshot_join}
        {fixed_price_join}
        WHERE {" AND ".join(where)}
        ORDER BY s.store_code, sp.id;
    """

    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def update_store_product_target(conn, store_product_id: int, target_price: Optional[int], target_stock: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE store_products
            SET
                target_price = %s,
                target_stock = %s,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = %s;
            """,
            (target_price, target_stock, store_product_id),
        )


def calc_target_for_row(row) -> dict:
    (
        store_product_id,
        store_code,
        price_modify_enabled,
        price_rule_type,
        profit_mode,
        use_amazon_point,
        store_fee_rate,
        store_rounding_unit,
        store_fixed_cost,
        store_max_stock,
        asin,
        mall_item_code,
        sku_code,
        current_price,
        current_stock,
        force_stop,
        amazon_price,
        amazon_point,
        available_qty,
        business_ng,
        system_error,
        ng_reason,
        checked_at,
        rule_id,
        rule_name,
        rule_priority,
        min_amazon_price,
        max_amazon_price,
        profit_rate,
        profit_amount,
        rule_fee_rate,
        rule_fixed_cost,
        rule_rounding_unit,
        rakuten_competitor_price_enabled,
        rakuten_competitor_lowest_price,
        rakuten_competitor_floor_enabled,
        rakuten_competitor_undercut_enabled,
        rakuten_competitor_undercut_yen,
        rakuten_competitor_min_profit_amount,
        rakuten_target_price_floor,
        fixed_price,
        *first_fields,
    ) = row
    first_profit = None
    trial_profit = None

    reason = ""
    target_price: Optional[int] = None
    fixed_price_estimated_profit: Optional[int] = None
    target_stock = current_stock if current_stock is not None else 0
    max_stock = resolve_store_max_stock(store_code, store_max_stock)

    if force_stop:
        target_stock = 0
        reason = "force_stop"
    elif business_ng or str(ng_reason or '').startswith(('ASIN不一致', 'ASIN未確認')):
        target_stock = 0
        reason = f"business_ng: {ng_reason or ''}"
    elif system_error:
        target_price = None
        target_stock = current_stock if current_stock is not None else 0
        reason = f"system_error: {ng_reason or ''}: keep current stock"
    elif amazon_price is None or to_int(amazon_price, 0) <= 0:
        target_price = None
        target_stock = current_stock if current_stock is not None else 0
        reason = "amazon_price missing: keep current stock"
    else:
        target_stock = min(int(available_qty or 0), max_stock)

        if to_int(fixed_price, 0) > 0:
            # A fixed price remains the normal operator-managed target. If the
            # latest Amazon cost would make it unprofitable, raise it only as
            # far as the rounded break-even price instead of preserving a loss.
            fee_rate = to_float(rule_fee_rate, to_float(store_fee_rate, 0.116))
            fixed_cost = to_int(rule_fixed_cost, to_int(store_fixed_cost, 0)) or 0
            rounding_unit = to_int(rule_rounding_unit, to_int(store_rounding_unit, 10)) or 10
            configured_fixed_price = int(fixed_price)
            target_price, loss_guard_applied = apply_fixed_price_loss_guard(
                fixed_price=configured_fixed_price,
                amazon_price=int(amazon_price),
                amazon_point=int(amazon_point or 0),
                use_amazon_point=bool(use_amazon_point),
                fee_rate=fee_rate,
                fixed_cost=fixed_cost,
                rounding_unit=rounding_unit,
            )
            fixed_price_estimated_profit = calculate_profit_amount(
                selling_price=target_price,
                amazon_price=int(amazon_price),
                amazon_point=int(amazon_point or 0),
                use_amazon_point=bool(use_amazon_point),
                fee_rate=fee_rate,
                fixed_cost=fixed_cost,
            )
            reason = (
                f"fixed_price={configured_fixed_price} / effective_price={target_price} / "
                f"estimated_profit={fixed_price_estimated_profit}"
            )
            if loss_guard_applied:
                reason += " / fixed_price_loss_guard=break_even"
        elif not price_modify_enabled:
            target_price = None
            reason = "price_modify_enabled=OFF / stock only"
        elif rule_id is None:
            target_price = None
            reason = "no price rule / stock only"
        else:
            fee_rate = to_float(rule_fee_rate, to_float(store_fee_rate, 0.116))
            fixed_cost = to_int(rule_fixed_cost, to_int(store_fixed_cost, 0)) or 0
            rounding_unit = to_int(rule_rounding_unit, to_int(store_rounding_unit, 10)) or 10
            selected_profit_amount = to_int(profit_amount, 0) or 0
            selected_profit_rate = to_float(profit_rate, 0.0)
            if first_fields and first_fields[0] is not None:
                first_profit = selected_profit_amount = int(first_fields[0])
            trial = first_fields[2] if len(first_fields) > 2 else None
            if trial and trial.get("rule") and profit_mode == "amount":
                trial_profit = selected_profit_amount = margin(trial)
                first_profit = None

            base_target_price = calc_price(
                amazon_price=int(amazon_price),
                amazon_point=int(amazon_point or 0),
                use_amazon_point=bool(use_amazon_point),
                fee_rate=fee_rate,
                profit_mode=str(profit_mode or "amount"),
                profit_rate=selected_profit_rate,
                profit_amount=selected_profit_amount,
                fixed_cost=fixed_cost,
                rounding_unit=rounding_unit,
            )
            target_price, competitor_reason = apply_rakuten_competitor_price_rules(
                base_target_price=base_target_price,
                competitor_price_enabled=bool(rakuten_competitor_price_enabled),
                competitor_lowest_price=rakuten_competitor_lowest_price,
                competitor_undercut_yen=to_int(rakuten_competitor_undercut_yen, 0) or 0,
                competitor_floor_enabled=bool(rakuten_competitor_floor_enabled),
                competitor_undercut_enabled=bool(rakuten_competitor_undercut_enabled),
                competitor_min_profit_amount=max(to_int(rakuten_competitor_min_profit_amount, 0) or 0,
                                                 trial["rule"]["floor"] if trial_profit is not None else 0),
                amazon_price=int(amazon_price),
                amazon_point=int(amazon_point or 0),
                use_amazon_point=bool(use_amazon_point),
                fee_rate=fee_rate,
                fixed_cost=fixed_cost,
            )

            reason = (
                f"OK / rule={rule_name or rule_id} / "
                f"type={price_rule_type or 'default'} / "
                f"mode={profit_mode or 'amount'} / "
                f"point={'ON' if use_amazon_point else 'OFF'}"
            )
            if competitor_reason:
                reason += f" / {competitor_reason}"
            if first_profit is not None:
                reason += f" / first_sale_profit={first_profit}"
            if trial_profit is not None:
                reason += f" / trial_B_profit={trial_profit}"

        target_price, price_floor_applied = apply_rakuten_target_price_floor(
            target_price,
            to_int(rakuten_target_price_floor),
        )
        if price_floor_applied:
            # Fixed-price rows expose an estimated profit in the UI. Recompute
            # it against the actual floored target rather than the lower
            # configured fixed price.
            if to_int(fixed_price, 0) > 0 and target_price is not None:
                previous_profit = fixed_price_estimated_profit
                fixed_price_estimated_profit = calculate_profit_amount(
                    selling_price=target_price,
                    amazon_price=int(amazon_price),
                    amazon_point=int(amazon_point or 0),
                    use_amazon_point=bool(use_amazon_point),
                    fee_rate=to_float(rule_fee_rate, to_float(store_fee_rate, 0.116)),
                    fixed_cost=to_int(rule_fixed_cost, to_int(store_fixed_cost, 0)) or 0,
                )
                if previous_profit is not None:
                    reason = reason.replace(
                        f"estimated_profit={previous_profit}",
                        f"estimated_profit={fixed_price_estimated_profit}",
                        1,
                    )
            reason += f" / target_price_floor={rakuten_target_price_floor}"
        reason += f" / max_stock={max_stock}"

    return {
        "store_product_id": store_product_id,
        "store_code": store_code,
        "asin": asin,
        "mall_item_code": mall_item_code,
        "sku_code": sku_code,
        "amazon_price": amazon_price,
        "current_price": current_price,
        "current_stock": current_stock,
        "target_price": target_price,
        "target_stock": int(target_stock or 0),
        "fixed_price": to_int(fixed_price, 0) or None,
        "fixed_price_estimated_profit": fixed_price_estimated_profit,
        **({"first_sale_target_profit": first_profit, "first_sale_version": first_fields[1]} if first_fields else {}),
        **({"trial_target_profit": trial_profit} if len(first_fields)>2 else {}),
        "reason": reason,
    }


def update_target_batch(conn, targets: list[dict], *, price_only: bool = False) -> set[int]:
    """One round trip per batch; unchanged rows keep their timestamps."""
    if not targets:
        return set()
    if "first_sale_version" in targets[0]:
        # Compare the sale generation so a check started before an order
        # cannot later write back the introductory price. Never restore stock
        # from an old Amazon snapshot during an order-triggered reprice.
        stock_set = "" if price_only else "target_stock=i.stock,"
        stock_changed = "" if price_only else "OR sp.target_stock IS DISTINCT FROM i.stock"
        trial = "trial_target_profit" in targets[0]
        trial_set = "trial_target_profit=i.trial," if trial else ""
        trial_changed = "OR sp.trial_target_profit IS DISTINCT FROM i.trial" if trial else ""
        keys = ("store_product_id","target_price","target_stock","first_sale_target_profit","first_sale_version","asin")
        if trial:
            keys += ("trial_target_profit",)
        with conn.cursor() as cur:
            cur.execute(f"""
                UPDATE store_products sp SET target_price=i.price, {stock_set} {trial_set}
                    first_sale_target_profit=i.profit, first_sale_recalc_at=NULL, updated_at=CURRENT_TIMESTAMP
                FROM unnest(%s::bigint[],%s::integer[],%s::integer[],%s::integer[],%s::bigint[],%s::text[]{",%s::integer[]" if trial else ""})
                    AS i(id,price,stock,profit,generation,asin{",trial" if trial else ""})
                WHERE sp.id=i.id AND sp.asin=i.asin
                  AND sp.first_sale_version=i.generation
                  AND (sp.first_sale_recalc_at IS NOT NULL OR sp.target_price IS DISTINCT FROM i.price
                       {stock_changed} {trial_changed}
                       OR sp.first_sale_target_profit IS DISTINCT FROM i.profit)
                RETURNING sp.id
            """, tuple([t[key] for t in targets] for key in keys))
            return {row[0] for row in cur.fetchall()}
    if price_only:
        raise RuntimeError("first sale pricing schema not installed")
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE store_products AS sp
            SET target_price = incoming.price, target_stock = incoming.stock,
                updated_at = CURRENT_TIMESTAMP
            FROM unnest(%s::bigint[], %s::integer[], %s::integer[])
                AS incoming(id, price, stock)
            WHERE sp.id = incoming.id
              AND (sp.target_price IS DISTINCT FROM incoming.price
                   OR sp.target_stock IS DISTINCT FROM incoming.stock)
            RETURNING sp.id
        """, ([t['store_product_id'] for t in targets],
              [t['target_price'] for t in targets],
              [t['target_stock'] for t in targets]))
        return {row[0] for row in cur.fetchall()}


def reprice_sales(conn, store_code: str, limit: int = 100) -> int:
    """Drain changed order lines after import or from the continuous worker.

    The caller owns the transaction. A failed calculation is retried later.
    """
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('public.rakuten_sale_lines'),to_regclass('public.price_trials')")
        sales, trial = cur.fetchone()
        if not sales:
            return 0
        if trial:
            cur.execute("SELECT close_price_trial(%s)", (store_code,))
        cur.execute("""
            SELECT sp.id, sp.asin FROM store_products sp JOIN stores s ON s.id=sp.store_id
            WHERE s.store_code=%s AND sp.first_sale_recalc_at IS NOT NULL AND sp.enabled
              AND NOT COALESCE(sp.no_price_change,false) AND NOT COALESCE(sp.force_stop,false)
              AND COALESCE(sp.current_status,'') NOT IN ('delete_pending','deleted','rms_deleted')
            ORDER BY sp.first_sale_priority_at NULLS LAST,sp.first_sale_recalc_at,sp.id
            LIMIT %s FOR UPDATE OF sp SKIP LOCKED
        """, (store_code, limit))
        pending = dict(cur.fetchall())
    if not pending:
        return 0
    rows = fetch_calc_targets(conn, store_code, list(set(pending.values())))
    targets = [calc_target_for_row(row) for row in rows if row[0] in pending]
    changed = update_target_batch(conn, targets, price_only=True)
    missing = set(pending) - changed
    if missing:
        with conn.cursor() as cur:
            cur.execute("UPDATE store_products SET first_sale_recalc_at=clock_timestamp(),first_sale_priority_at=NULL WHERE id=ANY(%s)", (list(missing),))
    return len(changed)


def recalc_targets(
    conn,
    store_code: str | None = None,
    asins: list[str] | None = None,
    dry_run: bool = False,
    verbose: bool = False,
) -> dict:
    rows = fetch_calc_targets(conn, store_code=store_code, asins=asins)

    if not rows:
        return {
            "rows": 0,
            "updated": 0,
            "skipped": 0,
            "errors": 0,
            "targets": [],
        }

    updated = 0
    skipped = 0
    errors = 0
    targets: list[dict] = []
    error_details: list[dict] = []

    if verbose:
        print("calculate target_price / target_stock start")
        if dry_run:
            print("dry-run: no DB updates")
        if asins:
            print(f"asin filter: {', '.join(asins)}")
        print("")

    for row in rows:
        result = None
        try:
            result = calc_target_for_row(row)
            updated += 1
            # Callers which update one ASIN at a time need the exact calculated
            # values to confirm that the transaction reached store_products.
            targets.append(result)

            if verbose:
                print(
                    f"{result['store_code']} / {result['asin']} / "
                    f"Item={result['mall_item_code'] or ''} / SKU={result['sku_code'] or ''} / "
                    f"amazon_price={result['amazon_price']} / "
                    f"target_price={result['target_price']} / "
                    f"stock={result['current_stock']}->{result['target_stock']} / "
                    f"{result['reason']}"
                )
        except Exception as e:
            errors += 1
            skipped += 1
            error_details.append({'store_product_id': row[0], 'store_code': row[1],
                                  'asin': row[10], 'error': str(e)})
            if verbose:
                if result is None:
                    store_code_value = row[1]
                    asin_value = row[10]
                    item_code_value = row[11] or ""
                    sku_code_value = row[12] or ""
                else:
                    store_code_value = result["store_code"]
                    asin_value = result["asin"]
                    item_code_value = result["mall_item_code"] or ""
                    sku_code_value = result["sku_code"] or ""
                print(
                    f"ERROR / {store_code_value} / {asin_value} / "
                    f"Item={item_code_value} / SKU={sku_code_value} / {e}"
                )

    changed_ids: set[int] = set()
    if not dry_run:
        try:
            for offset in range(0, len(targets), 500):
                changed_ids.update(update_target_batch(conn, targets[offset:offset + 500]))
        except Exception:
            # Never commit a partial batch set or report a DB failure as success.
            conn.rollback()
            raise
    for target in targets:
        target['db_updated'] = target['store_product_id'] in changed_ids
    if dry_run:
        conn.rollback()
    else:
        conn.commit()

    if verbose:
        print("")
        print(f"calculation summary: updated={updated}, skipped={skipped}, errors={errors}")

    return {
        "rows": len(rows),
        "updated": updated,
        "skipped": skipped,
        "errors": errors,
        "targets": targets,
        "db_updated_count": len(changed_ids),
        "error_details": error_details,
    }


def recalc_targets_for_asins(
    conn,
    store_code: str,
    asins: list[str],
    dry_run: bool = False,
    verbose: bool = False,
) -> dict:
    return recalc_targets(
        conn,
        store_code=store_code,
        asins=asins,
        dry_run=dry_run,
        verbose=verbose,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Calculate target_price / target_stock")
    parser.add_argument("--store", default="", help="Store code such as rakuten_1")
    parser.add_argument("--asin", default="", help="Recalculate a single ASIN")
    parser.add_argument("--asin-list", default="", help="Recalculate comma-separated ASINs")
    parser.add_argument("--dry-run", action="store_true", help="Show result without updating DB")
    parser.add_argument("--verbose-targets", action="store_true", help="Print every result for debugging")
    parser.add_argument("--output", default="", help="Full calculation result JSON path")
    args = parser.parse_args()

    store_code = args.store.strip() or None
    asins = parse_asin_args(args.asin, args.asin_list)

    conn = connect_db()

    try:
        print('価格・在庫の目標値を再計算しています。全件結果はJSONに保存します。', flush=True)
        result = recalc_targets(conn, store_code=store_code, asins=asins, dry_run=args.dry_run, verbose=args.verbose_targets)
    finally:
        conn.close()

    import json
    from pathlib import Path
    from datetime import datetime
    from uuid import uuid4
    destination = Path(args.output) if args.output else (
        Path(__file__).resolve().parents[1] / 'output' / 'target_recalc' /
        f"target_recalc_{datetime.now():%Y%m%d_%H%M%S}_{uuid4().hex[:8]}.json")
    destination.parent.mkdir(parents=True, exist_ok=True)
    result['dry_run'] = args.dry_run
    destination.write_text(json.dumps(result, ensure_ascii=False, default=str), encoding='utf-8')
    print(f"再計算完了: 対象={result['rows']}件 / 計算成功={result['updated']}件 / DB変更={result.get('db_updated_count', 0)}件 / エラー={result['errors']}件")
    print(f"全件結果JSON: {destination}")
    return 1 if result['errors'] else 0


if __name__ == "__main__":
    raise SystemExit(main())
