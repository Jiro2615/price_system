from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, TypeVar

from scripts.listing.attribute_resolver import build_resolved_fields
from scripts.listing.common_settings import load_listing_common_settings, build_seller_count_evaluation
from scripts.listing.book_format import digital_book_reason
from scripts.listing.game_delivery_policy import game_delivery_block
from scripts.listing.content_refresh_policy import content_identity_error
from scripts.listing.dry_run_summary import (
    build_blocking_reasons,
    build_execution_summary,
    build_review_checklist,
    build_warnings,
)
from scripts.listing.image_plan import build_image_download_plan
from scripts.listing.listing_evaluator import evaluate_listing
from scripts.listing.amazon_category_policy import category_exclusion_result, can_bypass_category
from scripts.listing.management_number import build_management_number_bundle_from_selected, generate_management_number_bundle
from scripts.listing.models import AmazonCheckResult, EvaluationResult, KeepaProductData, ListingCommonSettings, MasterData, ResolvedField, StoreSettings
from scripts.listing.listing_text_policy import normalize_listing_text_policy_mode
from scripts.listing.rakuten_marketplace_policy import is_cosmetics_category
from scripts.listing.rakuten_payload_builder import build_inventory_payload, build_item_payload
from scripts.listing.forced_word_policy import load_groups, screen_forced_words, persist_company_brand_exclusion
from scripts.listing.listing_text_policy import plain_text


T = TypeVar("T")


@dataclass
class PrepareListingRequest:
    asin: str
    store_code: str
    master_dir: Path
    dry_run: bool = False
    offline: bool = False
    skip_amazon: bool = False
    skip_keepa: bool = False
    management_number: str = ""
    update_existing: bool = False
    # Only the confirmed ASIN replacement worker supplies this. Ordinary
    # content refresh continues preserving the existing price and stock.
    replace_source_asin: str = ""
    allow_missing_master: bool = False
    page_timeout_ms: int = 15000
    store_settings_json: Path | None = None
    amazon_result_json: Path | None = None
    keepa_result_json: Path | None = None
    bypass_rules: tuple[str, ...] = ()
    forced_company_brand_block: bool = False
    # Explicit checkbox OFF in forced listing only; ordinary listings retain
    # the durable ledger even though they do not enable the forced-word mode.
    ignore_cached_company_brand_ng: bool = False
    forced_word_review_mode: bool = False
    approved_forced_word_review_token: str = ""
    require_minimum_same_jan_listings: bool = False
    minimum_rakuten_shops: int = 5


def fetch_keepa_result_sync(asin: str) -> KeepaProductData:
    from scripts.listing.keepa_product_client import KeepaClient, load_keepa_api_key

    keepa_client = KeepaClient(api_key=load_keepa_api_key())
    return keepa_client.fetch_product(asin)


def fetch_keepa_precheck_result_sync(asin: str) -> KeepaProductData:
    """Fetch only the low-token Keepa fields needed before Amazon browsing."""
    from scripts.listing.keepa_product_client import KeepaClient, load_keepa_api_key

    keepa_client = KeepaClient(api_key=load_keepa_api_key())
    return keepa_client.fetch_product(asin, offer_count=None)


def load_store_settings(store_code: str, *, amazon_price: int | None = None, asin: str = "") -> StoreSettings:
    from scripts.listing.store_config import get_store_settings

    return get_store_settings(store_code, amazon_price=amazon_price, asin=asin)


def load_common_settings(*compatibility_sources: object) -> tuple[ListingCommonSettings, list[str]]:
    return load_listing_common_settings(*compatibility_sources)


def load_master_records(master_dir: Path, allow_missing: bool) -> MasterData:
    from scripts.listing.master_loader import load_master_data

    return load_master_data(master_dir, allow_missing=allow_missing)


def apply_store_master_overrides(master_data: MasterData, master_dir: Path, store_code: str) -> MasterData:
    from scripts.listing.master_loader import apply_store_allowed_phrase_overrides

    return apply_store_allowed_phrase_overrides(master_data, master_dir, store_code)


def apply_asin_master_overrides(master_data: MasterData, store_code: str, asin: str) -> MasterData:
    from scripts.listing.listing_master_db import apply_asin_allowed_phrase_overrides
    return apply_asin_allowed_phrase_overrides(master_data, store_code, asin)


def fetch_amazon_result_for_listing(asin: str, page_timeout_ms: int) -> AmazonCheckResult:
    from scripts.listing.amazon_bridge import fetch_amazon_result_sync

    return fetch_amazon_result_sync(asin, page_timeout_ms=page_timeout_ms)


def find_existing_listing_for_store(asin: str, store_code: str) -> dict[str, Any] | None:
    from scripts.listing.listing_duplicate_check import find_existing_listing
    return find_existing_listing(asin, store_code)


def load_preparation_masters(request, master_data_loader, batch_local_data=None):
    if batch_local_data is not None:
        batch_local_data.validate_scope(request)
        return batch_local_data.masters()
    if not request.offline and master_data_loader is load_master_records:
        from scripts.listing.master_loader import load_active_master_data
        return load_active_master_data(Path(request.master_dir), request.store_code, request.allow_missing_master)
    # Preserve explicit injected loaders and file-based offline fixtures.
    masters = master_data_loader(Path(request.master_dir), request.allow_missing_master)
    return apply_store_master_overrides(masters, Path(request.master_dir), request.store_code)


