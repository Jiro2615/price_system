
from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path

from dotenv import load_dotenv

from scripts.db_config import connect_db
from scripts.listing.models import StoreSettings
from scripts.listing.listing_text_policy import normalize_listing_text_policy_mode


BASE_DIR = Path(__file__).resolve().parents[2]
ENV_PATH = BASE_DIR.parent / ".env"
DEFAULT_LISTING_IMAGE_LIMIT = 1


def _env_names(store_code: str, suffix: str) -> tuple[str, str]:
    prefix = store_code.upper()
    return (f"{prefix}_{suffix}", f"RAKUTEN_LISTING_{suffix}")


def _get_env(store_code: str, suffix: str, default: str = "") -> str:
    load_dotenv(ENV_PATH)
    for name in _env_names(store_code, suffix):
        value = os.getenv(name)
        if value is not None and str(value).strip() != "":
            return str(value).strip()
    return default


def _to_int(value, default: int) -> int:
    if value is None or value == "":
        return default
    return int(float(value))


def _to_optional_positive_int(value) -> int | None:
    if value is None or str(value).strip() == "":
        return None
    parsed = int(float(value))
    return parsed if parsed > 0 else None


def _to_float(value, default: float) -> float:
    if value is None or value == "":
        return default
    return float(value)


def _to_bool(value, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _to_list(value: str) -> list[str]:
    return [item.strip() for item in str(value or "").split(",") if item.strip()]


def _normalize_folder_path(value: str) -> str:
    normalized = str(value or "").replace("\\", "/").strip()
    return normalized.strip("/")


def _default_cabinet_config(store_code: str) -> dict[str, object]:
    if str(store_code).strip().lower() == "rakuten_1":
        return {
            "folder_id": 13584708,
            "folder_name": "listing_test",
            "folder_path": "r_2025042547/listing_test",
            "shop_url": "ecprime500",
            "folder_node": 2,
        }
    return {}


def _get_store_cabinet_settings(store_code: str) -> dict[str, object]:
    """Return Cabinet values explicitly saved in the Store Settings screen."""
    with connect_db() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT COALESCE(ss.order_fulfillment_settings_json, '{}'::jsonb)
            FROM stores s
            LEFT JOIN store_settings ss ON ss.store_id = s.id
            WHERE s.store_code = %s
            """,
            (store_code,),
        )
        row = cur.fetchone()
    return dict(row[0] or {}) if row else {}


def get_store_cabinet_config(store_code: str) -> dict[str, object]:
    defaults = _default_cabinet_config(store_code)
    saved = _get_store_cabinet_settings(store_code)

    # Store Settings is the primary source.  The environment remains a fallback
    # for old installations and command-line-only deployments.
    folder_id_raw = str(saved.get("rakuten_cabinet_folder_id") or _get_env(store_code, "CABINET_FOLDER_ID", str(defaults.get("folder_id", ""))))
    folder_name = str(saved.get("rakuten_cabinet_folder_name") or _get_env(store_code, "CABINET_FOLDER_NAME", str(defaults.get("folder_name", ""))))
    folder_path = _normalize_folder_path(str(saved.get("rakuten_cabinet_folder_path") or saved.get("rakuten_cabinet_folder") or _get_env(store_code, "CABINET_FOLDER_PATH", str(defaults.get("folder_path", "")))))
    shop_url = str(saved.get("rakuten_shop_url") or _get_env(store_code, "CABINET_SHOP_URL", str(defaults.get("shop_url", ""))))
    folder_node_raw = str(saved.get("rakuten_cabinet_folder_node") or _get_env(store_code, "CABINET_FOLDER_NODE", str(defaults.get("folder_node", ""))))
    result = {
        "folder_id": _to_int(folder_id_raw, 0) if str(folder_id_raw).strip() else None,
        "folder_name": str(folder_name or "").strip(),
        "folder_path": folder_path,
        "shop_url": str(shop_url or "").strip(),
        "folder_node": _to_int(folder_node_raw, 0) if str(folder_node_raw).strip() else None,
    }
    if not result["folder_id"] or not result["folder_path"] or not result["shop_url"]:
        return {}
    return result


def _decimal_to_float(value, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, Decimal):
        return float(value)
    return float(value)


def get_store_settings(store_code: str, *, amazon_price: int | None = None, asin: str = "") -> StoreSettings:
    first_profit = None
    with connect_db() as conn, conn.cursor() as cur:
        extra = ""
        extra_params = ()
        if asin and amazon_price:
            cur.execute("SELECT to_regclass('public.rakuten_sale_lines')")
            if cur.fetchone()[0]:
                extra = """, CASE WHEN s.first_sale_enabled AND s.profit_mode='amount'
                       AND s.price_modify_enabled AND pr.first_profit_amount BETWEEN 0 AND pr.profit_amount
                       AND NOT EXISTS (SELECT 1 FROM asin_fixed_price_settings f
                           WHERE f.store_id=s.id AND f.asin=%s AND f.enabled)
                       AND COALESCE((SELECT SUM(units) FROM rakuten_sale_lines
                           WHERE store_id=s.id AND asin=%s),0) < s.first_sale_limit
                       THEN pr.first_profit_amount END"""
                extra_params = (asin, asin)
        cur.execute(
            f"""
            SELECT
                s.id,
                s.store_code,
                s.store_name,
                s.max_stock,
                s.fee_rate,
                s.use_amazon_point,
                s.profit_mode,
                s.fixed_cost,
                s.rounding_unit,
                pr.profit_rate,
                COALESCE(pr.profit_amount, 0) AS profit_amount,
                pr.fee_rate AS rule_fee_rate,
                pr.fixed_cost AS rule_fixed_cost,
                pr.rounding_unit AS rule_rounding_unit,
                CASE
                    WHEN COALESCE(ss.order_fulfillment_settings_json->>'rakuten_target_price_floor', '') ~ '^[0-9]+$'
                    THEN (ss.order_fulfillment_settings_json->>'rakuten_target_price_floor')::integer
                    ELSE NULL
                END AS rakuten_target_price_floor{extra}
            FROM stores s
            LEFT JOIN store_settings ss ON ss.store_id = s.id
            LEFT JOIN LATERAL (
                SELECT *
                FROM price_rules pr
                WHERE pr.store_id = s.id
                  AND pr.enabled = TRUE
                  AND (
                      %s::NUMERIC IS NULL
                      OR (
                          (pr.min_amazon_price IS NULL OR pr.min_amazon_price <= %s)
                          AND (pr.max_amazon_price IS NULL OR pr.max_amazon_price >= %s)
                      )
                  )
                ORDER BY pr.priority, pr.id
                LIMIT 1
            ) pr ON TRUE
            WHERE s.store_code = %s
            """,
            (*extra_params, amazon_price, amazon_price, amazon_price, store_code),
        )
        row = cur.fetchone()
        if row and extra:
            first_profit, row = row[-1], row[:-1]

    if row is None:
        raise RuntimeError(f"store not found: {store_code}")

    (
        store_id,
        resolved_store_code,
        store_name,
        max_stock,
        fee_rate,
        use_amazon_point,
        profit_mode,
        fixed_cost,
        rounding_unit,
        profit_rate,
        profit_amount,
        rule_fee_rate,
        rule_fixed_cost,
        rule_rounding_unit,
        rakuten_target_price_floor,
    ) = row

    if max_stock is None or int(max_stock) < 0:
        raise RuntimeError(f"max_stock is not configured safely: store_code={store_code}, max_stock={max_stock}")

    # Price calculations have one source of truth: the DB price rule selected
    # for this Amazon cost, with the store value only as its fallback.  Do not
    # let a legacy .env value silently diverge listing prices from the web UI
    # or the price/stock checker.
    effective_fee_rate = _decimal_to_float(rule_fee_rate, _decimal_to_float(fee_rate, 0.15))
    effective_fixed_cost = int(rule_fixed_cost if rule_fixed_cost is not None else (fixed_cost or 0))
    effective_rounding_unit = int(rule_rounding_unit if rule_rounding_unit is not None else (rounding_unit or 1))
    effective_profit_rate = float(profit_rate or 0.0)
    effective_mode = _get_env(store_code, "PROFIT_MODE", str(profit_mode or "amount"))
    if effective_mode != "amount":
        first_profit = None
    effective_profit_amount = int(first_profit if first_profit is not None else profit_amount or 0)
    ship_from_ids = _to_list(_get_env(store_code, "SHIP_FROM_IDS", "1"))
    if not ship_from_ids:
        raise RuntimeError(f"ship_from_ids is empty: store_code={store_code}")

    saved_listing_settings = _get_store_cabinet_settings(store_code)
    return StoreSettings(
        store_id=int(store_id),
        store_code=str(resolved_store_code),
        store_name=str(store_name or resolved_store_code),
        max_stock=int(max_stock),
        fee_rate=effective_fee_rate,
        use_amazon_point=_to_bool(_get_env(store_code, "USE_AMAZON_POINT", ""), bool(use_amazon_point)),
        profit_mode=effective_mode,
        first_sale_profit=first_profit,
        profit_rate=effective_profit_rate,
        profit_amount=effective_profit_amount,
        fixed_cost=effective_fixed_cost,
        rounding_unit=max(1, effective_rounding_unit),
        normal_delivery_date_id=_to_int(_get_env(store_code, "NORMAL_DELIVERY_DATE_ID", "1"), 1),
        back_order_delivery_date_id=_to_int(_get_env(store_code, "BACK_ORDER_DELIVERY_DATE_ID", "1"), 1),
        normal_delivery_time_id=_to_int(_get_env(store_code, "NORMAL_DELIVERY_TIME_ID", "1"), 1),
        back_order_delivery_time_id=_to_int(_get_env(store_code, "BACK_ORDER_DELIVERY_TIME_ID", "1"), 1),
        ship_from_ids=ship_from_ids,
        rakuten_target_price_floor=_to_optional_positive_int(rakuten_target_price_floor),
        shipping_method_group=_get_env(store_code, "SHIPPING_METHOD_GROUP", ""),
        cabinet=get_store_cabinet_config(store_code),
        image_overlay=dict(saved_listing_settings.get("listing_image_overlay") or {}),
        listing_text_policy_mode=normalize_listing_text_policy_mode(saved_listing_settings.get("listing_text_policy_mode")),
        management_suffix=_get_env(store_code, "MANAGEMENT_SUFFIX", "187") or "187",
        send_inventory_delivery_ids=_to_bool(_get_env(store_code, "SEND_INVENTORY_DELIVERY_IDS", ""), False),
        listing_image_limit=_to_optional_positive_int(_get_env(store_code, "LISTING_IMAGE_LIMIT", str(DEFAULT_LISTING_IMAGE_LIMIT))),
    )
