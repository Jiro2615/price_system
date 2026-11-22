from __future__ import annotations

from dataclasses import dataclass

from scripts.listing.attribute_policy import resolve_required_attributes
from scripts.listing.book_format import digital_book_reason, prepend_book_format
from scripts.listing.game_delivery_policy import game_delivery_block
from scripts.listing.amazon_category_policy import BYPASS_RULE, category_exclusion_result, can_bypass_category
from scripts.listing.attribute_resolver import build_resolved_fields
from scripts.listing.common_settings import build_seller_count_evaluation, load_listing_common_settings
from scripts.listing.compliance_text import validate_advertiser_name
from scripts.listing.content_refresh_policy import content_identity_error
from scripts.listing.models import AmazonCheckResult, EvaluationResult, KeepaProductData, ListingCommonSettings, MasterData, MatchedRule, ResolvedField, StoreSettings
from scripts.listing.prohibited_word_masking import detect_legacy_spacing_reviews
from scripts.listing.listing_text_policy import analyze_listing_text_policy
from scripts.listing.provisional_genre import suggest_provisional_genre
from scripts.listing.rakuten_marketplace_policy import (
    MIN_SAME_JAN_LISTINGS_FOR_PROHIBITED_WORD_EXCEPTION,
    has_sensitive_forbidden_word,
    is_cosmetics_category,
    rakuten_marketplace_evidence,
    rakuten_listing_count_for_jan,
)


# These are not generally permitted words.  They can only be used when the
# same JAN has been confirmed as a Japanese quasi-drug and the mandatory
# disclosure block is appended below.
QUASI_DRUG_CONDITIONALLY_ALLOWED_WORDS = {
    "医薬", "医薬部外品", "部外品", "薬用", "ニキビケア", "ニキビ ケア",
    "美白", "殺菌", "消炎", "予防", "防ぐ", "効果", "効能",
}
COSMETICS_CONDITIONALLY_ALLOWED_WORDS = {"化粧品"}
# Amazon のカテゴリツリー先頭（大分類）に対して、採用を許す楽天の
# 大分類と、固定マッピングが別大分類を指した際の安全な退避先を定義する。
# ``None`` のものは、別大分類への誤出品は止めるが、属性が大きく異なる
# ため一律の「その他」へは落とさない。
AMAZON_ROOT_RAKUTEN_GENRE_POLICY: dict[str, tuple[tuple[str, ...], str | None]] = {
    "本": (("本・雑誌・コミック",), "本・雑誌・コミック"),
    "洋書": (("本・雑誌・コミック",), "本・雑誌・コミック"),
    "Kindle本": (("本・雑誌・コミック",), "本・雑誌・コミック"),
    "ビューティー": (("美容・コスメ・香水",), "美容・コスメ・香水"),
    "食品・飲料・お酒": (("食品", "水・ソフトドリンク", "スイーツ・お菓子", "ビール・洋酒"), "食品"),
    "ホーム＆キッチン": (("キッチン用品・食器・調理器具", "インテリア・寝具・収納", "日用品雑貨・文房具・手芸"), "キッチン用品・食器・調理器具"),
    "パソコン・周辺機器": (("パソコン・周辺機器",), "パソコン・周辺機器"),
    "スポーツ＆アウトドア": (("スポーツ・アウトドア",), "スポーツ・アウトドア"),
    "ペット用品": (("ペット・ペットグッズ",), "ペット・ペットグッズ"),
    "DIY・工具・ガーデン": (("花・ガーデン・DIY",), "花・ガーデン・DIY"),
    "カー＆バイク用品": (("車用品・バイク用品", "車・バイク"), "車用品・バイク用品"),
    "文房具・オフィス用品": (("日用品雑貨・文房具・手芸",), "日用品雑貨・文房具・手芸"),
    "楽器・音響機器": (("楽器・音響機器",), "楽器・音響機器"),
    "CD・DVD": (("CD・DVD",), "CD・DVD"),
    "ゲーム": (("テレビゲーム",), "テレビゲーム"),
    "ドラッグストア": (("ダイエット・健康", "医薬品・コンタクト・介護", "美容・コスメ・香水"), "ダイエット・健康"),
    "家電＆カメラ": (("家電", "TV・オーディオ・カメラ", "パソコン・周辺機器", "スマートフォン・タブレット"), "TV・オーディオ・カメラ"),
    "おもちゃ": (("おもちゃ", "ホビー"), "おもちゃ"),
    "ホビー": (("ホビー", "おもちゃ"), "ホビー"),
    "ファッション": (("レディースファッション", "メンズファッション", "キッズ・ベビー・マタニティ", "インナー・下着・ナイトウェア", "バッグ・小物・ブランド雑貨", "靴", "ジュエリー・アクセサリー", "腕時計"), "レディースファッション"),
    "服＆ファッション小物": (("レディースファッション", "メンズファッション", "キッズ・ベビー・マタニティ", "インナー・下着・ナイトウェア", "バッグ・小物・ブランド雑貨", "靴"), "レディースファッション"),
    "シューズ＆バッグ": (("靴", "バッグ・小物・ブランド雑貨"), "バッグ・小物・ブランド雑貨"),
    "ベビー＆マタニティ": (("キッズ・ベビー・マタニティ",), "キッズ・ベビー・マタニティ"),
    "ジュエリー": (("ジュエリー・アクセサリー",), "ジュエリー・アクセサリー"),
    "腕時計": (("腕時計",), "腕時計"),
}


@dataclass(frozen=True)
class RootGenreResolution:
    genre_id: int | None
    amazon_root: str
    fallback_root: str | None = None
    mismatch_blocked: bool = False


def _amazon_category_names(keepa_result: KeepaProductData | None) -> list[str]:
    if keepa_result is None:
        return []
    return [
        str(node.get("name") or "").strip()
        for node in keepa_result.category_tree
        if isinstance(node, dict) and str(node.get("name") or "").strip()
    ]


def _amazon_root_name(keepa_result: KeepaProductData | None) -> str:
    names = _amazon_category_names(keepa_result)
    return names[0] if names else ""


def _rakuten_genre_root(genre_id: int | None, master_data: MasterData) -> str:
    if genre_id is None:
        return ""
    return str(master_data.genre_paths.get(int(genre_id)) or "").split(">", 1)[0].strip()