def precheck_local_listing_exclusion(
    request: PrepareListingRequest,
    *,
    store_settings_loader: Callable[[str], StoreSettings] = load_store_settings,
    master_data_loader: Callable[[Path, bool], MasterData] = load_master_records,
    common_settings_loader: Callable[..., tuple[ListingCommonSettings, list[str]]] = load_common_settings,
    existing_listing_lookup: Callable[[str, str], dict[str, Any] | None] = find_existing_listing_for_store,
    batch_local_data=None,
) -> dict[str, object] | None:
    """Return a local-only exclusion result before opening an Amazon page."""
    if request.update_existing:
        # The real preparation validates the existing target. Local listing
        # eligibility must not prevent refreshing a previously forced listing.
        return None
    asin = request.asin.strip().upper()
    mode = "offline" if request.offline else "dry_run"
    warnings: list[str] = []
    if batch_local_data is not None:
        batch_local_data.validate_scope(request)
        store_settings = batch_local_data.settings(store_settings_loader)
        common_settings, common_setting_warnings = batch_local_data.common_settings(common_settings_loader, store_settings)
        existing_listing_lookup = batch_local_data.existing
    else:
        store_settings = _resolve_store_settings(request, store_settings_loader)
        common_settings, common_setting_warnings = common_settings_loader(store_settings)
    warnings.extend(common_setting_warnings)
    # ASIN phrase exceptions cannot override duplicates, blacklist or past-NG.
    # Load them only for candidates that reach the content evaluator.

    existing_listing = None if request.offline else existing_listing_lookup(asin, request.store_code)
    if existing_listing and not request.update_existing:
        management_number = str(existing_listing.get("management_number") or "")
        source = str(existing_listing.get("source") or "store_products")
        return _base_result(
            mode=mode, asin=asin, amazon_result=None, keepa_result=None,
            listing_status="already_listed", listing_reason=f"既に出品済み: {management_number}",
            warnings=warnings + [f"existing listing matched before external checks: {asin} ({source})"],
            missing_master_files=[], master_dir=Path(request.master_dir),
            store_settings=store_settings, common_settings=common_settings,
            existing_management_number=management_number,
        )
    master_data = load_preparation_masters(request, master_data_loader, batch_local_data)
    durable = _company_brand_ng_precheck(request, master_data, store_settings, common_settings, warnings)
    if durable is not None:
        return durable
    bypass_rules = set(request.bypass_rules or ())
    if asin in master_data.kako_ng and "past_ng" not in bypass_rules:
        return _base_result(
            mode=mode, asin=asin, amazon_result=None, keepa_result=None,
            listing_status="business_ng", listing_reason=f"過去NG: {master_data.kako_ng[asin]}",
            warnings=warnings + [f"past NG matched before external checks: {asin}"],
            missing_master_files=master_data.missing_files, master_dir=Path(request.master_dir),
            store_settings=store_settings, common_settings=common_settings,
        )
    if asin in master_data.blacklist and "blacklist" not in bypass_rules:
        return _base_result(
            mode=mode, asin=asin, amazon_result=None, keepa_result=None,
            listing_status="business_ng", listing_reason="ブラックリスト",
            warnings=warnings + [f"blacklist matched before external checks: {asin}"],
            missing_master_files=master_data.missing_files, master_dir=Path(request.master_dir),
            store_settings=store_settings, common_settings=common_settings,
        )
    return None


def _company_brand_ng_precheck(request, master_data, store_settings, common_settings, warnings):
    if request.ignore_cached_company_brand_ng and not request.forced_company_brand_block:
        return None
    asin = request.asin.strip().upper()
    reason = master_data.company_brand_ng.get(asin)
    if reason is None:
        return None
    result = _base_result(
        mode="offline" if request.offline else "dry_run", asin=asin, amazon_result=None, keepa_result=None,
        listing_status="company_brand_blocked", listing_reason=f"蓄積済みの禁止会社・ブランドNG: {reason}",
        warnings=warnings + ["蓄積済みの会社・ブランドNGのためKeepa・Amazon取得前に除外しました"],
        missing_master_files=master_data.missing_files, master_dir=Path(request.master_dir),
        store_settings=store_settings, common_settings=common_settings,
    )
    result["company_brand_ng_cached"] = True
    return result


def _load_json_payload(path: Path, label: str) -> dict[str, object]:
    resolved = Path(path)
    if not resolved.exists():
        raise RuntimeError(f"{label} JSON not found: {resolved}")
    return json.loads(resolved.read_text(encoding="utf-8"))


def _extract_embedded_payload(payload: dict[str, object], *, label: str) -> dict[str, object]:
    embedded_key_map = {
        "store settings": "store_settings",
        "Amazon result": "amazon_result",
        "Keepa result": "keepa_result",
    }
    embedded_key = embedded_key_map.get(label)
    if not embedded_key:
        return payload
    embedded = payload.get(embedded_key)
    if isinstance(embedded, dict):
        return embedded
    return payload


def _load_dataclass_from_json(path: Path, cls: type[T], label: str) -> T:
    payload = _load_json_payload(path, label)
    if not isinstance(payload, dict):
        raise RuntimeError(f"{label} JSON must be an object")
    payload = _extract_embedded_payload(payload, label=label)
    if not isinstance(payload, dict):
        raise RuntimeError(f"{label} payload must be an object")
    return cls(**payload)


def _resolve_store_settings(
    request: PrepareListingRequest,
    store_settings_loader: Callable[[str], StoreSettings],
) -> StoreSettings:
    if request.offline:
        if request.store_settings_json is None:
            raise RuntimeError("--offline requires --store-settings-json")
        return _load_dataclass_from_json(request.store_settings_json, StoreSettings, "store settings")
    return store_settings_loader(request.store_code)


def _resolve_amazon_result(
    request: PrepareListingRequest,
    asin: str,
    amazon_fetcher: Callable[[str, int], AmazonCheckResult],
    warnings: list[str],
) -> AmazonCheckResult | None:
    if request.offline:
        if request.amazon_result_json is None:
            warnings.append("\u30aa\u30d5\u30e9\u30a4\u30f3\u30e2\u30fc\u30c9: Amazon result JSON \u304c\u6307\u5b9a\u3055\u308c\u3066\u3044\u307e\u305b\u3093")
            return None
        return _load_dataclass_from_json(request.amazon_result_json, AmazonCheckResult, "Amazon result")
    if request.skip_amazon:
        warnings.append("Amazon check skipped by CLI option")
        return None
    return amazon_fetcher(asin, request.page_timeout_ms)


def _resolve_keepa_result(
    request: PrepareListingRequest,
    asin: str,
    keepa_fetcher: Callable[[str], KeepaProductData],
    warnings: list[str],
) -> KeepaProductData | None:
    if request.offline:
        if request.keepa_result_json is None:
            warnings.append("\u30aa\u30d5\u30e9\u30a4\u30f3\u30e2\u30fc\u30c9: Keepa result JSON \u304c\u6307\u5b9a\u3055\u308c\u3066\u3044\u307e\u305b\u3093")
            return None
        return _load_dataclass_from_json(request.keepa_result_json, KeepaProductData, "Keepa result")
    if request.skip_keepa:
        warnings.append("Keepa check skipped by CLI option")
        return None
    return keepa_fetcher(asin)


def _get_text_attr(value: object, name: str) -> str:
    if isinstance(value, dict):
        raw = value.get(name)
    else:
        raw = getattr(value, name, "")
    return str(raw or "").strip()


def _get_bool_attr(value: object, name: str) -> bool:
    if isinstance(value, dict):
        raw = value.get(name)
    else:
        raw = getattr(value, name, False)
    return bool(raw)


def _classify_keepa_fetch_exception(exc: Exception) -> tuple[str, str]:
    message = str(exc).strip() or exc.__class__.__name__
    lowered = message.lower()
    if "no products" in lowered or "no product" in lowered or "product not found" in lowered:
        return ("missing_required_data", message)
    return ("system_error", message)


