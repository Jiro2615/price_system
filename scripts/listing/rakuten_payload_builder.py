
from __future__ import annotations

import math

from scripts.listing.models import EvaluationResult, StoreSettings
from scripts.listing.text_sanitizer import sanitize_payload_text_for_rakuten_api


CUSTOMIZATION_OPTION_AMAZON_MCF_NOTICE = (
    "◆当店ではAmazon 社のFBA マルチチャネルサービスを一部活用しています。"
    "梱包にAmazon ロゴの記載やAmazonの配送員が商品をお届けする可能性がございます。"
    "この点、ご了承いただけますでしょうか？"
)
CUSTOMIZATION_OPTION_ACCEPT_VALUE = "了承の上購入する"
CUSTOMIZATION_OPTION_DELIVERY_PREFERENCE = "配送指示のご希望"
CUSTOMIZATION_OPTION_DELIVERY_PREFERENCE_VALUES = (
    "置配or郵便受けOK",
    "宅配ボックス希望",
    "手渡し希望",
)
CUSTOMIZATION_OPTION_DELIVERY_NOTICE = (
    "【配送指示に関するご注意】ご指定いただいても、配送状況や配送先の環境により、"
    "必ずしもご希望の配送方法でお届けできるとは限りません。最終的な配送方法は配送員の判断により変更となる場合があります。"
    "配達日時のご指定は承っておりません。"
)

REPRESENTATIVE_COLOR_ALLOWED_VALUES = {
    "-",
    "ブラック",
    "グレー",
    "ホワイト",
    "ブラウン",
    "ベージュ",
    "カーキグリーン",
    "ピンク",
    "ワインレッド",
    "レッド",
    "オレンジ",
    "イエロー",
    "グリーン",
    "ブルー",
    "ネイビー",
    "パープル",
    "ゴールド",
    "シルバー",
    "透明",
    "マルチカラー",
}

REPRESENTATIVE_COLOR_API_MAPPING = {
    "クリアブルーラメ": "ブルー",
}


CATALOG_ID_EXEMPTION_REASON_NO_APPLICABLE_PRODUCT_CODE = 5


def ceil_to_unit(value: int, unit: int) -> int:
    unit = max(1, int(unit or 1))
    return int(math.ceil(int(value) / unit) * unit)


def calc_listing_price(
    *,
    amazon_price: int,
    amazon_point: int,
    store_settings: StoreSettings,
) -> int:
    if amazon_price <= 0:
        raise ValueError("amazon_price must be positive")
    if store_settings.fee_rate < 0 or store_settings.fee_rate >= 1:
        raise ValueError(f"fee_rate is invalid: {store_settings.fee_rate}")

    amazon_cost = amazon_price - amazon_point if store_settings.use_amazon_point else amazon_price
    amazon_cost = max(0, int(amazon_cost))

    if str(store_settings.profit_mode or "amount").lower() == "rate":
        calculated_profit = math.ceil(amazon_cost * float(store_settings.profit_rate or 0.0))
    else:
        calculated_profit = int(store_settings.profit_amount or 0)

    base_cost = amazon_cost + int(store_settings.fixed_cost or 0) + calculated_profit
    raw_price = base_cost / (1 - float(store_settings.fee_rate))
    # 価格在庫チェックと同じく、必要額を1円単位で切り上げた後、
    # 店舗／価格帯ルールの端数単位へ切り上げる。
    calculated_price = ceil_to_unit(int(math.ceil(raw_price)), store_settings.rounding_unit)
    configured_floor = int(store_settings.rakuten_target_price_floor or 0)
    return max(calculated_price, configured_floor) if configured_floor > 0 else calculated_price


def build_customization_options() -> list[dict[str, object]]:
    return [
        {
            "displayName": CUSTOMIZATION_OPTION_AMAZON_MCF_NOTICE,
            "inputType": "MULTIPLE_SELECTION",
            "required": True,
            "selections": [
                {
                    "displayValue": CUSTOMIZATION_OPTION_ACCEPT_VALUE,
                }
            ],
        },
        {
            "displayName": CUSTOMIZATION_OPTION_DELIVERY_PREFERENCE,
            "inputType": "SINGLE_SELECTION",
            "required": True,
            "selections": [
                {"displayValue": value}
                for value in CUSTOMIZATION_OPTION_DELIVERY_PREFERENCE_VALUES
            ],
        },
        {
            "displayName": CUSTOMIZATION_OPTION_DELIVERY_NOTICE,
            "inputType": "MULTIPLE_SELECTION",
            "required": True,
            "selections": [
                {
                    "displayValue": CUSTOMIZATION_OPTION_ACCEPT_VALUE,
                }
            ],
        },
    ]