def _generic_rakuten_genre_id(rakuten_root: str, master_data: MasterData) -> int | None:
    generic_path = f"{rakuten_root}>その他"
    for genre_id, genre_path in master_data.genre_paths.items():
        if str(genre_path or "") == generic_path:
            return int(genre_id)
    return None


def _fashion_fallback_root(amazon_root: str, keepa_result: KeepaProductData) -> str | None:
    """Select the least-surprising fashion root from Keepa's category path.

    Rakuten has no gender-neutral fashion root.  Keep a category-specific
    fallback when Amazon exposes it; the policy's configured value remains
    the final default for paths that provide no such signal.
    """
    if amazon_root not in {"ファッション", "服＆ファッション小物", "シューズ＆バッグ"}:
        return None
    category_path = " ".join(_amazon_category_names(keepa_result))
    matches = (
        (("腕時計", "ウォッチ"), "腕時計"),
        (("シューズ", "靴", "ブーツ", "サンダル"), "靴"),
        (("バッグ", "財布", "リュック", "ポーチ"), "バッグ・小物・ブランド雑貨"),
        (("インナー", "下着", "ナイトウェア", "ルームウェア"), "インナー・下着・ナイトウェア"),
        (("キッズ", "ベビー", "ガールズ", "ボーイズ", "子供"), "キッズ・ベビー・マタニティ"),
        (("メンズ", "男性"), "メンズファッション"),
        (("レディース", "女性"), "レディースファッション"),
    )
    for markers, rakuten_root in matches:
        if any(marker in category_path for marker in markers):
            return rakuten_root
    return None


def _root_safe_genre_id(
    genre_id: int | None,
    keepa_result: KeepaProductData,
    master_data: MasterData,
) -> RootGenreResolution | None:
    """Keep an Amazon root from being listed in an unrelated Rakuten root.

    A known Amazon root always keeps an already-compatible category mapping.
    When its legacy mapping is missing or points to another Rakuten root, use
    only that root's explicit ``>その他`` fallback.  Where such a generic
    choice would be too broad (for example fashion), block before an RMS API
    call rather than letting token matching choose an unrelated genre.
    """
    amazon_root = _amazon_root_name(keepa_result)
    policy = AMAZON_ROOT_RAKUTEN_GENRE_POLICY.get(amazon_root)
    if policy is None:
        return None

    allowed_roots, fallback_root = policy
    if _rakuten_genre_root(genre_id, master_data) in allowed_roots:
        return RootGenreResolution(genre_id=genre_id, amazon_root=amazon_root)

    fallback_root = _fashion_fallback_root(amazon_root, keepa_result) or fallback_root
    if fallback_root:
        fallback_genre_id = _generic_rakuten_genre_id(fallback_root, master_data)
        if fallback_genre_id is not None:
            return RootGenreResolution(
                genre_id=fallback_genre_id,
                amazon_root=amazon_root,
                fallback_root=fallback_root,
            )

    return RootGenreResolution(
        genre_id=None,
        amazon_root=amazon_root,
        fallback_root=fallback_root,
        mismatch_blocked=True,
    )


def same_jan_prohibited_word_exception(
    *,
    matched_words: list[dict[str, object]],
    keepa_result: KeepaProductData,
    warnings: list[str],
) -> dict[str, object] | None:
    """Return the audit payload when a non-sensitive word is market-exempt.

    The exception is deliberately exact-JAN only.  It does not apply to
    efficacy/medical-sensitive terms, even when the item is widely listed.
    """
    if not matched_words:
        return None
    if any(item.get("rule_kind") in {"advertising_expression", "brand", "whole_word"} for item in matched_words):
        return None
    jan_code = str(keepa_result.ean or "").strip()
    cosmetics_category = is_cosmetics_category(keepa_result.category_tree)
    same_jan_listing_count = rakuten_listing_count_for_jan(jan_code)
    if same_jan_listing_count is None:
        warnings.append("Rakuten same-JAN listing count: unavailable")
        return None
    warnings.append(f"Rakuten same-JAN listing count: {same_jan_listing_count}")
    if has_sensitive_forbidden_word(matched_words, cosmetics_category=cosmetics_category):
        return None
    if same_jan_listing_count < MIN_SAME_JAN_LISTINGS_FOR_PROHIBITED_WORD_EXCEPTION:
        return None

    words = list(dict.fromkeys(str(item.get("word") or "").strip() for item in matched_words))
    words = [word for word in words if word]
    message = (
        "禁止語一致だが楽天同一JAN "
        f"{same_jan_listing_count}件のため例外通過: {', '.join(words)}"
    )
    warnings.append(message)
    return {
        "type": "same_jan_marketplace",
        "message": message,
        "matched_words": words,
        "jan_code": jan_code,
        "same_jan_listing_count": int(same_jan_listing_count),
        "minimum_listing_count": MIN_SAME_JAN_LISTINGS_FOR_PROHIBITED_WORD_EXCEPTION,
    }


def apply_cleanup_replacements(text: str, replacements: list[tuple[str, str]]) -> tuple[str, list[MatchedRule]]:
    result = text
    matched: list[MatchedRule] = []
    for source, target in replacements:
        if source and source in result:
            result = result.replace(source, target)
            matched.append(MatchedRule("replacement", source, f"{source} -> {target}"))
    return result, matched


def build_image_candidates(
    images_csv: str,
    management_number: str,
    *,
    image_urls: list[str] | None = None,
) -> list[dict[str, str]]:
    candidates: list[dict[str, str]] = []
    raw_tokens = image_urls if image_urls else (images_csv or "").split(",")
    for index, token in enumerate(raw_tokens, start=1):
        value = token.strip()
        if not value:
            continue
        if value.startswith(("http://", "https://")):
            source = value
        elif "." in value:
            source = f"https://m.media-amazon.com/images/I/{value}"
        else:
            source = f"https://m.media-amazon.com/images/I/{value}.jpg"
        candidates.append(
            {
                "source": source,
                "target": f"/{management_number}_{index}.jpg",
            }
        )
    return candidates


def _coalesce_title(amazon_result: AmazonCheckResult | None, keepa_result: KeepaProductData | None) -> str:
    if amazon_result and amazon_result.title:
        return amazon_result.title.strip()
    if keepa_result and keepa_result.title:
        return keepa_result.title.strip()
    return ""