def _classify_keepa_result_value(keepa_result: object) -> tuple[str, str] | None:
    if keepa_result is None or isinstance(keepa_result, KeepaProductData):
        return None
    if _get_bool_attr(keepa_result, "system_error"):
        reason = _get_text_attr(keepa_result, "ng_reason") or _get_text_attr(keepa_result, "error") or "Keepa system error"
        return ("system_error", reason)
    if _get_bool_attr(keepa_result, "business_ng"):
        reason = _get_text_attr(keepa_result, "ng_reason") or _get_text_attr(keepa_result, "error") or "Keepa business NG"
        return ("business_ng", reason)
    if isinstance(keepa_result, dict) and not keepa_result:
        return ("missing_required_data", "Keepa result is empty")
    return None


def _base_result(
    *,
    mode: str,
    asin: str,
    amazon_result: AmazonCheckResult | None,
    keepa_result: KeepaProductData | None,
    listing_status: str,
    listing_reason: str,
    warnings: list[str],
    missing_master_files: list[str],
    master_dir: Path,
    store_settings: StoreSettings,
    common_settings: ListingCommonSettings,
    matched_master_rules: list[object] | None = None,
    management_number: str | None = None,
    management_number_candidates: object | None = None,
    resolved_fields: dict[str, object] | None = None,
    resolved_attributes: dict[str, object] | None = None,
    seller_count_evaluation: dict[str, object] | None = None,
    allowed_phrase_matches: list[dict[str, object]] | None = None,
    matched_forbidden_words: list[dict[str, object]] | None = None,
    required_separate_checks: list[str] | None = None,
    matched_separate_check_phrases: list[dict[str, object]] | None = None,
    legacy_spacing_reviews: list[dict[str, object]] | None = None,
    prohibited_word_exceptions: list[dict[str, object]] | None = None,
    main_image_url: str | None = None,
    image_urls: list[str] | None = None,
    image_source: str | None = None,
    image_download_plan: dict[str, object] | None = None,
    item_payload: dict[str, object] | None = None,
    inventory_payload: dict[str, object] | None = None,
    image_candidates: list[dict[str, str]] | None = None,
    existing_management_number: str | None = None,
    representative_color_mapping: dict[str, object] | None = None,
    provisional_genre_candidate: dict[str, object] | None = None,
    compliance_evidence: dict[str, object] | None = None,
    forced_bypass_checks: list[dict[str, object]] | None = None,
    force_bypass_rules: tuple[str, ...] = (),
) -> dict[str, object]:
    genre_id_value = None
    if item_payload is not None:
        genre_id_value = item_payload.get("genreId")
    elif isinstance(resolved_fields, dict):
        raw_genre = resolved_fields.get("genre_id")
        if isinstance(raw_genre, dict):
            genre_id_value = raw_genre.get("value")
        else:
            genre_id_value = getattr(raw_genre, "value", None)

    blocking_reasons = build_blocking_reasons(
        listing_status=listing_status,
        listing_reason=listing_reason,
        seller_count_evaluation=seller_count_evaluation,
        existing_management_number=existing_management_number,
    )
    computed_warnings = build_warnings(
        existing_warnings=warnings,
        resolved_attributes=resolved_attributes,
        image_download_plan=image_download_plan,
        legacy_spacing_reviews=legacy_spacing_reviews,
    )
    review_checklist = build_review_checklist(
        store_code=store_settings.store_code,
        asin=asin,
        genre_id=genre_id_value,
        amazon_result=amazon_result,
        keepa_result=keepa_result,
        resolved_attributes=resolved_attributes,
        main_image_url=main_image_url,
        image_urls=list(image_urls or []),
        seller_count_evaluation=seller_count_evaluation,
        listing_status=listing_status,
        listing_reason=listing_reason,
        existing_management_number=existing_management_number,
        management_number=management_number,
        item_payload=item_payload,
        inventory_payload=inventory_payload,
        provisional_genre_candidate=provisional_genre_candidate,
    )
    execution_summary = build_execution_summary(
        listing_status=listing_status,
        blocking_reasons=blocking_reasons,
        warnings=computed_warnings,
        management_number=management_number,
        item_payload=item_payload,
        inventory_payload=inventory_payload,
    )
    return {
        "mode": mode,
        "asin": asin,
        "store_code": store_settings.store_code,
        "amazon_result": amazon_result,
        "keepa_result": keepa_result,
        "matched_master_rules": matched_master_rules or [],
        "listing_status": listing_status,
        "listing_reason": listing_reason,
        "execution_allowed": execution_summary["can_execute_listing"],
        "blocking_reasons": blocking_reasons,
        "management_number": management_number,
        "existing_management_number": existing_management_number,
        "management_number_candidates": management_number_candidates,
        "resolved_fields": resolved_fields,
        "resolved_attributes": resolved_attributes,
        "allowed_phrase_matches": allowed_phrase_matches or [],
        "matched_forbidden_words": matched_forbidden_words or [],
        "prohibited_word_exceptions": prohibited_word_exceptions or [],
        "required_separate_checks": required_separate_checks or [],
        "matched_separate_check_phrases": matched_separate_check_phrases or [],
        "legacy_spacing_reviews": legacy_spacing_reviews or [],
        "main_image_url": main_image_url,
        "image_urls": image_urls or [],
        "image_source": image_source or "none",
        "image_download_plan": image_download_plan,
        "item_payload": item_payload,
        "inventory_payload": inventory_payload,
        "image_candidates": image_candidates or [],
        "representative_color_mapping": representative_color_mapping or {},
        "provisional_genre_candidate": provisional_genre_candidate or {},
        "compliance_evidence": compliance_evidence or {},
        "forced_bypass_checks": forced_bypass_checks or [],
        "force_bypass_rules": list(force_bypass_rules),
        "warnings": computed_warnings,
        "missing_master_files": missing_master_files,
        "master_dir": str(Path(master_dir).resolve()),
        "common_settings": {
            "min_avg90_new_offer_count": common_settings.min_avg90_new_offer_count,
        },
        "store_settings": {
            "store_code": store_settings.store_code,
            "first_sale_profit": getattr(store_settings, "first_sale_profit", None),
            "listing_text_policy_mode": normalize_listing_text_policy_mode(store_settings.listing_text_policy_mode),
            "max_stock": store_settings.max_stock,
            "normal_delivery_date_id": store_settings.normal_delivery_date_id,
            "back_order_delivery_date_id": store_settings.back_order_delivery_date_id,
            "normal_delivery_time_id": store_settings.normal_delivery_time_id,
            "back_order_delivery_time_id": store_settings.back_order_delivery_time_id,
            "ship_from_ids": store_settings.ship_from_ids,
            "cabinet": getattr(store_settings, "cabinet", {}) or {},
            "image_overlay": getattr(store_settings, "image_overlay", {}) or {},
        },
        "seller_count_evaluation": seller_count_evaluation,
        "review_checklist": review_checklist,
        "execution_summary": execution_summary,
    }