def _normalize_attribute_value_for_api(*, genre_id: int, name: str, value: str) -> str:
    if genre_id == 213661 and name == "代表カラー":
        if value in REPRESENTATIVE_COLOR_ALLOWED_VALUES:
            return value
        return REPRESENTATIVE_COLOR_API_MAPPING.get(value, "")
    return value


def _build_api_attributes(evaluation: EvaluationResult) -> list[dict[str, object]]:
    genre_id = int(evaluation.genre_id or 0)
    attributes: list[dict[str, object]] = []
    for attribute in evaluation.attributes:
        name = str(attribute.get("name") or "")
        value = str(attribute.get("value") or "")
        api_value = _normalize_attribute_value_for_api(genre_id=genre_id, name=name, value=value)
        if not name or not api_value:
            continue
        attributes.append({"name": name, "values": [api_value]})
    return attributes


def build_item_payload(
    *,
    management_number: str,
    evaluation: EvaluationResult,
    store_settings: StoreSettings,
    amazon_price: int,
    amazon_point: int,
    preserved_standard_price: int | None = None,
) -> dict[str, object]:
    if preserved_standard_price is not None and preserved_standard_price <= 0:
        raise ValueError("既出品の販売価格を取得できないため最新化できません")
    standard_price = preserved_standard_price if preserved_standard_price is not None else calc_listing_price(
        amazon_price=amazon_price,
        amazon_point=amazon_point,
        store_settings=store_settings,
    )

    shipping: dict[str, object] = {
        "postageIncluded": True,
    }
    shipping_method_group = str(store_settings.shipping_method_group or "").strip()
    if shipping_method_group:
        shipping["shippingMethodGroup"] = shipping_method_group

    variant = {
        "standardPrice": str(standard_price),
        "normalDeliveryDateId": int(store_settings.normal_delivery_date_id),
        "backOrderDeliveryDateId": int(store_settings.back_order_delivery_date_id),
        "shipping": shipping,
        "articleNumber": {
            "exemptionReason": CATALOG_ID_EXEMPTION_REASON_NO_APPLICABLE_PRODUCT_CODE,
        },
        "attributes": _build_api_attributes(evaluation),
    }

    payload = {
        "itemNumber": management_number,
        "title": evaluation.title,
        "itemType": "NORMAL",
        "genreId": str(int(evaluation.genre_id or 0)),
        "productDescription": {
            "pc": evaluation.description_pc,
            "sp": evaluation.description_sp,
        },
        "payment": {
            "taxRate": "0.1",
        },
        "features": {
            "inventoryDisplay": "DISPLAY_ABSOLUTE_STOCK_COUNT",
        },
        "images": [
            {
                "type": "CABINET",
                "location": f"/{management_number}_1.jpg",
            }
        ],
        "customizationOptions": build_customization_options(),
        "variants": {
            management_number: variant,
        },
    }
    return sanitize_payload_text_for_rakuten_api(payload)


def build_inventory_payload(
    *,
    management_number: str,
    quantity: int,
    store_settings: StoreSettings,
) -> dict[str, object]:
    safe_quantity = min(max(0, int(quantity)), int(store_settings.max_stock))
    payload: dict[str, object] = {
        "mode": "ABSOLUTE",
        "quantity": safe_quantity,
        "variantPath": {
            "managementNumber": management_number,
            "variantKey": management_number,
        },
    }
    if bool(getattr(store_settings, "send_inventory_delivery_ids", False)):
        normal_id = int(store_settings.normal_delivery_time_id or 0)
        back_order_id = int(store_settings.back_order_delivery_time_id or 0)
        ship_from_ids = [int(item) for item in list(store_settings.ship_from_ids) if str(item).strip()]
        if normal_id > 0 or back_order_id > 0:
            operation: dict[str, int] = {}
            if normal_id > 0:
                operation["normalDeliveryTimeId"] = normal_id
            if back_order_id > 0:
                operation["backOrderDeliveryTimeId"] = back_order_id
            payload["operationLeadTime"] = operation
        if ship_from_ids:
            payload["shipFromIds"] = ship_from_ids
    return payload