def _build_descriptions(title: str, keepa_result: KeepaProductData | None) -> tuple[str, str]:
    if keepa_result is None:
        return "", ""

    intro_parts: list[str] = []
    if keepa_result.size:
        intro_parts.append(f"\u30b5\u30a4\u30ba: {keepa_result.size}")
    if title or keepa_result.title:
        intro_parts.append(f"\u5546\u54c1\u540d: {title or keepa_result.title}")

    feature_lines = [item for item in keepa_result.features if item]
    description = keepa_result.description.strip()

    body_parts = ["<br />".join(intro_parts)] if intro_parts else []
    if feature_lines:
        body_parts.append("<br />".join(feature_lines[:10]))
    if description:
        body_parts.append(description)
    final_text = "<br />".join(part for part in body_parts if part)
    return final_text, final_text


def build_regulated_product_disclosure(evidence: dict[str, object]) -> str:
    """Build the mandatory factual disclosure without any other shop's copy."""
    validate_advertiser_name(evidence.get("advertiser_name"))
    lines = [
        f"広告文責: {evidence['advertiser_name']}",
        f"電話番号: {evidence['advertiser_phone']}",
        f"メーカー名または販売業者名: {evidence['manufacturer']}",
        "原産国: 日本",
        f"商品区分: {evidence['product_category']}",
    ]
    return "<br />".join(lines)


def append_regulated_product_disclosure(description: str, evidence: dict[str, object]) -> str:
    """Append the disclosure once, preserving the existing product description."""
    disclosure = build_regulated_product_disclosure(evidence)
    text = str(description or "").strip()
    if not text:
        return disclosure
    if disclosure in text:
        return text
    return f"{text}<br /><br />{disclosure}"


def _build_quasi_drug_descriptions(title: str, keepa_result: KeepaProductData, evidence: dict[str, object]) -> tuple[str, str]:
    """Keep product facts, then append only the mandatory disclosure."""
    base_pc, base_sp = _build_descriptions(title, keepa_result)
    if not base_pc:
        base_pc = f"商品名: {title}"
    if not base_sp:
        base_sp = f"商品名: {title}"
    return (
        append_regulated_product_disclosure(base_pc, evidence),
        append_regulated_product_disclosure(base_sp, evidence),
    )


def _is_quasi_drug_allowed_match(item: dict[str, object], evidence: dict[str, object]) -> bool:
    if item.get("rule_kind") == "advertising_expression":
        return False
    if not evidence:
        return False
    allowed = QUASI_DRUG_CONDITIONALLY_ALLOWED_WORDS if evidence.get("product_category") == "医薬部外品" else COSMETICS_CONDITIONALLY_ALLOWED_WORDS
    return str(item.get("word") or "") in allowed