def _extract_item_attribute_value(item_payload: dict[str, object] | None, attribute_name: str) -> str:
    if not isinstance(item_payload, dict):
        return ""
    variants = item_payload.get("variants") or {}
    if not isinstance(variants, dict) or not variants:
        return ""
    first_variant = next(iter(variants.values()))
    if not isinstance(first_variant, dict):
        return ""
    for attribute in first_variant.get("attributes") or []:
        if isinstance(attribute, dict) and str(attribute.get("name") or "") == attribute_name:
            raw_values = attribute.get("values")
            if isinstance(raw_values, list):
                for item in raw_values:
                    value = str(item or "").strip()
                    if value:
                        return value
            return str(attribute.get("value") or "").strip()
    return ""


def _build_representative_color_mapping(
    resolved_attributes: dict[str, object] | None,
    item_payload: dict[str, object] | None,
) -> dict[str, object]:
    resolved_attributes = resolved_attributes or {}
    original_value = ""
    raw_field = resolved_attributes.get("代表カラー")
    if isinstance(raw_field, dict):
        original_value = str(raw_field.get("value") or "").strip()
    else:
        original_value = str(getattr(raw_field, "value", "") or "").strip()
    api_value = _extract_item_attribute_value(item_payload, "代表カラー")
    if not original_value and not api_value:
        return {}
    return {
        "original_value": original_value,
        "api_value": api_value,
        "reason": "SELECTIVE attribute for genreId=213661 requires dictionary value" if original_value and api_value and original_value != api_value else "API value matches extracted value",
        "attribute_id": 8 if original_value or api_value else None,
    }


def _classify_amazon_result(asin: str, amazon_result: AmazonCheckResult | None, *, content_refresh: bool = False) -> tuple[str, str] | None:
    if amazon_result is None:
        return None
    if amazon_result.amazon_confirmation_waiting:
        return ("amazon_confirmation_waiting", amazon_result.ng_reason or "Amazon確認待ち")
    if amazon_result.system_error:
        return ("system_error", amazon_result.ng_reason or "Amazon確認でシステムエラー")
    if content_refresh:
        reason = content_identity_error(asin, amazon_result)
        return ("business_ng", reason) if reason else None
    if amazon_result.business_ng:
        return ("business_ng", amazon_result.ng_reason or "Amazon確認でNG")
    if amazon_result.page_asin and amazon_result.page_asin != asin:
        return ("business_ng", "ASIN不一致")
    if amazon_result.amazon_price is None or amazon_result.amazon_price <= 0:
        return ("business_ng", "Amazon価格が取得できません")
    if amazon_result.available_qty is None or amazon_result.available_qty <= 0:
        return ("business_ng", "Amazon在庫がありません")
    if amazon_result.gift_available is not True:
        return ("business_ng", "Amazonギフト設定が無効です")
    return None


def prepare_listing(
    request: PrepareListingRequest,
    *,
    store_settings_loader: Callable[[str], StoreSettings] = load_store_settings,
    master_data_loader: Callable[[Path, bool], MasterData] = load_master_records,
    amazon_fetcher: Callable[[str, int], AmazonCheckResult] = fetch_amazon_result_for_listing,
    keepa_fetcher: Callable[[str], KeepaProductData] = fetch_keepa_result_sync,
    resolved_fields_builder: Callable[..., dict[str, object]] = build_resolved_fields,
    image_plan_builder: Callable[..., dict[str, object]] = build_image_download_plan,
    evaluator: Callable[..., EvaluationResult] = evaluate_listing,
    common_settings_loader: Callable[..., tuple[ListingCommonSettings, list[str]]] = load_common_settings,
    existing_listing_lookup: Callable[[str, str], dict[str, Any] | None] = find_existing_listing_for_store,
    management_number_builder: Callable[[str], object] = generate_management_number_bundle,
    item_payload_builder: Callable[..., dict[str, object]] = build_item_payload,
    inventory_payload_builder: Callable[..., dict[str, object]] = build_inventory_payload,
    batch_local_data=None,
) -> dict[str, object]:
    asin = request.asin.strip().upper()
    warnings: list[str] = []
    mode = "offline" if request.offline else "dry_run"

    if request.offline:
        warnings.append("\u30aa\u30d5\u30e9\u30a4\u30f3\u30e2\u30fc\u30c9: \u30ed\u30fc\u30ab\u30eb fixture JSON \u306e\u307f\u3092\u4f7f\u7528\u3057\u307e\u3059")
    elif not request.dry_run:
        warnings.append("\u3053\u306e\u30b3\u30de\u30f3\u30c9\u306f\u975e\u7834\u58ca\u30e2\u30fc\u30c9\u5c02\u7528\u306e\u305f\u3081\u3001dry-run \u3068\u3057\u3066\u7d9a\u884c\u3057\u307e\u3059")

    store_settings = _resolve_store_settings(request, store_settings_loader)
    common_settings, common_setting_warnings = common_settings_loader(store_settings)
    warnings.extend(common_setting_warnings)

    if batch_local_data is not None:
        existing_listing_lookup = batch_local_data.existing

    existing_listing = None if request.offline else existing_listing_lookup(asin, request.store_code)
    if request.update_existing and not existing_listing:
        raise RuntimeError("最新化対象の有効な既出品がありません（新規出品は行いません）")
    if request.update_existing and existing_listing and existing_listing.get('replacement_reserved'):
        raise RuntimeError("ASIN入れ替え依頼が残っています。専用画面で状態を確認してください")
    if existing_listing and not request.update_existing:
        existing_management_number = str(existing_listing.get("management_number") or "")
        existing_source = str(existing_listing.get("source") or "store_products")
        return _base_result(
            mode=mode,
            asin=asin,
            amazon_result=None,
            keepa_result=None,
            listing_status="already_listed",
            listing_reason=f"既に出品済み: {existing_management_number}",
            warnings=warnings + [f"existing listing matched before external checks: {asin} ({existing_source})"],
            missing_master_files=[],
            master_dir=Path(request.master_dir),
            store_settings=store_settings,
            common_settings=common_settings,
            existing_management_number=existing_management_number,
        )

    if existing_listing and request.update_existing:
        if request.replace_source_asin and (
            request.replace_source_asin == asin
            or existing_listing.get("asin") != request.replace_source_asin
        ):
            raise RuntimeError("ASIN入れ替え元の商品確認が一致しません")
        existing_management_number = str(existing_listing.get("management_number") or "").strip()
        if not existing_management_number:
            raise RuntimeError("既出品の管理番号が取得できないため最新化できません")
        request.management_number = existing_management_number
        warnings.append(f"既出品を最新化します: {existing_management_number}")

    master_data = load_preparation_masters(request, master_data_loader, batch_local_data)
    # Past-NG/blacklist decisions are entirely local. Do not open Amazon or
    # call Keepa for an ASIN already disallowed by the active master.
    durable = None if request.update_existing else _company_brand_ng_precheck(request, master_data, store_settings, common_settings, warnings)
    if durable is not None:
        return durable
    bypass_rules = set(request.bypass_rules or ())
    if not request.update_existing and asin in master_data.kako_ng and "past_ng" not in bypass_rules:
        return _base_result(
            mode=mode, asin=asin, amazon_result=None, keepa_result=None,
            listing_status="business_ng", listing_reason=f"過去NG: {master_data.kako_ng[asin]}",
            warnings=warnings + [f"past NG matched before external checks: {asin}"],
            missing_master_files=master_data.missing_files, master_dir=Path(request.master_dir),
            store_settings=store_settings, common_settings=common_settings,
        )
    if not request.update_existing and asin in master_data.blacklist and "blacklist" not in bypass_rules:
        return _base_result(
            mode=mode,
            asin=asin,
            amazon_result=None,
            keepa_result=None,
            listing_status="business_ng",
            listing_reason="ブラックリスト",
            warnings=warnings + [f"blacklist matched before external checks: {asin}"],
            missing_master_files=master_data.missing_files,
            master_dir=Path(request.master_dir),
            store_settings=store_settings,
            common_settings=common_settings,
        )

    # Phrase exceptions matter only after the local-only ASIN exclusions.
    if not request.update_existing:
        master_data = apply_asin_master_overrides(master_data, request.store_code, request.asin)
    amazon_result = _resolve_amazon_result(request, asin, amazon_fetcher, warnings)
    amazon_classification = _classify_amazon_result(asin, amazon_result, content_refresh=request.update_existing)
    if request.replace_source_asin:
        if not request.update_existing:
            raise RuntimeError("ASIN入れ替えは既存商品専用です")
        # Refresh normally ignores sale eligibility; replacement explicitly
        # resumes selling, so BOTH identity and fresh purchasing checks apply.
        amazon_classification = amazon_classification or _classify_amazon_result(asin, amazon_result)
        if amazon_result is None:
            amazon_classification = ("system_error", "新ASINのAmazon確認結果がありません")
    if amazon_classification is not None:
        listing_status, listing_reason = amazon_classification
        return _base_result(
            mode=mode,
            asin=asin,
            amazon_result=amazon_result,
            keepa_result=None,
            listing_status=listing_status,
            listing_reason=listing_reason,
            warnings=warnings,
            missing_master_files=master_data.missing_files,
            master_dir=Path(request.master_dir),
            store_settings=store_settings,
            common_settings=common_settings,
        )

    # Price rules are selected by the checked Amazon price.  The initial
    # settings load is still used for local prechecks; reload only the default
    # production loader here so injected/offline test settings remain intact.
    if (not request.update_existing or request.replace_source_asin) and store_settings_loader is load_store_settings and amazon_result and amazon_result.amazon_price:
        store_settings = store_settings_loader(
            request.store_code,
            amazon_price=int(amazon_result.amazon_price),
            asin=asin,
        )

    try:
        keepa_result = _resolve_keepa_result(request, asin, keepa_fetcher, warnings)
    except Exception as exc:
        listing_status, listing_reason = _classify_keepa_fetch_exception(exc)
        return _base_result(
            mode=mode,
            asin=asin,
            amazon_result=amazon_result,
            keepa_result=None,
            listing_status=listing_status,
            listing_reason=listing_reason,
            warnings=warnings,
            missing_master_files=master_data.missing_files,
            master_dir=Path(request.master_dir),
            store_settings=store_settings,
            common_settings=common_settings,
        )

    keepa_classification = _classify_keepa_result_value(keepa_result)
    if keepa_classification is not None:
        listing_status, listing_reason = keepa_classification
        return _base_result(
            mode=mode,
            asin=asin,
            amazon_result=amazon_result,
            keepa_result=None,
            listing_status=listing_status,
            listing_reason=listing_reason,
            warnings=warnings,
            missing_master_files=master_data.missing_files,
            master_dir=Path(request.master_dir),
            store_settings=store_settings,
            common_settings=common_settings,
        )

    if not request.update_existing or request.replace_source_asin:
        delivery_block = game_delivery_block(keepa_result, getattr(amazon_result, "title", ""))
        if delivery_block:
            return _base_result(
                mode=mode, asin=asin, amazon_result=amazon_result, keepa_result=keepa_result,
                **delivery_block, warnings=warnings, missing_master_files=master_data.missing_files,
                master_dir=Path(request.master_dir), store_settings=store_settings, common_settings=common_settings,
            )
    category_block = None if request.update_existing else category_exclusion_result(keepa_result, master_data.amazon_category_exclusions)
    if category_block and not can_bypass_category(category_block, bypass_rules):
        return _base_result(
            mode=mode, asin=asin, amazon_result=amazon_result, keepa_result=keepa_result,
            listing_status=category_block['listing_status'], listing_reason=category_block['listing_reason'],
            warnings=warnings, missing_master_files=master_data.missing_files,
            master_dir=Path(request.master_dir), store_settings=store_settings, common_settings=common_settings,
        )

    # These facts already come from Keepa. Check them before attributes,
    # Japanese-regulated evidence or marketplace HTTP requests. A caller's
    # explicit seller-count bypass remains in force; adult/digital rules do not.
    cheap_reason = None if request.update_existing else digital_book_reason(keepa_result)
    if not request.update_existing and not cheap_reason and keepa_result.is_adult:
        cheap_reason = "Keepa isAdult=true"
    if not request.update_existing and not cheap_reason and "seller_count" not in bypass_rules:
        if keepa_result.avg90_new_offer_count is None:
            cheap_reason = "過去90日の新品出品者数平均が未取得のため出品不可"
        else:
            seller_check = build_seller_count_evaluation(
                actual_value=keepa_result.avg90_new_offer_count,
                minimum_value=common_settings.min_avg90_new_offer_count,
            )
            if not seller_check["passed"]:
                cheap_reason = f"過去90日の新品出品者数平均が基準未満: {seller_check['actual_value']} < {seller_check['minimum_value']}"
    if cheap_reason:
        return _base_result(
            mode=mode, asin=asin, amazon_result=amazon_result, keepa_result=keepa_result,
            listing_status="business_ng", listing_reason=cheap_reason,
            warnings=warnings, missing_master_files=master_data.missing_files,
            master_dir=Path(request.master_dir), store_settings=store_settings, common_settings=common_settings,
        )

    classification_snapshot = None
    if not request.update_existing and (request.forced_company_brand_block or request.forced_word_review_mode):
        classification_snapshot = load_groups(use_database=True)
    if not request.update_existing and request.forced_company_brand_block:
        # These original title/brand/maker fields are also checked verbatim at
        # the final gate. Do not early-block raw descriptions/features here:
        # cleanup may legitimately remove those before payload screening.
        # Uncertain words wait for the complete payload and real Amazon checks.
        company_probe = screen_forced_words({
            "asin":asin,"store_code":request.store_code,"listing_status":"eligible","execution_allowed":True,
            "amazon_result":amazon_result,"keepa_result":keepa_result,
        },master_data.prohibited_words_rakuten,block_company=True,groups=classification_snapshot)
        if company_probe.get("listing_status") == "company_brand_blocked":
            early = _base_result(
                mode=mode,asin=asin,amazon_result=amazon_result,keepa_result=keepa_result,
                listing_status="company_brand_blocked",listing_reason=company_probe["listing_reason"],
                warnings=warnings,missing_master_files=master_data.missing_files,
                master_dir=Path(request.master_dir),store_settings=store_settings,common_settings=common_settings,
            )
            early["forced_word_review"] = company_probe["forced_word_review"]
            return persist_company_brand_exclusion(early, offline=request.offline)

    resolved_fields = resolved_fields_builder(
        amazon_result=amazon_result,
        keepa_result=keepa_result,
        master_data=master_data,
    )
    main_image_url = keepa_result.image_urls[0] if keepa_result and keepa_result.image_urls else None
    image_urls = list(keepa_result.image_urls) if keepa_result else []
    image_source = keepa_result.image_source if keepa_result else "none"

    quasi_drug_evidence: dict[str, object] = {}
    source_text = " ".join((
        str(getattr(amazon_result, "title", "") or ""),
        str(getattr(keepa_result, "title", "") or ""),
        str(getattr(keepa_result, "description", "") or ""),
    ))
    # Keepa's cosmetics hierarchy is often named "ビューティー" / "メイクアップ",
    # not the literal "化粧品".  Use the shared cosmetics classifier so those
    # products also receive the same-JAN compliance check and disclosure block.
    category = "医薬部外品" if "医薬部外品" in source_text else ("化粧品" if is_cosmetics_category(keepa_result.category_tree) else "")
    same_jan_candidate = False
    if category:
        from scripts.listing.quasi_drug_compliance import (
            has_same_jan_rakuten_candidate,
            lookup_japanese_regulated_product_evidence,
        )

        quasi_drug_evidence = lookup_japanese_regulated_product_evidence(
            jan_code=keepa_result.ean,
            manufacturer=keepa_result.manufacturer,
            store_code=store_settings.store_code,
            category=category,
            fetch_product_spec=False,
        ) or {}
        if not quasi_drug_evidence:
            same_jan_candidate = has_same_jan_rakuten_candidate(jan_code=keepa_result.ean)
            if same_jan_candidate:
                warnings.append(
                    f"{category}候補: 楽天同一JAN候補は確認できたが、本文に区分・メーカー・原産国の証跡が揃わないため広告文責は追記しません"
                )
            else:
                warnings.append(f"{category}候補: 楽天同一JAN候補を確認できません" + ("（最新化の出品判定は省略）" if request.update_existing else "、出品不可"))
        else:
            # Exact-JAN Rakuten search captions are factual attribute fallbacks.
            # Keepa remains authoritative whenever it already has a value.
            for evidence_key, field_name, transform in (
                ("brand", "brand", "caption_brand_label"),
                ("series_name", "style", "product_spec_series_name"),
                ("color", "color", "product_spec_color"),
                ("model_number", "model_number", "product_spec_model_number"),
            ):
                value = str(quasi_drug_evidence.get(evidence_key) or "").strip()
                current_value = getattr(resolved_fields.get(field_name), "value", None)
                if not value or value == "-" or str(current_value or "").strip():
                    continue
                resolved_fields[field_name] = ResolvedField(
                    value=value,
                    source="rakuten_same_jan_search",
                    raw_path="Rakuten Ichiba search itemCaption",
                    transform=transform,
                    confidence="high",
                    evidence=f"Rakuten same-JAN search caption confirms {evidence_key}",
                    resolution_action="use_actual",
                )
            resolved_fields["country_of_origin_candidate"] = ResolvedField(
                value="日本",
                source="rakuten_same_jan_search",
                raw_path="IchibaItem.Search.itemCaption",
                transform="same_jan_japanese_quasi_drug_confirmation",
                confidence="high",
                evidence="Rakuten same-JAN listing confirms 日本 origin, product category, and matching manufacturer",
                resolution_action="use_actual",
            )

    evaluation_master = master_data
    if not request.update_existing and (request.forced_company_brand_block or request.forced_word_review_mode):
        _, groups = classification_snapshot
        # Named/review words are controlled exclusively by the new switches,
        # not by the legacy substring check (even when general words aren't
        # bypassed). Never mutate the shared batch master cache.
        evaluation_master = replace(master_data, prohibited_words_rakuten=[
            word for word in master_data.prohibited_words_rakuten
            if groups.get(plain_text(word).strip(), "review") == "ignore"
        ], legacy_spacing_replacements=[
            rule for rule in master_data.legacy_spacing_replacements
            if groups.get(plain_text(str(rule.get("source") or "")).strip(), "review") == "ignore"
        ])
    evaluation = evaluator(
        asin=asin,
        amazon_result=amazon_result,
        keepa_result=keepa_result,
        master_data=evaluation_master,
        store_settings=store_settings,
        management_number=request.management_number.strip() or "",
        resolved_fields=resolved_fields,
        common_settings=common_settings,
        quasi_drug_evidence=quasi_drug_evidence,
        bypass_rules=bypass_rules,
        ignore_cached_company_brand_ng=(request.ignore_cached_company_brand_ng and not request.forced_company_brand_block),
        require_minimum_same_jan_listings=request.require_minimum_same_jan_listings,
        minimum_rakuten_shops=request.minimum_rakuten_shops,
        **({"content_refresh": True} if request.update_existing else {}),
    )

    if evaluation.prohibited_word_exceptions:
        try:
            from scripts.listing.listing_master_db import record_prohibited_word_exceptions

            record_prohibited_word_exceptions(
                asin=asin,
                store_code=store_settings.store_code,
                management_number=request.management_number.strip(),
                exceptions=[dict(item) for item in evaluation.prohibited_word_exceptions],
            )
            evaluation.warnings.append("禁止語の楽天同一JAN例外通過を記録しました")
        except Exception as exc:
            evaluation.warnings.append(f"禁止語例外の記録に失敗しました: {type(exc).__name__}: {exc}")

    # A regulated-category candidate without full disclosure evidence can
    # proceed only when Rakuten search visibly returned an exact-JAN candidate.
    # That exception avoids rejecting Beauty tools whose captions omit the
    # regulated facts, while a missing JAN, API failure, or unrelated search
    # hit remains a strict business NG.
    if (
        not request.update_existing
        and category
        and not quasi_drug_evidence
        and not same_jan_candidate
        and evaluation.listing_status == "eligible"
        and "regulated_evidence" not in bypass_rules
    ):
        evaluation.listing_status = "business_ng"
        evaluation.listing_reason = (
            f"{category}証跡不足: 楽天同一JAN候補を確認できないため出品不可"
        )
        evaluation.warnings.append(
            f"{category}候補は広告文責・メーカー名または販売業者名・原産国・商品区分を確認できないため出品停止です"
        )
    elif not request.update_existing and category and not quasi_drug_evidence and not same_jan_candidate and evaluation.listing_status == "eligible":
        evaluation.forced_bypass_checks.append({"rule": "regulated_evidence", "reason": f"{category}証跡不足"})
        evaluation.warnings.append(f"条件無視で通過: {category}証跡不足（広告文責は追記しません）")

    if evaluation.listing_status != "eligible" or amazon_result is None:
        # Only prohibited-word decisions are durable enough to auto-accumulate.
        # Stock, price, category mapping and acquisition UI conditions can all
        # change, so they intentionally remain retryable rather than becoming
        # a permanent exclusion.
        if evaluation.listing_status == "business_ng" and evaluation.matched_forbidden_words:
            try:
                from scripts.listing.listing_master_db import record_rule_based_past_ng

                record_rule_based_past_ng(
                    asin=asin,
                    store_code=store_settings.store_code,
                    reason=evaluation.listing_reason,
                    matched_rules=[dict(item) for item in evaluation.matched_forbidden_words],
                )
                evaluation.warnings.append("禁止ワード一致を過去NGへ記録しました")
            except Exception as exc:
                # The item is already blocked by the prohibited rule.  Keep the
                # safety decision while surfacing a recording failure instead
                # of changing it into an unrelated system error.
                evaluation.warnings.append(f"過去NGの記録に失敗しました: {type(exc).__name__}: {exc}")
        image_download_plan = image_plan_builder(
            asin=asin,
            image_base_name=request.management_number.strip() or asin,
            image_urls=image_urls,
            image_source=image_source,
            listing_status=evaluation.listing_status,
            max_images=store_settings.listing_image_limit,
        )
        return _base_result(
            mode=mode,
            asin=asin,
            amazon_result=amazon_result,
            keepa_result=keepa_result,
            listing_status=evaluation.listing_status,
            listing_reason=evaluation.listing_reason,
            warnings=warnings + list(evaluation.warnings),
            missing_master_files=master_data.missing_files,
            master_dir=Path(request.master_dir),
            store_settings=store_settings,
            common_settings=common_settings,
            matched_master_rules=evaluation.matched_master_rules,
            resolved_fields=resolved_fields,
            resolved_attributes=evaluation.resolved_attributes,
            seller_count_evaluation=evaluation.seller_count_evaluation,
            allowed_phrase_matches=evaluation.allowed_phrase_matches,
            matched_forbidden_words=evaluation.matched_forbidden_words,
            prohibited_word_exceptions=evaluation.prohibited_word_exceptions,
            required_separate_checks=evaluation.required_separate_checks,
            matched_separate_check_phrases=evaluation.matched_separate_check_phrases,
            legacy_spacing_reviews=evaluation.legacy_spacing_reviews,
            main_image_url=main_image_url,
            image_urls=image_urls,
            image_source=image_source,
            image_download_plan=image_download_plan,
            image_candidates=evaluation.image_candidates,
            representative_color_mapping=_build_representative_color_mapping(evaluation.resolved_attributes, None),
            provisional_genre_candidate=evaluation.provisional_genre_candidate,
            compliance_evidence=evaluation.compliance_evidence,
            forced_bypass_checks=evaluation.forced_bypass_checks,
            force_bypass_rules=request.bypass_rules,
        )

    requested_management_number = request.management_number.strip()
    management_bundle = (
        build_management_number_bundle_from_selected(requested_management_number)
        if requested_management_number
        else management_number_builder(store_settings.management_suffix)
    )
    management_number = requested_management_number or management_bundle.selected
    image_download_plan = image_plan_builder(
        asin=asin,
        image_base_name=management_number,
        image_urls=image_urls,
        image_source=image_source,
        listing_status=evaluation.listing_status,
        max_images=store_settings.listing_image_limit,
    )

    price_options = {}
    if request.update_existing and not request.replace_source_asin:
        try:
            existing_price = int(existing_listing.get("current_price"))
        except (TypeError, ValueError):
            raise RuntimeError("既出品の販売価格が未取得のため最新化できません") from None
        if existing_price <= 0:
            raise RuntimeError("既出品の販売価格が不正なため最新化できません")
        price_options["preserved_standard_price"] = existing_price

    item_payload = item_payload_builder(
        management_number=management_number,
        evaluation=evaluation,
        store_settings=store_settings,
        amazon_price=int(amazon_result.amazon_price or 0),
        amazon_point=0,
        **price_options,
    )
    inventory_payload = inventory_payload_builder(
        management_number=management_number,
        quantity=int(amazon_result.available_qty or 0),
        store_settings=store_settings,
    )
    if existing_listing and request.update_existing and not request.replace_source_asin:
        existing_stock = existing_listing.get("current_stock")
        try:
            existing_stock_int = int(existing_stock) if existing_stock is not None else 0
        except (TypeError, ValueError):
            existing_stock_int = 0
        inventory_payload = inventory_payload_builder(
            management_number=management_number,
            quantity=max(existing_stock_int, 0),
            store_settings=store_settings,
        )
    representative_color_mapping = _build_representative_color_mapping(evaluation.resolved_attributes, item_payload)

    prepared = _base_result(
        mode=mode,
        asin=asin,
        amazon_result=amazon_result,
        keepa_result=keepa_result,
        listing_status=evaluation.listing_status,
        listing_reason=evaluation.listing_reason,
        warnings=warnings + list(evaluation.warnings),
        missing_master_files=master_data.missing_files,
        master_dir=Path(request.master_dir),
        store_settings=store_settings,
        common_settings=common_settings,
        matched_master_rules=evaluation.matched_master_rules,
        management_number=management_number,
        management_number_candidates=management_bundle,
        resolved_fields=resolved_fields,
        resolved_attributes=evaluation.resolved_attributes,
        seller_count_evaluation=evaluation.seller_count_evaluation,
        allowed_phrase_matches=evaluation.allowed_phrase_matches,
        matched_forbidden_words=evaluation.matched_forbidden_words,
        prohibited_word_exceptions=evaluation.prohibited_word_exceptions,
        required_separate_checks=evaluation.required_separate_checks,
        matched_separate_check_phrases=evaluation.matched_separate_check_phrases,
        legacy_spacing_reviews=evaluation.legacy_spacing_reviews,
        main_image_url=main_image_url,
        image_urls=image_urls,
        image_source=image_source,
        image_download_plan=image_download_plan,
        item_payload=item_payload,
        inventory_payload=inventory_payload,
        image_candidates=evaluation.image_candidates,
        representative_color_mapping=representative_color_mapping,
        provisional_genre_candidate=evaluation.provisional_genre_candidate,
        compliance_evidence=evaluation.compliance_evidence,
        forced_bypass_checks=evaluation.forced_bypass_checks,
        force_bypass_rules=request.bypass_rules,
    )
    if request.update_existing:
        prepared["content_refresh"] = True
        if request.replace_source_asin:
            prepared["replace_source_asin"] = request.replace_source_asin
            prepared["listing_reason"] = "ASIN入れ替え準備完了（新ASINの価格・在庫・配送条件を確認）"
            prepared["warnings"].append("専用の入れ替え処理のみで実行してください。通常の最新化では実行できません")
            return prepared
        prepared["listing_reason"] = "最新化可能（出品判定は省略・ASIN一致確認済み）"
        prepared["warnings"].append("最新化: 出品可否判定を省略し、文言変換・ASIN一致確認を実施。価格・在庫は変更しません")
        for check in prepared["review_checklist"]:
            if check["key"] in {"amazon_price", "available_qty", "jan_ean", "seller_count_actual", "seller_count_threshold", "amazon_business_ng"}:
                check.update(status="not_checked", note="最新化では出品条件として判定しません")
        return prepared
    screened = screen_forced_words(
        prepared, master_data.prohibited_words_rakuten,
        block_company=request.forced_company_brand_block,
        review_uncertain=request.forced_word_review_mode,
        approved_token=request.approved_forced_word_review_token,
        groups=classification_snapshot if request.forced_company_brand_block or request.forced_word_review_mode else None,
    )
    return persist_company_brand_exclusion(screened, offline=request.offline)