def evaluate_listing(
    *,
    asin: str,
    amazon_result: AmazonCheckResult | None,
    keepa_result: KeepaProductData | None,
    master_data: MasterData,
    store_settings: StoreSettings,
    management_number: str,
    resolved_fields: dict[str, object] | None = None,
    common_settings: ListingCommonSettings | None = None,
    quasi_drug_evidence: dict[str, object] | None = None,
    bypass_rules: set[str] | frozenset[str] | None = None,
    require_minimum_same_jan_listings: bool = False,
    minimum_rakuten_shops: int = MIN_SAME_JAN_LISTINGS_FOR_PROHIBITED_WORD_EXCEPTION,
    content_refresh: bool = False,
    ignore_cached_company_brand_ng: bool = False,
) -> EvaluationResult:
    if isinstance(minimum_rakuten_shops, bool) or not isinstance(minimum_rakuten_shops, int) or not 1 <= minimum_rakuten_shops <= 30:
        raise ValueError("minimum_rakuten_shops must be an integer between 1 and 30")
    asin = asin.strip().upper()
    bypass_rules = set(bypass_rules or ())
    matched_rules: list[MatchedRule] = []
    warnings: list[str] = []
    allowed_phrase_matches: list[dict[str, object]] = []
    matched_forbidden_words: list[dict[str, object]] = []
    required_separate_checks: list[str] = []
    matched_separate_check_phrases: list[dict[str, object]] = []
    prohibited_word_exceptions: list[dict[str, object]] = []
    legacy_spacing_reviews: list[dict[str, object]] = []
    forced_bypass_checks: list[dict[str, object]] = []

    delivery_block = None if content_refresh else game_delivery_block(keepa_result, getattr(amazon_result, "title", ""))
    if delivery_block:
        return EvaluationResult(delivery_block["listing_status"], delivery_block["listing_reason"], matched_rules, warnings)
    category_block = None if content_refresh else category_exclusion_result(keepa_result, master_data.amazon_category_exclusions)
    if category_block and not can_bypass_category(category_block, bypass_rules):
        return EvaluationResult(category_block['listing_status'], category_block['listing_reason'],
                                [MatchedRule('amazon_category', str(key), category_block['listing_reason'])
                                 for key in category_block['matched_category_ids']], warnings)

    # Digital editions are never eligible for new listings, including forced runs.
    if keepa_result is not None and not content_refresh:
        digital_reason = digital_book_reason(keepa_result)
        if digital_reason:
            return EvaluationResult("business_ng", digital_reason, matched_rules, warnings)

    def record_bypass(rule: str, reason: str) -> None:
        forced_bypass_checks.append({"rule": rule, "reason": reason})
        warnings.append(f"条件無視で通過: {reason}")

    if can_bypass_category(category_block, bypass_rules):
        record_bypass(BYPASS_RULE, category_block['listing_reason'])

    if master_data.missing_files:
        warnings.append("missing master files: " + ", ".join(master_data.missing_files))

    if not content_refresh and asin in master_data.company_brand_ng:
        reason = master_data.company_brand_ng[asin]
        if not ignore_cached_company_brand_ng:
            return EvaluationResult("company_brand_blocked", f"蓄積済みの禁止会社・ブランドNG: {reason}",
                                    [MatchedRule("company_brand_ng", asin, reason)], warnings)
        record_bypass('company_brand_ng', f'会社・ブランド除外OFFのため蓄積済みNGを適用しません: {reason}')

    if not content_refresh and asin in master_data.kako_ng:
        matched_rules.append(MatchedRule("kakoNG", asin, master_data.kako_ng[asin]))
        if "past_ng" not in bypass_rules:
            return EvaluationResult(
                "business_ng",
                f"\u904e\u53bbNG: {master_data.kako_ng[asin]}",
                matched_rules,
                warnings,
                allowed_phrase_matches=allowed_phrase_matches,
                matched_forbidden_words=matched_forbidden_words,
                legacy_spacing_reviews=legacy_spacing_reviews,
            )
        record_bypass("past_ng", f"過去NG: {master_data.kako_ng[asin]}")

    if not content_refresh and asin in master_data.blacklist:
        matched_rules.append(MatchedRule("blacklist", asin, "ASIN matched blacklist"))
        if "blacklist" not in bypass_rules:
            return EvaluationResult(
                "business_ng",
                "\u30d6\u30e9\u30c3\u30af\u30ea\u30b9\u30c8",
                matched_rules,
                warnings,
                allowed_phrase_matches=allowed_phrase_matches,
                matched_forbidden_words=matched_forbidden_words,
                legacy_spacing_reviews=legacy_spacing_reviews,
            )
        record_bypass("blacklist", "ブラックリスト")

    if amazon_result is None:
        return EvaluationResult(
            "missing_required_data",
            "Amazon\u78ba\u8a8d\u7d50\u679c\u304c\u3042\u308a\u307e\u305b\u3093",
            matched_rules,
            warnings,
            allowed_phrase_matches=allowed_phrase_matches,
            matched_forbidden_words=matched_forbidden_words,
            legacy_spacing_reviews=legacy_spacing_reviews,
        )

    if amazon_result.system_error:
        return EvaluationResult(
            "system_error",
            amazon_result.ng_reason or "Amazon\u78ba\u8a8d\u3067\u30b7\u30b9\u30c6\u30e0\u30a8\u30e9\u30fc",
            matched_rules,
            warnings,
            allowed_phrase_matches=allowed_phrase_matches,
            matched_forbidden_words=matched_forbidden_words,
            legacy_spacing_reviews=legacy_spacing_reviews,
        )

    if content_refresh:
        identity_error = content_identity_error(asin, amazon_result)
        if identity_error:
            return EvaluationResult("business_ng", identity_error, matched_rules, warnings)

    if amazon_result.business_ng and not content_refresh:
        return EvaluationResult(
            "business_ng",
            amazon_result.ng_reason or "Amazon\u78ba\u8a8d\u3067NG",
            matched_rules,
            warnings,
            allowed_phrase_matches=allowed_phrase_matches,
            matched_forbidden_words=matched_forbidden_words,
            legacy_spacing_reviews=legacy_spacing_reviews,
        )

    if amazon_result.page_asin and amazon_result.page_asin != asin:
        return EvaluationResult(
            "business_ng",
            "ASIN\u4e0d\u4e00\u81f4",
            matched_rules,
            warnings,
            allowed_phrase_matches=allowed_phrase_matches,
            matched_forbidden_words=matched_forbidden_words,
            legacy_spacing_reviews=legacy_spacing_reviews,
        )

    if not content_refresh and (amazon_result.amazon_price is None or amazon_result.amazon_price <= 0):
        return EvaluationResult(
            "business_ng",
            "Amazon\u4fa1\u683c\u304c\u53d6\u5f97\u3067\u304d\u307e\u305b\u3093",
            matched_rules,
            warnings,
            allowed_phrase_matches=allowed_phrase_matches,
            matched_forbidden_words=matched_forbidden_words,
            legacy_spacing_reviews=legacy_spacing_reviews,
        )

    if not content_refresh and (amazon_result.available_qty is None or amazon_result.available_qty <= 0):
        return EvaluationResult(
            "business_ng",
            "Amazon\u5728\u5eab\u304c\u3042\u308a\u307e\u305b\u3093",
            matched_rules,
            warnings,
            allowed_phrase_matches=allowed_phrase_matches,
            matched_forbidden_words=matched_forbidden_words,
            legacy_spacing_reviews=legacy_spacing_reviews,
        )

    if not content_refresh and amazon_result.gift_available is not True:
        return EvaluationResult(
            "business_ng",
            "Amazon\u30ae\u30d5\u30c8\u8a2d\u5b9a\u304c\u7121\u52b9\u3067\u3059",
            matched_rules,
            warnings,
            allowed_phrase_matches=allowed_phrase_matches,
            matched_forbidden_words=matched_forbidden_words,
            legacy_spacing_reviews=legacy_spacing_reviews,
        )

    if keepa_result is None:
        return EvaluationResult(
            "missing_required_data",
            "Keepa\u7d50\u679c\u304c\u3042\u308a\u307e\u305b\u3093",
            matched_rules,
            warnings,
            allowed_phrase_matches=allowed_phrase_matches,
            matched_forbidden_words=matched_forbidden_words,
            legacy_spacing_reviews=legacy_spacing_reviews,
        )

    if content_refresh and str(keepa_result.asin or "").strip().upper() != asin:
        return EvaluationResult("business_ng", "ASIN不一致: Keepaの商品ASINが異なります", matched_rules, warnings)

    if keepa_result.is_adult and not content_refresh:
        return EvaluationResult(
            "business_ng",
            "Keepa isAdult=true",
            matched_rules,
            warnings,
            allowed_phrase_matches=allowed_phrase_matches,
            matched_forbidden_words=matched_forbidden_words,
            legacy_spacing_reviews=legacy_spacing_reviews,
        )

    quasi_drug_evidence = dict(quasi_drug_evidence or {})
    title_original = _coalesce_title(amazon_result, keepa_result)
    description_pc_original, description_sp_original = _build_descriptions(title_original, keepa_result)

    title, replacement_hits = apply_cleanup_replacements(title_original, master_data.cleanup_replacements)
    description_pc, replacement_hits_pc = apply_cleanup_replacements(description_pc_original, master_data.cleanup_replacements)
    description_sp, replacement_hits_sp = apply_cleanup_replacements(description_sp_original, master_data.cleanup_replacements)
    description_pc = prepend_book_format(description_pc, keepa_result)
    description_sp = prepend_book_format(description_sp, keepa_result)
    matched_rules.extend(replacement_hits)
    matched_rules.extend(replacement_hits_pc)
    matched_rules.extend(replacement_hits_sp)
    if quasi_drug_evidence:
        # The mandatory disclosure labels are compliance text, not product copy.
        # Do not let legacy product-word cleanup rules alter them.
        description_pc, description_sp = _build_quasi_drug_descriptions(title, keepa_result, quasi_drug_evidence)

    # Refresh shares all text transformations, but never runs new-listing
    # word screening (including same-JAN exceptions or separate reviews).
    text_policy = analyze_listing_text_policy if not content_refresh else lambda *args, **kwargs: {
        "allowed_phrase_matches": [], "matched_forbidden_words": [],
        "required_separate_checks": [], "matched_separate_check_phrases": [],
    }
    prohibited_analysis = text_policy(
        {
            "title": title,
            "description_pc": description_pc,
            "description_sp": description_sp,
        },
        list(dict.fromkeys(list(master_data.prohibited_words_rakuten) + list(master_data.prohibited_words_other))),
        master_data.allowed_phrase_rules,
        brand=keepa_result.brand or "",
        separate_check_rules=master_data.allowed_phrase_separate_checks,
        mode=store_settings.listing_text_policy_mode,
    )
    allowed_phrase_matches.extend(prohibited_analysis["allowed_phrase_matches"])
    matched_forbidden_words.extend(prohibited_analysis["matched_forbidden_words"])
    if quasi_drug_evidence:
        matched_forbidden_words = [
            item for item in matched_forbidden_words
            if not _is_quasi_drug_allowed_match(item, quasi_drug_evidence)
        ]
    for check in prohibited_analysis["required_separate_checks"]:
        if check not in required_separate_checks:
            required_separate_checks.append(check)
    matched_separate_check_phrases.extend(prohibited_analysis["matched_separate_check_phrases"])
    if matched_forbidden_words:
        exception = None if "prohibited_words" in bypass_rules else same_jan_prohibited_word_exception(
            matched_words=matched_forbidden_words,
            keepa_result=keepa_result,
            warnings=warnings,
        )
        if exception:
            prohibited_word_exceptions.append(exception)
            matched_forbidden_words = []
        elif "prohibited_words" not in bypass_rules:
            word = str(matched_forbidden_words[0]["word"])
            matched_rules.append(MatchedRule("kinsiword", word, f"prohibited word matched: {word}"))
            return EvaluationResult(
                "business_ng",
                f"prohibited word matched: {word}",
                matched_rules,
                warnings,
                title=title,
                description_pc=description_pc,
                description_sp=description_sp,
                allowed_phrase_matches=allowed_phrase_matches,
                matched_forbidden_words=matched_forbidden_words,
                prohibited_word_exceptions=prohibited_word_exceptions,
                required_separate_checks=required_separate_checks,
                matched_separate_check_phrases=matched_separate_check_phrases,
                legacy_spacing_reviews=legacy_spacing_reviews,
                compliance_evidence=quasi_drug_evidence,
            )
        else:
            words = ", ".join(
                str(item.get("word") or "").strip()
                for item in matched_forbidden_words
                if str(item.get("word") or "").strip()
            )
            record_bypass("prohibited_words", f"禁止語: {words or '一致あり'}")
            matched_forbidden_words = []

    if keepa_result.category_id is None:
        return EvaluationResult(
            "unknown_category",
            "Keepa category id \u304c\u3042\u308a\u307e\u305b\u3093",
            matched_rules,
            warnings,
            title=title,
            description_pc=description_pc,
            description_sp=description_sp,
            allowed_phrase_matches=allowed_phrase_matches,
            matched_forbidden_words=matched_forbidden_words,
            prohibited_word_exceptions=prohibited_word_exceptions,
            required_separate_checks=required_separate_checks,
            matched_separate_check_phrases=matched_separate_check_phrases,
            legacy_spacing_reviews=legacy_spacing_reviews,
        )

    genre_id = master_data.category_map.get(int(keepa_result.category_id))
    provisional_genre_candidate: dict[str, object] = {}
    root_genre_resolution = _root_safe_genre_id(genre_id, keepa_result, master_data)
    if root_genre_resolution is not None:
        original_genre_id = genre_id
        genre_id = root_genre_resolution.genre_id
        if genre_id is None:
            original_path = str(master_data.genre_paths.get(int(original_genre_id or 0)) or "").strip()
            expected = " / ".join(
                AMAZON_ROOT_RAKUTEN_GENRE_POLICY[root_genre_resolution.amazon_root][0]
            )
            return EvaluationResult(
                "unknown_category",
                "Amazonカテゴリの大分類と楽天ジャンルが不整合です: "
                f"{root_genre_resolution.amazon_root} -> {original_path or '未設定'} "
                f"(許可先: {expected})",
                matched_rules,
                warnings,
                title=title,
                description_pc=description_pc,
                description_sp=description_sp,
                allowed_phrase_matches=allowed_phrase_matches,
                matched_forbidden_words=matched_forbidden_words,
                prohibited_word_exceptions=prohibited_word_exceptions,
                required_separate_checks=required_separate_checks,
                matched_separate_check_phrases=matched_separate_check_phrases,
                legacy_spacing_reviews=legacy_spacing_reviews,
            )
        if genre_id != original_genre_id:
            original_path = str(master_data.genre_paths.get(int(original_genre_id or 0)) or "").strip()
            matched_rules.append(
                MatchedRule(
                    "root_generic_genre_fallback",
                    str(genre_id),
                    f"Amazonカテゴリの{root_genre_resolution.amazon_root}ルートと不整合のため"
                    f"汎用ジャンルを選択: {root_genre_resolution.fallback_root}>その他"
                    + (f": {original_path}" if original_path else ""),
                )
            )
            warnings.append(
                f"Amazonカテゴリの{root_genre_resolution.amazon_root}ルートのため、"
                f"汎用ジャンルを選択しました: {genre_id}"
            )
    if genre_id is None:
        provisional = suggest_provisional_genre(
            amazon_result=amazon_result,
            keepa_result=keepa_result,
            master_data=master_data,
        )
        if not provisional or not provisional.get("genre_id"):
            return EvaluationResult(
                "unknown_category",
                f"\u30ab\u30c6\u30b4\u30ea\u672a\u5bfe\u5fdc: {keepa_result.category_id}",
                matched_rules,
                warnings,
                title=title,
                description_pc=description_pc,
                description_sp=description_sp,
                allowed_phrase_matches=allowed_phrase_matches,
                matched_forbidden_words=matched_forbidden_words,
                prohibited_word_exceptions=prohibited_word_exceptions,
                required_separate_checks=required_separate_checks,
                matched_separate_check_phrases=matched_separate_check_phrases,
                legacy_spacing_reviews=legacy_spacing_reviews,
                provisional_genre_candidate=provisional_genre_candidate,
            )
        genre_id = int(provisional["genre_id"])
        provisional_genre_candidate = dict(provisional)
        matched_rules.append(
            MatchedRule(
                "provisional_genre",
                str(genre_id),
                f"Keepa category {keepa_result.category_id} used provisional genreId {genre_id}",
            )
        )
        warnings.append(
            f"仮ジャンルを使用しています: Keepa category {keepa_result.category_id} -> genreId {genre_id}; RMSで確認・必要なら編集してください"
        )

    if resolved_fields is None:
        resolved_fields = build_resolved_fields(
            amazon_result=amazon_result,
            keepa_result=keepa_result,
            master_data=master_data,
        )
    if (
        root_genre_resolution is not None
        and root_genre_resolution.fallback_root
        and genre_id != original_genre_id
    ):
        resolved_fields["genre_id"] = ResolvedField(
            value=int(genre_id),
            source="amazon_root_fallback",
            raw_path="products[0].categoryTree[0].name",
            transform="amazon_root -> generic_rakuten_root_genre",
            confidence="high",
            evidence=f"Amazon category root is {root_genre_resolution.amazon_root}",
            fallback_used=True,
            resolution_action="use_root_generic_genre",
        )

    attr_names = master_data.attribute_definitions.get(int(genre_id), [])
    resolved_attributes = resolve_required_attributes(
        genre_id=int(genre_id),
        attr_names=attr_names,
        resolved_fields=resolved_fields,
        keepa_result=keepa_result,
        amazon_result=amazon_result,
        asin=asin,
    )
    attribute_fields: dict[str, str] = {}
    for attr_name, field in resolved_attributes.items():
        value = str(field.value or "").strip()
        if not value:
            continue
        cleaned_value, replacement_hits = apply_cleanup_replacements(value, master_data.cleanup_replacements)
        matched_rules.extend(replacement_hits)
        attribute_fields[f"attribute:{attr_name}"] = cleaned_value

    if attribute_fields:
        attribute_analysis = text_policy(
            attribute_fields,
            list(master_data.prohibited_words_rakuten) + list(master_data.prohibited_words_other),
            master_data.allowed_phrase_rules,
            separate_check_rules=master_data.allowed_phrase_separate_checks,
            mode=store_settings.listing_text_policy_mode,
            include_legacy_mandatory=False,
        )
        allowed_phrase_matches.extend(attribute_analysis["allowed_phrase_matches"])
        matched_forbidden_words.extend(attribute_analysis["matched_forbidden_words"])
        for check in attribute_analysis["required_separate_checks"]:
            if check not in required_separate_checks:
                required_separate_checks.append(check)
        matched_separate_check_phrases.extend(attribute_analysis["matched_separate_check_phrases"])
        if matched_forbidden_words:
            exception = None if "prohibited_words" in bypass_rules else same_jan_prohibited_word_exception(
                matched_words=matched_forbidden_words,
                keepa_result=keepa_result,
                warnings=warnings,
            )
            if exception:
                prohibited_word_exceptions.append(exception)
                matched_forbidden_words = []
            elif "prohibited_words" not in bypass_rules:
                word = str(matched_forbidden_words[0]["word"])
                matched_rules.append(MatchedRule("kinsiword", word, f"prohibited word matched: {word}"))
                return EvaluationResult(
                    "business_ng",
                    f"prohibited word matched: {word}",
                    matched_rules,
                    warnings,
                    title=title,
                    description_pc=description_pc,
                    description_sp=description_sp,
                    genre_id=genre_id,
                    resolved_attributes=resolved_attributes,
                    allowed_phrase_matches=allowed_phrase_matches,
                    matched_forbidden_words=matched_forbidden_words,
                    prohibited_word_exceptions=prohibited_word_exceptions,
                    required_separate_checks=required_separate_checks,
                    matched_separate_check_phrases=matched_separate_check_phrases,
                    legacy_spacing_reviews=legacy_spacing_reviews,
                )
            else:
                words = ", ".join(
                    str(item.get("word") or "").strip()
                    for item in matched_forbidden_words
                    if str(item.get("word") or "").strip()
                )
                record_bypass("prohibited_words", f"属性の禁止語: {words or '一致あり'}")
                matched_forbidden_words = []

    legacy_spacing_reviews = [] if content_refresh else detect_legacy_spacing_reviews(
        {
            "title": title_original,
            "description_pc": description_pc_original,
            "description_sp": description_sp_original,
            **{
                f"attribute:{attr_name}": str(field.value or "").strip()
                for attr_name, field in resolved_attributes.items()
                if str(field.value or "").strip()
            },
        },
        master_data.legacy_spacing_replacements,
        master_data.allowed_phrase_rules,
    )
    if legacy_spacing_reviews:
        warnings.append("legacy spacing-only replacement rules remain unmigrated; execute must stop until reviewed")
    if required_separate_checks:
        warnings.append("separate review required: " + ", ".join(required_separate_checks))

    if common_settings is None:
        common_settings, common_setting_warnings = load_listing_common_settings(store_settings)
        warnings.extend(common_setting_warnings)

    if content_refresh:
        seller_count_evaluation = {"skipped": True, "reason": "既出品の内容最新化では出品判定を行いません"}
    elif keepa_result.avg90_new_offer_count is None:
        if "seller_count" not in bypass_rules:
            return EvaluationResult(
                "business_ng",
                "過去90日の新品出品者数平均が未取得のため出品不可",
                matched_rules,
                warnings,
                title=title,
                description_pc=description_pc,
                description_sp=description_sp,
                genre_id=genre_id,
                resolved_attributes=resolved_attributes,
                allowed_phrase_matches=allowed_phrase_matches,
                matched_forbidden_words=matched_forbidden_words,
                prohibited_word_exceptions=prohibited_word_exceptions,
                required_separate_checks=required_separate_checks,
                matched_separate_check_phrases=matched_separate_check_phrases,
                legacy_spacing_reviews=legacy_spacing_reviews,
                provisional_genre_candidate=provisional_genre_candidate,
            )
        record_bypass("seller_count", "過去90日の新品出品者数平均が未取得")
        seller_count_evaluation = {
            "actual_value": None,
            "minimum_value": common_settings.min_avg90_new_offer_count,
            "passed": True,
            "reason": "条件無視",
        }
    else:
        seller_count_evaluation = build_seller_count_evaluation(
            actual_value=keepa_result.avg90_new_offer_count,
            minimum_value=common_settings.min_avg90_new_offer_count,
        )
    if not content_refresh and not seller_count_evaluation["passed"]:
        if "seller_count" not in bypass_rules:
            return EvaluationResult(
                "business_ng",
                f"過去90日の新品出品者数平均が基準未満: {seller_count_evaluation['actual_value']} < {seller_count_evaluation['minimum_value']}",
                matched_rules,
                warnings,
                title=title,
                description_pc=description_pc,
                description_sp=description_sp,
                genre_id=genre_id,
                attributes=[],
                resolved_attributes=resolved_attributes,
                seller_count_evaluation=seller_count_evaluation,
                allowed_phrase_matches=allowed_phrase_matches,
                matched_forbidden_words=matched_forbidden_words,
                prohibited_word_exceptions=prohibited_word_exceptions,
                required_separate_checks=required_separate_checks,
                matched_separate_check_phrases=matched_separate_check_phrases,
                legacy_spacing_reviews=legacy_spacing_reviews,
                provisional_genre_candidate=provisional_genre_candidate,
            )
        record_bypass(
            "seller_count",
            f"過去90日の新品出品者数平均が基準未満: {seller_count_evaluation['actual_value']} < {seller_count_evaluation['minimum_value']}",
        )
        seller_count_evaluation = {**seller_count_evaluation, "passed": True, "reason": "条件無視"}

    attributes: list[dict[str, str]] = []
    missing_attrs: list[str] = []
    for attr_name in attr_names:
        resolved = resolved_attributes.get(attr_name)
        value = "" if resolved is None else str(resolved.value or "").strip()
        if not value or (resolved is not None and resolved.resolution_action == "needs_review"):
            missing_attrs.append(attr_name)
            continue
        attributes.append({"name": attr_name, "value": value})

    if missing_attrs:
        if not content_refresh and "missing_attributes" not in bypass_rules:
            return EvaluationResult(
                "missing_required_data",
                "\u5c5e\u6027\u4e0d\u8db3: " + ", ".join(missing_attrs),
                matched_rules,
                warnings,
                title=title,
                description_pc=description_pc,
                description_sp=description_sp,
                genre_id=genre_id,
                attributes=attributes,
                resolved_attributes=resolved_attributes,
                seller_count_evaluation=seller_count_evaluation,
                allowed_phrase_matches=allowed_phrase_matches,
                matched_forbidden_words=matched_forbidden_words,
                prohibited_word_exceptions=prohibited_word_exceptions,
                required_separate_checks=required_separate_checks,
                matched_separate_check_phrases=matched_separate_check_phrases,
                legacy_spacing_reviews=legacy_spacing_reviews,
                provisional_genre_candidate=provisional_genre_candidate,
            )
        for attr_name in missing_attrs:
            resolved_attributes[attr_name] = ResolvedField(
                value="-",
                source="content_refresh" if content_refresh else "forced_bypass",
                transform="missing_required_attribute",
                confidence="none",
                evidence="最新化の未取得属性は従来のハイフン表記を使用" if content_refresh else "条件無視ASIN出品で属性不足を明示的に許可",
                fallback_used=True,
                resolution_action="use_legacy_dash",
            )
            attributes.append({"name": attr_name, "value": "-"})
        if not content_refresh:
            record_bypass("missing_attributes", "属性不足: " + ", ".join(missing_attrs))

    article_number = keepa_result.ean or asin

    image_candidates = build_image_candidates(
        keepa_result.images_csv,
        management_number,
        image_urls=keepa_result.image_urls,
    )
    if not image_candidates:
        return EvaluationResult(
            "missing_required_data",
            "\u753b\u50cf\u5019\u88dc\u304c\u3042\u308a\u307e\u305b\u3093",
            matched_rules,
            warnings,
            title=title,
            description_pc=description_pc,
            description_sp=description_sp,
            genre_id=genre_id,
            attributes=attributes,
            resolved_attributes=resolved_attributes,
            seller_count_evaluation=seller_count_evaluation,
            article_number=article_number,
            allowed_phrase_matches=allowed_phrase_matches,
            matched_forbidden_words=matched_forbidden_words,
            prohibited_word_exceptions=prohibited_word_exceptions,
            required_separate_checks=required_separate_checks,
            matched_separate_check_phrases=matched_separate_check_phrases,
            legacy_spacing_reviews=legacy_spacing_reviews,
            provisional_genre_candidate=provisional_genre_candidate,
        )

    # Marketplace HTTP is the last screening step: local Keepa/category,
    # attributes, text, seller and image availability have already passed.
    # The dedicated forced-listing page intentionally relaxes only selected
    # master/data rules. When enabled it retains external resale evidence:
    # distinct Rakuten shops must sell the exact JAN, or the same product must
    # be confirmed through a high-confidence maker/model/title match.
    if require_minimum_same_jan_listings and not content_refresh:
        marketplace_evidence = rakuten_marketplace_evidence(
            jan_code=keepa_result.ean,
            title=amazon_result.title or keepa_result.title,
            brand=keepa_result.brand,
            manufacturer=keepa_result.manufacturer,
            model=keepa_result.model,
            part_number=keepa_result.part_number,
            minimum_shops=minimum_rakuten_shops,
        )
        if marketplace_evidence is None:
            return EvaluationResult(
                "system_error", "楽天の複数店舗確認の取得エラー（商品NGではありません）", matched_rules, warnings,
                forced_bypass_checks=forced_bypass_checks,
            )
        jan_shop_count = int(marketplace_evidence.get("jan_exact_shop_count") or 0)
        text_shop_count = int(marketplace_evidence.get("text_match_shop_count") or 0)
        confirmed_shop_count = int(marketplace_evidence.get("confirmed_shop_count") or 0)
        minimum_shops = minimum_rakuten_shops
        query = str(marketplace_evidence.get("query") or "")
        source = str(marketplace_evidence.get("source") or "")
        evidence_summary = (
            f"楽天複数店舗確認: JAN一致 {jan_shop_count}店舗 / "
            f"高精度文言一致 {text_shop_count}店舗 / 合計 {confirmed_shop_count}店舗 / 基準: {minimum_shops}店舗以上"
        )
        if marketplace_evidence.get("pack_count_required") is False:
            evidence_summary += " / 店舗数確認では個数・セット数不問"
        if marketplace_evidence.get("postage_included_required") is False:
            evidence_summary += " / 店舗数確認では送料条件不問"
        if marketplace_evidence.get("shop_grouping_policy"):
            evidence_summary += f" / 店名・同系列候補で集約: 名義{marketplace_evidence['raw_shop_count']}店舗→{confirmed_shop_count}店舗分"
        if query:
            evidence_summary += f" / 検索: {query}"
        reference_min_price = marketplace_evidence.get("reference_min_price")
        if reference_min_price is not None:
            evidence_summary += f" / 条件一致した取得結果内の参考最安値: {reference_min_price}円"
        if marketplace_evidence.get("ambiguous_price_items_excluded"):
            evidence_summary += f" / バリエーション価格不明の{marketplace_evidence['ambiguous_price_items_excluded']}件は価格比較から除外"
        if marketplace_evidence.get("unidentified_variant_price_items_excluded"):
            evidence_summary += f" / 容量・仕様未確認の{marketplace_evidence['unidentified_variant_price_items_excluded']}件は価格比較から除外"
        if marketplace_evidence.get("different_pack_price_items_excluded"):
            evidence_summary += f" / 個数・セット数が異なる{marketplace_evidence['different_pack_price_items_excluded']}件は価格比較から除外"
        warnings.append(evidence_summary)
        for group in marketplace_evidence.get("shop_groups") or []:
            if int(group.get("raw_shop_count") or 0) > 1:
                names = group.get("shop_names") or group.get("shop_codes") or []
                detail = " / ".join(str(name) for name in names[:12])
                if len(names) > 12:
                    detail += f" / 他{len(names)-12}名称"
                warnings.append(f"店舗名から同系列候補として1店舗分に集約（運営会社の同一性は未確認）: {detail}")
        rejection_labels = {"jan_not_attested": "検索結果にJAN記載なし", "identity_not_proven": "同一商品を確認できず",
                            "pack_mismatch": "個数・セット数違い", "capacity_mismatch": "容量違い",
                            "capacity_or_spec_mismatch": "容量・仕様違い", "colour_mismatch": "色違い",
                            "shade_mismatch": "肌色違い", "sun_protection_mismatch": "SPF・PA違い",
                            "product_role_mismatch": "付属品・別商品のセット", "edition_mismatch": "製品版・モデル違い",
                            "age_mismatch": "対象年齢違い", "product_line_mismatch": "商品ライン違い",
                            "unavailable": "在庫なし", "shipping_not_included": "送料別",
                            "used_or_digital": "中古・整備済み・電子書籍", "invalid_offer_flags": "在庫・送料情報不正"}
        for attempt in marketplace_evidence.get("search_attempts") or []:
            rejected = attempt.get("rejected_counts") or {}
            detail = " / 除外: " + ", ".join(f"{rejection_labels.get(key, key)} {count}件" for key, count in rejected.items()) if rejected else ""
            if attempt.get("jan_url_match_count"):
                detail += f" / URL内JAN一致 {attempt['jan_url_match_count']}件"
            if attempt.get("core_name_match_count"):
                detail += f" / 商品名中核一致 {attempt['core_name_match_count']}件"
            warnings.append(f"楽天検索「{attempt.get('query', '')}」: 取得 {attempt.get('raw_result_count', 0)}件 / "
                            f"一致 {attempt.get('matched_item_count', 0)}件・{attempt.get('matched_shop_count', 0)}店舗{detail}")
        if not marketplace_evidence.get("accepted") or confirmed_shop_count < minimum_shops:
            return EvaluationResult(
                "business_ng",
                f"楽天複数店舗確認が不足: {confirmed_shop_count} < {minimum_shops}店舗（JAN一致 {jan_shop_count} / 高精度文言一致 {text_shop_count}）",
                matched_rules,
                warnings,
                forced_bypass_checks=forced_bypass_checks,
            )
        forced_bypass_checks.append(
            {
                "rule": "rakuten_marketplace_evidence",
                "reason": f"{evidence_summary} / 根拠: {source}",
                "minimum_shops": minimum_shops,
                "confirmed_shop_count": confirmed_shop_count,
                **{key: value for key, value in marketplace_evidence.items()
                   if key.startswith("reference_") or key.endswith("price_items_excluded") or key in {"search_attempts", "pack_count_required", "postage_included_required",
                       "shop_grouping_policy", "raw_shop_count", "merged_shop_count", "shop_groups"}},
            }
        )
    elif "rakuten_marketplace_evidence" in bypass_rules and not content_refresh:
        record_bypass("rakuten_marketplace_evidence", f"楽天複数店舗確認を未判定（{minimum_rakuten_shops}店舗以上の確認を省略）")

    return EvaluationResult(
        "eligible",
        "\u51fa\u54c1\u53ef\u80fd",
        matched_rules,
        warnings,
        title=title,
        description_pc=description_pc,
        description_sp=description_sp,
        genre_id=genre_id,
        attributes=attributes,
        resolved_attributes=resolved_attributes,
        seller_count_evaluation=seller_count_evaluation,
        article_number=article_number,
        image_candidates=image_candidates,
        allowed_phrase_matches=allowed_phrase_matches,
        matched_forbidden_words=matched_forbidden_words,
        prohibited_word_exceptions=prohibited_word_exceptions,
        required_separate_checks=required_separate_checks,
        matched_separate_check_phrases=matched_separate_check_phrases,
        legacy_spacing_reviews=legacy_spacing_reviews,
        provisional_genre_candidate=provisional_genre_candidate,
        compliance_evidence=quasi_drug_evidence,
        forced_bypass_checks=forced_bypass_checks,
    )