def precheck_keepa_before_amazon(
    request: PrepareListingRequest,
    *,
    keepa_fetcher: Callable[[str], KeepaProductData] = fetch_keepa_precheck_result_sync,
    prepare_kwargs: dict[str, object] | None = None,
) -> tuple[dict[str, object] | None, KeepaProductData | None]:
    """Run local and Keepa-only exclusions before opening an Amazon page.

    The normal evaluator requires a valid Amazon result before it evaluates the
    Keepa-derived category, policy, and seller-count rules.  This helper uses a
    deliberately passing placeholder only for that *precheck*.  It never
    treats the placeholder as a real Amazon result: an eligible or reviewable
    Keepa result proceeds to the actual Amazon page, where price, stock, and
    gift availability are still confirmed.

    Only clear business NGs and unrecoverable Keepa failures stop before the
    page.  Incomplete attributes and unknown categories still open Amazon,
    because the current Amazon title can supply evidence for those cases.
    """
    asin = request.asin.strip().upper()
    if request.update_existing:
        # Fetch actual content only; no fabricated Amazon placeholder or
        # seller/word/marketplace eligibility checks on the refresh path.
        try:
            keepa = _resolve_keepa_result(request, asin, keepa_fetcher, [])
            error = _classify_keepa_result_value(keepa)
            if keepa is None:
                error = ("missing_required_data", "Keepa結果がありません")
            elif isinstance(keepa, KeepaProductData) and keepa.asin.strip().upper() != asin:
                error = ("business_ng", "ASIN不一致: Keepaの商品ASINが異なります")
        except Exception as exc:
            keepa = None
            error = _classify_keepa_fetch_exception(exc)
        if error:
            status, reason = error
            return {"asin": asin, "store_code": request.store_code, "listing_status": status,
                    "listing_reason": reason, "blocking_reasons": [reason], "execution_allowed": False,
                    "amazon_result": None, "keepa_result": None}, None
        return None, keepa
    placeholder_amazon = AmazonCheckResult(
        requested_asin=asin,
        page_asin=asin,
        title="",
        amazon_price=1,
        available_qty=1,
        gift_available=True,
        shipping_status="Keepa precheck only; Amazon confirmation pending",
    )
    options = dict(prepare_kwargs or {})
    options["amazon_fetcher"] = lambda _asin, _timeout: placeholder_amazon
    options["keepa_fetcher"] = keepa_fetcher
    # The forced-listing JAN threshold is an external marketplace request.
    # Check it once after the real Amazon page has passed, not once here and
    # once again in the final preparation stage.
    precheck_request = replace(request, require_minimum_same_jan_listings=False)
    precheck = prepare_listing(precheck_request, **options)
    keepa_value = precheck.get("keepa_result")
    keepa_result = keepa_value if isinstance(keepa_value, KeepaProductData) else None
    status = str(precheck.get("listing_status") or "")
    should_skip_amazon = status in {"business_ng", "company_brand_blocked"} or keepa_result is None
    if not should_skip_amazon:
        return None, keepa_result

    # Do not expose the pass-through placeholder as an observed Amazon price
    # or stock quantity in the batch result.
    precheck["amazon_result"] = None
    precheck["item_payload"] = None
    precheck["inventory_payload"] = None
    precheck["warnings"] = list(precheck.get("warnings") or []) + [
        "Amazon page skipped after local/Keepa precheck"
    ]
    precheck["keepa_precheck"] = {
        "checked_before_amazon": True,
        "amazon_page_skipped": True,
        "reason": str(precheck.get("listing_reason") or status),
    }
    return precheck, keepa_result
