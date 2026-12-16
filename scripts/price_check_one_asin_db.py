import argparse
import asyncio
import builtins
import importlib.util
import json
import platform
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import async_playwright

# Loaded by file path because the price worker imports this checker from a
# different scripts directory. Never fall back to an older module on sys.path.
_identity_spec = importlib.util.spec_from_file_location(
    'rakuten_listing_product_identity', Path(__file__).with_name('amazon_product_identity.py'))
_identity = importlib.util.module_from_spec(_identity_spec)
_identity_spec.loader.exec_module(_identity)

_safety_spec = importlib.util.spec_from_file_location(
    'rakuten_listing_page_safety', Path(__file__).with_name('amazon_page_safety.py'))
_safety = importlib.util.module_from_spec(_safety_spec)
_safety_spec.loader.exec_module(_safety)

PRODUCT_IDENTITY_SAFETY_JS = (
    '() => { if ((' + _safety.HUMAN_VERIFICATION_JS + ')()) return {human_verification_required:true}; '
    'return (' + _identity.PRODUCT_IDENTITY_JS + ')(); }'
)


async def verify_product_identity(page, asin, result):
    result['amazon_redirect_observation'] = None
    try:
        observation = await page.evaluate(PRODUCT_IDENTITY_SAFETY_JS)
    except Exception:
        observation = {}
    if isinstance(observation, dict) and observation.get('human_verification_required') is True:
        raise _safety.HumanVerificationRequired()
    reason = _identity.identity_error(asin, page.url, observation)
    if reason:
        _identity.block_identity_result(result, reason)
        # A negative identity observation invalidates a previously saved image
        # too. Do not leave an old URL looking like a current successful read.
        result.update(amazon_main_image_url='',
                      amazon_main_image_error='asin_mismatch' if reason.startswith('ASIN不一致') else 'asin_unverified',
                      amazon_main_image_checked_at=datetime.now(timezone.utc).isoformat(),
                      amazon_main_image_verified_asin=asin)
        if reason.startswith('ASIN不一致'):
            result['amazon_redirect_observation'] = await capture_redirect_observation(page, asin, observation)
        return False
    return True


def redirect_target(source, page_url, observation):
    """Only coherent page identity can label a preview, never authorize a sale.

    Amazon sometimes keeps the requested URL while changing the selected item.
    Accept that URL only when all available DOM identities agree on one target.
    """
    if not isinstance(observation, dict):
        return ''
    values = [_identity.normalized_asin(observation.get('selected_asin')),
              _identity.url_asin(observation.get('canonical_url'))]
    details = observation.get('detail_asins')
    if isinstance(details, list):
        values.extend(_identity.normalized_asin(v) for v in details)
    purchases = observation.get('purchase_asins')
    if isinstance(purchases, list):
        values.extend(_identity.normalized_asin(v) for v in purchases)
    identities = set(values) - {''}
    if len(identities) != 1:
        return ''
    target = identities.pop()
    url_asin = _identity.url_asin(page_url)
    return target if target != source and url_asin in {source, target} else ''


async def capture_redirect_observation(page, source, initial):
    """Metadata from one DOM snapshot. No waits, navigation or image downloads."""
    record = {'source_asin':source, 'target_asin':'', 'title':'', 'image_url':'',
              'checked_at':datetime.now(timezone.utc).isoformat(), 'error':'identity_unconfirmed'}
    target = redirect_target(source, page.url, initial)
    if not target:
        return record
    try:
        snapshot = await page.evaluate('''() => {
            const identity = (''' + _identity.PRODUCT_IDENTITY_JS + ''')();
            const image = document.querySelector('#landingImage, #imgBlkFront, #ebooksImgBlkFront');
            let dynamic = {};
            try { dynamic = JSON.parse(image?.getAttribute('data-a-dynamic-image') || '{}'); } catch (_) {}
            const urls = Object.entries(dynamic).sort((a,b) =>
                ((b[1]?.[0]||0)*(b[1]?.[1]||0))-((a[1]?.[0]||0)*(a[1]?.[1]||0))).map(x=>x[0]);
            return {identity, url:location.href, title:document.querySelector('#productTitle')?.textContent || '',
                images:[image?.getAttribute('data-old-hires'), ...urls, image?.currentSrc, image?.src]};
        }''')
        if not isinstance(snapshot, dict) or redirect_target(source, snapshot.get('url'), snapshot.get('identity')) != target:
            return record
        record.update(target_asin=target, title=str(snapshot.get('title') or '').strip()[:2000],
                      page_url_asin=_identity.url_asin(snapshot.get('url')))
        for value in snapshot.get('images') or []:
            url = str(value or '').strip()
            try:
                parts = urlsplit(url)
                if (len(url) <= 2048 and parts.scheme == 'https' and parts.hostname in {
                        'm.media-amazon.com', 'images-na.ssl-images-amazon.com',
                        'images-fe.ssl-images-amazon.com', 'images-eu.ssl-images-amazon.com'}
                        and not parts.username and not parts.password and parts.port in (None,443)
                        and parts.path.startswith('/images/') and not parts.fragment):
                    record['image_url'] = url
                    break
            except ValueError:
                continue
        record['error'] = '' if record['title'] and record['image_url'] else 'metadata_unavailable'
    except Exception:
        record['error'] = 'metadata_read_failed'
    return record

try:
    from scripts.db_config import connect_db
except ModuleNotFoundError:
    from db_config import connect_db


def configure_output() -> None:
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None or not hasattr(stream, "reconfigure"):
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def safe_print(*args, **kwargs) -> None:
    try:
        builtins.print(*args, **kwargs)
    except UnicodeEncodeError:
        sep = kwargs.get("sep", " ")
        end = kwargs.get("end", "\n")
        file = kwargs.get("file", sys.stdout)
        flush = kwargs.get("flush", False)
        text = sep.join(str(arg) for arg in args)
        encoding = getattr(file, "encoding", None) or "utf-8"
        safe_text = text.encode(encoding, errors="replace").decode(encoding, errors="replace")
        builtins.print(safe_text, end=end, file=file, flush=flush)


configure_output()
print = safe_print


def now_dt() -> datetime:
    return datetime.now()


def parse_price(text: str) -> int:
    s = str(text or "")
    s = s.replace("￥", "").replace("\\", "").replace(",", "").replace("円", "").replace("税込", "")
    s = re.sub(r"\s+", "", s)
    m = re.search(r"\d+(?:\.\d+)?", s)
    return int(float(m.group(0))) if m else 0


def parse_yen_price(text: str) -> int:
    """Read the price following a yen mark, never a discount percentage.

    Amazon's AOD accessibility label can be rendered as, for example,
    ``6パーセントの割引で￥2,500``.  The generic parser would select the
    leading ``6``.  In AOD we require an explicit yen mark and use its last
    amount, which is the price-to-pay when the label includes a promotion.
    """
    matches = re.findall(r"[￥¥]\s*([0-9][0-9,]*)", str(text or ""))
    if not matches:
        return 0
    try:
        return int(matches[-1].replace(",", ""))
    except ValueError:
        return 0


def extract_asin(url: str) -> str:
    m = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})", url, re.I)
    return m.group(1).upper() if m else ""


AMAZON_CONFIRMATION_RETRY_LIMIT = 5
AMAZON_CONFIRMATION_RETRY_WAIT_MS = 2000
AMAZON_CONFIRMATION_RETRY_AFTER_SECONDS = 15 * 60


def is_amazon_confirmation_page(page_url: str, body: str) -> bool:
    """Detect Amazon's continue-shopping interstitial without interacting with it.

    This is deliberately a detection-only path.  The page asks the customer to
    confirm access, so the worker must not press its button.  A later normal
    page load can resume the same ASIN safely.
    """
    normalized_url = str(page_url or "").lower()
    normalized_body = str(body or "")
    return (
        "/errors_page/validatecaptcha" in normalized_url
        or "下のボタンをクリックしてショッピングを続けてください" in normalized_body
        or (
            "ショッピングを続ける" in normalized_body
            and "field-keywords" in normalized_body
        )
    )


def build_amazon_product_url(asin: str) -> str:
    return f"https://www.amazon.co.jp/dp/{asin.strip().upper()}?th=1&psc=1"


def calc_diff_days(month_num: int, day_num: int) -> Optional[int]:
    if not (1 <= month_num <= 12):
        return None
    if not (1 <= day_num <= 31):
        return None

    today = date.today()

    try:
        target = date(today.year, month_num, day_num)
    except ValueError:
        return None

    if target < today:
        try:
            target = date(today.year + 1, month_num, day_num)
        except ValueError:
            return None

    return (target - today).days


_DELIVERY_DATE_RANGE_PATTERN = re.compile(
    r"(?P<start_month>\d{1,2})月(?P<start_day>\d{1,2})日"
    r"(?:[-〜～–—](?:(?P<end_month>\d{1,2})月)?(?P<end_day>\d{1,2})日?)?"
)

_RELATIVE_DAY = {"本日": 0, "今日": 0, "明日": 1, "翌日": 1}
_LABELLED_DELIVERY = re.compile(
    r"(?P<label>無料配送|最も早い配送)[:：は]?"
    r"(?P<relative>本日|今日|明日|翌日)?"
    rf"(?:{_DELIVERY_DATE_RANGE_PATTERN.pattern})?"
    r"(?=に?(?:お届け|配達|到着)|$|または|最も早い配送|無料配送|[／/|])"
)


def earlier_labelled_delivery(text: str) -> Optional[str]:
    """Compare the ends of two named promises from ONE offer, not other dates in its text."""
    if not text or "無料配送" not in text or "最も早い配送" not in text:
        return None
    primary = re.split(r"Amazonの他の出品者|すべての出品", text, maxsplit=1)[0]
    normalized = re.sub(r"\s+", "", primary)
    normalized = re.sub(r"[（(][月火水木金土日](?:曜(?:日)?)?[）)]|[月火水木金土日]曜(?:日)?", "", normalized)
    choices = {}
    for match in _LABELLED_DELIVERY.finditer(normalized):
        relative = match["relative"]
        if match["start_month"]:
            month = int(match["end_month"] or match["start_month"])
            day = int(match["end_day"] or match["start_day"])
            days = calc_diff_days(month, day)
            if days is None:
                return None
            promise = f"{month}月{day}日"
        elif relative:
            days, promise = _RELATIVE_DAY[relative], relative
        else:
            continue
        label = match["label"]
        if label in choices and choices[label][0] != days:
            return None  # Ambiguous duplicate; keep the established judgement.
        choices[label] = (days, f"{label} {promise}にお届け")
    if len(choices) == 2:
        return min(choices.values(), key=lambda choice: choice[0])[1]
    return None


def delivery_promise_end_date(
    text: str, *, require_delivery_context: bool = False
) -> Optional[tuple[int, int]]:
    """Return the latest date in an Amazon delivery promise.

    Amazon often displays a range such as ``9月9日-15日にお届け``.  The
    promised date is the range end (15th), not the first date.  AOD's
    ``data-csa-c-delivery-time`` can contain only the date range, while the
    BuyBox text also includes delivery wording, hence the optional context
    requirement.
    """
    normalized = re.sub(r"\s+", "", text or "")
    for match in _DELIVERY_DATE_RANGE_PATTERN.finditer(normalized):
        if require_delivery_context:
            context = normalized[
                max(0, match.start() - 24) : min(len(normalized), match.end() + 24)
            ]
            if not re.search(r"お届け|配送|配達|到着", context):
                continue
        month_num = int(match.group("end_month") or match.group("start_month"))
        day_num = int(match.group("end_day") or match.group("start_day"))
        return month_num, day_num
    return None


def judge_basic_ng(in_text: str, page_text: str = "") -> str:
    if "在庫切れ" in in_text:
        return "在庫切れ"
    if is_amazon_delivery_origin_offer_text(in_text):
        return "配送元Amazonは対象外（出荷元Amazonのみ採用）"
    if "ギフト" not in in_text and not is_amazon_official_offer_text(in_text) and not is_amazon_official_offer_text(page_text):
        return "ギフト不可（Amazon.co.jp直販例外の未確認: 出荷元・販売元 Amazon.co.jp）"
    return ""


def is_amazon_official_offer_text(in_text: str) -> bool:
    normalized = re.sub(r"\s+", "", in_text or "")
    direct_amazon = bool(re.search(r"出荷元\s*/\s*販売元\s*Amazon\.co\.jp", normalized, re.I))
    separate_amazon = bool(re.search(r"出荷元\s*Amazon\.co\.jp", normalized, re.I)) and bool(
        re.search(r"販売元\s*Amazon\.co\.jp", normalized, re.I)
    )
    # Keep word boundaries for the new visible combined label: do not infer
    # shipping from Amazon customer service or an Amazon-prefixed shop name.
    sentence_text = re.sub(r"\s+", " ", in_text or "").strip()
    sentence_amazon = bool(re.search(
        r"(?:^|\s)Amazon\.co\.jp\s*による発送と販売(?=$|\s)", sentence_text, re.I,
    ))
    return direct_amazon or separate_amazon or sentence_amazon


def is_amazon_fulfilled_offer_text(in_text: str) -> bool:
    """Return whether Amazon, rather than the seller, will ship the offer."""
    if is_amazon_official_offer_text(in_text):
        return True
    normalized = re.sub(r"\s+", "", in_text or "")
    return bool(re.search(r"出荷元\s*Amazon(?:\.co\.jp)?", normalized, re.I))


def is_amazon_delivery_origin_offer_text(in_text: str) -> bool:
    """Reject BuyBox labels that are not the explicit ``出荷元`` field."""
    normalized = re.sub(r"\s+", "", in_text or "")
    return bool(re.search(r"(?:配送元|発送元)[\s:：]*Amazon(?:\.co\.jp)?", normalized, re.I))


_NON_NEW_CONDITION_MARKERS = ("中古", "整備済み", "再生品", "アウトレット", "展示品", "コレクター")
_OFFER_CONDITION_PATTERN = re.compile(
    r"新品同様|中古|整備済み|再生品|アウトレット|展示品|コレクター|新品"
)


def is_explicit_new_offer_text(in_text: str) -> bool:
    """Accept an Amazon offer only when its condition is explicitly ``新品``.

    Do not infer ``新品`` from the absence of a used label.  Offer cards can
    contain seller descriptions such as ``新品同様``; the token boundary keeps
    that text from being mistaken for Amazon's actual condition label.
    """
    normalized = re.sub(r"\s+", " ", str(in_text or "")).strip()
    # BuyBox text can include a separate used-offer teaser after the primary
    # purchase block.  Judge the first displayed condition only: a trailing
    # ``中古`` must not invalidate a BuyBox that begins with ``新品``.
    match = _OFFER_CONDITION_PATTERN.search(normalized)
    return bool(match and match.group(0) == "新品")


def is_eligible_buybox_condition_text(in_text: str) -> bool:
    """Treat an unmarked BuyBox as new, but never a visibly non-new one.

    Amazon can omit the condition label from direct-sale and FBA BuyBoxes.
    Amazon shipment is checked separately, so this condition check accepts any
    BuyBox without a non-new marker and still rejects ``中古`` / ``整備済み``.
    """
    primary_text = re.split(r"Amazonの他の出品者|すべての出品", str(in_text or ""), maxsplit=1)[0]
    if is_explicit_new_offer_text(primary_text):
        return True
    if any(marker in primary_text for marker in _NON_NEW_CONDITION_MARKERS):
        return False
    return True


def is_gift_or_amazon_official(in_text: str, page_text: str = "") -> bool:
    if is_amazon_delivery_origin_offer_text(in_text):
        return False
    return "ギフト" in (in_text or "") or is_amazon_official_offer_text(in_text) or is_amazon_official_offer_text(page_text)


def shipping_log_excerpt(text: str, limit: int = 320) -> str:
    """Keep bounded delivery evidence, not prices, quantities or addresses."""
    lines = str(text or "").splitlines()
    selected = []
    for index, line in enumerate(lines):
        if re.search(r"お届け先|届け先|場所を更新", line):
            continue
        if re.search(r"配送|発送|お届け|配達|到着|明日|翌日|本日|今日|\d+月\d+日|\d+.*週間", line):
            selected.append(re.sub(r"\s+", " ", line).strip())
            # Delivery dates sometimes occupy a separate following line.
            if index + 1 < len(lines) and re.match(r"^\s*(?:\d+月|明日|翌日|本日|今日)", lines[index + 1]):
                selected.append(re.sub(r"\s+", " ", lines[index + 1]).strip())
    return " | ".join(dict.fromkeys(selected))[:limit]


def log_shipping_evidence(asin: str, text: str, status: str, message: str, source: str = "buybox") -> None:
    """One bounded line in the existing worker log; no new files or I/O to DB."""
    try:
        worker = ""
        for index, arg in enumerate(sys.argv):
            if arg == "--worker-id" and index + 1 < len(sys.argv):
                worker = sys.argv[index + 1]
            elif arg.startswith("--worker-id="):
                worker = arg.split("=", 1)[1]
        print("SHIPPING_EVIDENCE " + json.dumps({
            "at": now_dt().isoformat(timespec="seconds"), "asin": asin,
            "worker": worker[:80], "host": platform.node()[:80],
            "source": source, "status": status, "message": message[:80],
            "text": shipping_log_excerpt(text),
        }, ensure_ascii=False))
    except Exception:
        # Diagnostics must never turn a successful check into a failure.
        pass


def parse_shipping_status(in_text: str) -> tuple[str, str]:
    text = re.sub(r"\s+", "", in_text or "")

    if "通常1~2か月以内に発送します" in text:
        return "NG", "発送遅い"

    selected = earlier_labelled_delivery(in_text)
    if selected:
        text = selected

    if re.search(r"(お届け|配送|配達|到着).{0,30}(明日|翌日|本日|今日)", text):
        return "OK", "配送OK"

    if re.search(r"(明日|翌日|本日|今日).{0,30}(お届け|配送|配達|到着)", text):
        return "OK", "配送OK"

    send_week: Optional[int] = None
    diff_days: Optional[int] = None

    m = re.search(r"(\d+)日以内.*?(お届け|配送|配達|到着)", text)
    if not m:
        m = re.search(r"(お届け|配送|配達|到着).{0,20}?(\d+)日以内", text)
        if m:
            send_week = int(m.group(2))
    if m:
        send_week = send_week or int(m.group(1))

    delivery_date = delivery_promise_end_date(text, require_delivery_context=True)
    if delivery_date:
        diff_days = calc_diff_days(*delivery_date)

    if send_week == 1:
        return "OK", "配送OK"

    if diff_days is not None and 0 <= diff_days < 7:
        return "OK", "配送OK"

    if send_week is None and diff_days is None:
        return "NG", "発送日情報なし"

    return "NG", "発送遅い"


async def safe_inner_text(locator) -> str:
    try:
        return (await locator.inner_text(timeout=2000)).strip()
    except Exception:
        return ""


async def get_first_text(page, selector: str) -> str:
    loc = page.locator(selector)
    for i in range(await loc.count()):
        text = await safe_inner_text(loc.nth(i))
        if text:
            return text
    return ""


async def click_force(locator) -> None:
    try:
        await locator.scroll_into_view_if_needed(timeout=5000)
    except Exception:
        pass

    try:
        await locator.click(timeout=5000)
    except Exception:
        await locator.evaluate("el => el.click()")


async def expand_see_more(locator, page) -> None:
    try:
        see_more = locator.locator(
            "xpath=.//a[contains(@data-action,'a-expander-toggle') and .//span[contains(text(),'すべて見る')]]"
        )
        if await see_more.count() > 0:
            target = see_more.first
            if await target.is_visible(timeout=500):
                await click_force(target)
                await page.wait_for_timeout(500)
    except Exception:
        pass


async def get_price_from_locator(locator) -> int:
    for css in [".a-price-whole", ".a-offscreen"]:
        loc = locator.locator(css)
        for i in range(await loc.count()):
            price = parse_price(await safe_inner_text(loc.nth(i)))
            if price > 0:
                return price
    return 0


async def get_alt_price_from_buybox(page) -> int:
    root = await get_selected_new_buybox_row(page)
    if root is None:
        buybox = page.locator("#buybox")
        root = buybox if await buybox.count() > 0 else page
    loc = root.locator(".a-price.a-text-price.a-size-medium")

    for i in range(await loc.count()):
        price = parse_price(await safe_inner_text(loc.nth(i)))
        if price > 0:
            return price

    return 0


async def get_price_from_selector(page, selector: str) -> int:
    loc = page.locator(selector)
    if await loc.count() == 0:
        return 0
    return await get_price_from_locator(loc.first)


async def collect_selector_diagnostics(page) -> list[dict[str, Any]]:
    diagnostics: list[dict[str, Any]] = []
    selectors = (
        "#buybox",
        "#desktop_buybox",
        "#corePriceDisplay_desktop_feature_div",
        "#availability",
        "#outOfStock",
        "#merchant-info",
        "#addToCart",
        "#buy-now-button",
    )

    for selector in selectors:
        count = 0
        text = ""
        try:
            loc = page.locator(selector)
            count = await loc.count()
            if count > 0:
                text = await safe_inner_text(loc.first)
        except Exception as e:
            text = f"[selector_error] {e}"
        diagnostics.append({"selector": selector, "count": count, "text": text})

    return diagnostics


async def save_debug_html(page, asin: str) -> Optional[Path]:
    try:
        output_dir = Path(__file__).resolve().parent.parent / "output" / "amazon_debug"
        output_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        output_path = output_dir / f"{asin}_{timestamp}.html"
        html = await page.content()
        output_path.write_text(html, encoding="utf-8")
        return output_path
    except Exception as e:
        print(f"debug_html save error: {e}")
        return None


def parse_available_qty(text: str) -> Optional[int]:
    try:
        normalized = re.sub(r"\s+", "", text or "")
        if not normalized:
            return None

        patterns = (
            r"残り(\d+)点",
            r"残り(\d+)個",
            r"在庫(\d+)点",
            r"在庫(\d+)個",
            r"(\d+)点在庫あり",
            r"(\d+)個在庫あり",
            r"利用可能な出品数(\d+)",
        )
        for pattern in patterns:
            match = re.search(pattern, normalized)
            if match:
                return int(match.group(1))

        if "在庫あり" in normalized:
            return 1

        return None
    except Exception:
        return None


def quantity_dropdown_details(options: list[tuple[str, str]]) -> tuple[Optional[int], Optional[int]]:
    """Return Amazon's maximum quantity and any explicit minimum order quantity."""
    quantities: list[int] = []
    minimum_order_quantity: Optional[int] = None
    for raw_value, raw_text in options:
        value = re.sub(r"\s+", "", str(raw_value or ""))
        text = re.sub(r"\s+", "", str(raw_text or ""))
        match = re.fullmatch(r"[1-9]\d*", value) or re.match(r"([1-9]\d*)", text)
        if not match:
            continue
        quantity = int(match.group(1) if match.lastindex else match.group(0))
        quantities.append(quantity)
        if "最小注文個数" in text:
            minimum_order_quantity = quantity
    return (max(quantities) if quantities else None, minimum_order_quantity)


def minimum_order_quantity_from_offer_text(*texts: object) -> Optional[int]:
    """Read Amazon AOD's visible ``最小注文数: 2`` style constraint."""
    for raw_text in texts:
        normalized = re.sub(r"\s+", "", str(raw_text or ""))
        match = re.search(r"最小注文(?:個数|数)[:：]?([1-9]\d*)", normalized)
        if match:
            return int(match.group(1))
        match = re.search(r'"minQty"\s*:\s*([1-9]\d*)', str(raw_text or ""))
        if match:
            return int(match.group(1))
    return None


def max_quantity_from_dropdown_options(values: list[str]) -> Optional[int]:
    """Compatibility helper for callers with only numeric option values."""
    maximum, _ = quantity_dropdown_details([(value, value) for value in values])
    return maximum


async def get_quantity_dropdown_details(page, root=None) -> tuple[Optional[int], Optional[int]]:
    """Read quantity constraints without changing Amazon's selected value."""
    roots = [root] if root is not None else []
    roots.append(page)
    selectors = (
        "#quantity select",
        "#quantityRelocateFeature select",
        "select[name='quantity']",
        "select#quantity",
    )

    for candidate_root in roots:
        if candidate_root is None:
            continue
        for selector in selectors:
            try:
                select = candidate_root.locator(selector).first
                if await select.count() == 0:
                    continue
                options = select.locator("option")
                try:
                    # Read every option in one snapshot, including the minimum
                    # order label. Do not change the selection or just inspect
                    # the last/max option, which could lose that restriction.
                    snapshot = await options.evaluate_all(
                        "nodes => nodes.map(node => [node.getAttribute('value') || '', node.innerText])"
                    )
                    option_values = [(value, text.strip()) for value, text in snapshot]
                except Exception:
                    # A changed/detached DOM still gets the existing read path;
                    # a fast-read failure must not discard quantity restrictions.
                    option_values = []
                    for index in range(await options.count()):
                        option = options.nth(index)
                        option_values.append(((await option.get_attribute("value")) or "", await safe_inner_text(option)))
                maximum, minimum_order_quantity = quantity_dropdown_details(option_values)
                if maximum is not None:
                    return maximum, minimum_order_quantity
            except Exception:
                continue
    return None, None


def apply_minimum_order_block(result: dict[str, Any], minimum_order_quantity: Optional[int]) -> None:
    result["minimum_order_quantity"] = minimum_order_quantity
    if minimum_order_quantity and minimum_order_quantity > 1:
        result["business_ng"] = True
        result["ng_reason"] = f"最小注文個数が{minimum_order_quantity}個です"


async def parse_point(page) -> int:
    loc = page.locator("#pointsInsideBuyBox_feature_div")
    if await loc.count() == 0:
        return 0

    text = await safe_inner_text(loc.first)
    m = re.search(r"(\d+)pt", text)
    return int(m.group(1)) if m else 0


async def get_title(page) -> str:
    loc = page.locator("#productTitle")
    if await loc.count() == 0:
        return ""
    return (await safe_inner_text(loc.first)).strip()


async def detect_buybox_unavailable_reason(page, body_text: str) -> str:
    parts = [body_text or ""]

    for selector in (
        "#outOfStock",
        "#availability",
        "#availabilityInsideBuyBox_feature_div",
    ):
        text = await get_first_text(page, selector)
        if text:
            parts.append(text)

    combined_text = "\n".join(parts)

    patterns = (
        "現在在庫切れです",
        "一時的に在庫切れ",
        "入荷時期は未定です",
        "この商品は現在お取り扱いできません",
        "この商品は、現在お取り扱いできません",
        "現在お取り扱いできません",
        "再入荷予定は立っておりません",
    )
    for pattern in patterns:
        if pattern in combined_text:
            return "BuyBoxなし"

    return ""


async def detect_unsupported_direct_purchase_ui(page) -> str:
    """Return a reason for a Buy Box that cannot use normal Buy Now.

    Amazon sometimes replaces the normal ``#buy-now-button`` with
    ``購入して配送に追加``.  This joins an existing scheduled delivery and is
    not equivalent to an ordinary immediate purchase, so it is never a
    sourcing candidate.
    """
    normal_buy_now = page.locator("#buy-now-button")
    try:
        if await normal_buy_now.count() > 0 and await normal_buy_now.first.is_visible(timeout=500):
            return ""
    except Exception:
        pass

    special_controls = page.locator(
        "#add-to-delivery-desktop-button, "
        "input[title*='配送に追加'], "
        "input[aria-label*='配送に追加']"
    )
    try:
        for index in range(await special_controls.count()):
            if await special_controls.nth(index).is_visible(timeout=500):
                return "購入UIが「購入して配送に追加」のため対象外（今すぐ買うではありません）"
    except Exception:
        pass
    return ""


async def select_one_time_purchase(page) -> bool:
    """Select Amazon's ordinary one-time purchase BuyBox when it is available.

    Some Amazon product pages render the furusato-tax or Subscribe & Save
    accordion as the initially active purchase option.  Reading that option
    would return the wrong price, stock, and purchase controls.  Amazon gives
    the regular purchase option a stable accordion-row name even when the
    visible Japanese copy changes, so prefer that structural selector.

    Returns ``True`` only when the active option was changed.  A missing or
    hidden ordinary-purchase row is deliberately a no-op: the existing BuyBox
    / all-offers decision remains responsible for such products.
    """
    rows = page.locator(
        "#buybox [data-a-accordion-row-name='newAccordionRow'], "
        "#desktop_buybox [data-a-accordion-row-name='newAccordionRow'], "
        "[data-a-accordion-row-name='newAccordionRow']"
    )

    try:
        row_count = await rows.count()
    except Exception:
        return False

    for index in range(row_count):
        row = rows.nth(index)
        header = row.locator(".a-accordion-row-a11y").first
        try:
            if not await header.is_visible(timeout=500):
                continue
            if ("a-accordion-active" in ((await row.get_attribute("class")) or "")
                    or await header.get_attribute("aria-expanded", timeout=500) == "true"):
                return False
            radio = header.locator(".a-accordion-radio").first
            radio_class = ((await radio.get_attribute("class", timeout=500)) or "") if await radio.count() else ""
            if "a-icon-radio-active" in radio_class:
                return False

            await click_force(header)
            await page.wait_for_timeout(750)
            print("amazon_purchase_option selected=one_time")
            return True
        except Exception:
            continue
    return False


async def get_selected_new_buybox_row(page):
    """Return the currently selected ordinary-purchase accordion row.

    Amazon's book pages can keep a used or collector offer in a sibling
    accordion.  Reading their shared ``#buyBoxAccordion`` parent mixes that
    inactive text into the new BuyBox.  Prefer the active normal-purchase row
    and use the parent BuyBox only on pages without this accordion structure.
    """
    rows = page.locator(
        "#buybox [data-a-accordion-row-name='newAccordionRow'], "
        "#desktop_buybox [data-a-accordion-row-name='newAccordionRow'], "
        "[data-a-accordion-row-name='newAccordionRow']"
    )
    first_visible = None
    try:
        row_count = await rows.count()
    except Exception:
        row_count = 0

    for index in range(row_count):
        row = rows.nth(index)
        try:
            if not await row.is_visible(timeout=500):
                continue
            if first_visible is None:
                first_visible = row
            row_class = (await row.get_attribute("class")) or ""
            if "a-accordion-active" in row_class:
                return row
            header = row.locator(".a-accordion-row-a11y").first
            header_expanded = ((await header.get_attribute("aria-expanded", timeout=500)) or "") if await header.count() else ""
            if header_expanded.lower() == "true":
                return row
            radio = header.locator(".a-accordion-radio").first
            radio_class = ((await radio.get_attribute("class", timeout=500)) or "") if await radio.count() else ""
            if (
                "a-accordion-active" in row_class
                or header_expanded.lower() == "true"
                or "a-icon-radio-active" in radio_class
            ):
                return row
        except Exception:
            continue

    return first_visible


async def buybox_seller_id(root) -> str:
    """Read a stable seller ID, never infer identity from a display name."""
    seller = root.locator("#sellerProfileTriggerId").first
    if await seller.count() == 0:
        return ""
    href = str((await seller.get_attribute("href")) or "")
    ids = parse_qs(urlsplit(href).query).get("seller", [])
    return ids[0] if len(ids) == 1 and re.fullmatch(r"[A-Z0-9]{5,32}", ids[0]) else ""


async def buybox_has_amazon_fulfiller(root) -> bool:
    """Inspect only this offer's dedicated fulfillment field, including collapsed text."""
    field = root.locator("#fulfillerInfoFeature_feature_div").first
    if await field.count() == 0:
        return False
    text = await safe_inner_text(field)
    if not text:
        # Prime's inner controls are collapsed while the normal row is
        # selected. Read this exact field without selecting/registering Prime.
        text = str((await field.text_content(timeout=2000)) or "").strip()
    normalized = re.sub(r"\s+", "", text)
    # Collapsed markup repeats the same label/value for accessibility. Reject
    # Amazon-prefixed merchant names rather than treating them as Amazon.
    return bool(re.fullmatch(r"(?:(?:出荷元)?Amazon(?:\.co\.jp)?)+", normalized, re.I))


async def read_matching_prime_buybox_price(page, regular_buybox) -> Optional[dict[str, int]]:
    """Read an explicit Prime deal only for the same new, Amazon-shipped seller.

    Logged-out Prime upsell rows omit stock, delivery and purchase controls.
    Keep the ordinary row for those checks and use the displayed member price
    only after matching seller IDs and both dedicated fulfillment fields.
    No registration, sign-in, coupon or purchase button is pressed.
    """
    try:
        rows = page.locator(
            "#buybox [data-a-accordion-row-name='primeSavingsUpsellAccordionRow'], "
            "#desktop_buybox [data-a-accordion-row-name='primeSavingsUpsellAccordionRow'], "
            "[data-a-accordion-row-name='primeSavingsUpsellAccordionRow']"
        )
        row_count = await rows.count()
        if row_count == 0 or regular_buybox is None:
            return None
        if await regular_buybox.get_attribute("data-a-accordion-row-name") != "newAccordionRow":
            # A generic parent could match the Prime row's own seller/shipper
            # instead of a separate normal offer. Never use that self-match.
            return None
        if not is_eligible_buybox_condition_text(await safe_inner_text(regular_buybox)):
            return None
        regular_seller = await buybox_seller_id(regular_buybox)
        if not regular_seller or not await buybox_has_amazon_fulfiller(regular_buybox):
            return None
        for index in range(row_count):
            row = rows.nth(index)
            header = row.locator(".a-accordion-row-a11y").first
            if await header.count() == 0 or not await header.is_visible(timeout=500):
                continue
            if not is_eligible_buybox_condition_text(await safe_inner_text(header)):
                continue
            if await buybox_seller_id(row) != regular_seller:
                continue
            if not await buybox_has_amazon_fulfiller(row):
                continue
            # Never use unit prices, crossed-out prices, savings percentages
            # or amounts from the ordinary/Subscribe & Save sibling rows.
            price = 0
            for selector in (".apex-pricetopay-value .a-price-whole",
                             ".apex-pricetopay-value .a-offscreen",
                             ".apex-pricetopay-accessibility-label"):
                value = row.locator(selector).first
                if await value.count() == 0:
                    continue
                text = await safe_inner_text(value)
                price = parse_price(text) if selector.endswith(".a-price-whole") else parse_yen_price(text)
                if price > 0:
                    break
            if price > 0:
                # An absent member-points field is unknown: use zero rather
                # than incorrectly crediting the non-sale price's points.
                return {"price": price, "point": await parse_point(row)}
    except Exception:
        # Missing/changed Prime markup must not break the normal checker.
        return None
    return None


async def read_buybox_info(page) -> dict[str, Any]:
    result = {
        "in_text": "",
        "price": 0,
    }

    root = await get_selected_new_buybox_row(page)
    if root is None:
        # Delivery alternatives must belong to this offer, never the entire page.
        root = page.locator("#buybox")

    try:
        if await root.count() == 0:
            return result
    except Exception:
        return result

    # ``すべて見る`` is expanded only inside the selected row.  This preserves
    # hidden details such as shipping and seller information without importing
    # text from the inactive used/collector rows.
    await expand_see_more(root, page)

    result["in_text"] = await safe_inner_text(root)
    result["price"] = await get_price_from_locator(root)
    prime = await read_matching_prime_buybox_price(page, root)
    if prime is not None:
        result.update(price=prime["price"], price_source="prime_member", prime_point=prime["point"])

    return result


async def has_used_only_buybox(page) -> bool:
    """Return whether the visible purchase box is a used-item BuyBox.

    Recent Amazon product pages can render a used BuyBox outside the
    ``.a-box-group`` structure.  In that layout ``read_buybox_info`` has no
    primary group, while the generic core-price selector still exposes the
    used price.  That price must never be used as a new-item sourcing price.
    """
    used_text = "\n".join(
        filter(
            None,
            [
                await get_first_text(page, "#usedBuySection"),
                await get_first_text(page, "#usedbuyBox"),
            ],
        )
    )
    if "中古" in used_text:
        return True

    buybox_text = "\n".join(
        filter(
            None,
            [
                await get_first_text(page, "#buybox"),
                await get_first_text(page, "#desktop_buybox"),
            ],
        )
    )
    return "中古商品" in buybox_text and not is_explicit_new_offer_text(buybox_text)


def delivery_within_one_week(text: str) -> bool:
    """Return whether Amazon's displayed delivery promise is no later than 7 days."""
    normalized = re.sub(r"\s+", "", text or "")
    if any(word in normalized for word in ("本日", "今日", "明日", "翌日")):
        return True

    delivery_date = delivery_promise_end_date(normalized)
    if not delivery_date:
        return False

    diff_days = calc_diff_days(*delivery_date)
    return diff_days is not None and 0 <= diff_days <= 7


async def open_all_offers(page) -> None:
    """Open Amazon's all-offers panel and load its currently available pages."""
    await _safety.check_human_verification_async(page)
    ingress = page.locator("#aod-ingress-link")
    if await ingress.count() == 0:
        # Products without a BuyBox use a normal offer-listing link instead
        # of the dynamic AOD ingress.  It redirects to the same AOD layout.
        ingress = page.locator("a[href*='/gp/offer-listing/']").first
    if await ingress.count() == 0:
        return

    try:
        await click_force(ingress.first)
        offers = page.locator("#aod-offer-list #aod-offer")
        await offers.first.wait_for(state="visible", timeout=30000)
    except Exception as exc:
        await _safety.check_human_verification_async(page)
        raise RuntimeError("Amazon全出品の読み込み未完了（一覧の初期表示に失敗）。再確認が必要です。") from exc

    # ``すべての出品`` is a virtual scroller on some product pages.  Check the
    # entire advertised offer list before choosing a candidate.
    expected_count = 0
    total = page.locator("#aod-total-offer-count").first
    try:
        expected_count = int(((await total.get_attribute("value", timeout=500)) or "0").strip()) if await total.count() else 0
    except (TypeError, ValueError):
        pass

    while expected_count <= 0 or await offers.count() < expected_count:
        await _safety.check_human_verification_async(page)
        more = page.locator("#aod-show-more-offers")
        try:
            before = await offers.count()
            if await more.count() and await more.first.is_visible(timeout=500):
                await click_force(more.first)
            else:
                scroller = page.locator("#all-offers-display-scroller").first
                if await scroller.count() == 0 or not await scroller.is_visible(timeout=500):
                    break
                await scroller.evaluate(
                    "element => { element.scrollTop = element.scrollHeight; "
                    "element.dispatchEvent(new Event('scroll', { bubbles: true })); }"
                )
            # Return immediately on progress, but allow slow network responses
            # 15 seconds before classifying the list as incomplete.
            await page.wait_for_function(
                "before => document.querySelectorAll('#aod-offer-list #aod-offer').length > before",
                arg=before, timeout=15000, polling=250,
            )
            try:
                expected_count = int(((await total.get_attribute("value", timeout=500)) or "0").strip()) if await total.count() else 0
            except (TypeError, ValueError):
                pass
        except Exception:
            break

    loaded_count = await offers.count()
    await _safety.check_human_verification_async(page)
    if expected_count <= 0 or loaded_count < expected_count:
        # A partial list cannot establish the cheapest eligible offer or
        # prove that no eligible offer exists. Let the caller record a
        # system error instead of a completed business decision.
        raise RuntimeError(
            f"Amazon全出品の読み込み未完了（取得 {loaded_count}件 / "
            f"総件数 {expected_count if expected_count > 0 else '不明'}）。再確認が必要です。"
        )

    # Card containers can appear before their contents. Do not inspect empty
    # skeletons and remember them as permanently ineligible offers.
    try:
        await page.wait_for_function(
            """() => [...document.querySelectorAll('#aod-offer-list #aod-offer')].every(
                card => card.innerText.trim() && card.querySelector('#aod-offer-shipsFrom')
                && card.querySelector('#aod-offer-price, .a-price'))""",
            timeout=15000, polling=250,
        )
    except Exception as exc:
        raise RuntimeError("Amazon全出品の読み込み未完了（出品内容が未表示）。再確認が必要です。") from exc


async def get_aod_offer_price(offer) -> int:
    """Keep price priority without waiting for absent optional price layouts.

    Called only after open_all_offers has waited for the cards to load. If no
    usable price is present yet, retain the old waiting/fallback path instead
    of prematurely treating a partially rendered card as an ineligible offer.
    """
    selectors = (
        (".apex-pricetopay-value .a-price-whole", parse_price),
        (".apex-pricetopay-accessibility-label", parse_yen_price),
        ("#aod-offer-price", parse_yen_price),
    )
    try:
        for selector, parser in selectors:
            field = offer.locator(selector).first
            if await field.count() == 0:
                continue
            price = parser(await safe_inner_text(field))
            if price > 0:
                return price
    except Exception:
        pass  # Retry through the established read path on a changing DOM.

    for selector, parser in selectors:
        price = parser(await safe_inner_text(offer.locator(selector).first))
        if price > 0:
            return price
    return 0


_AOD_DELIVERY_FIELDS = "[data-csa-c-delivery-price], [data-csa-c-delivery-time]"
_AOD_FEE = re.compile(r"有料|[￥¥]\s*[\d,]+|[\d,]+\s*円")
_AOD_DELIVERY_SNAPSHOT = """nodes => nodes.map(n => ({
    price: n.getAttribute('data-csa-c-delivery-price') || '',
    type: n.getAttribute('data-csa-c-delivery-type') || '',
    time: n.getAttribute('data-csa-c-delivery-time') || '',
    condition: n.getAttribute('data-csa-c-delivery-condition') || '',
    text: (n.textContent || '').trim().slice(0, 320)
}))"""


def aod_delivery_promise(options, offer_text: str) -> str:
    """Choose a promise within one offer; never infer a free option from a fast date."""
    free = [opt for opt in options if opt["price"].strip() == "無料"]
    if not free:
        return ""
    regular = free[0]["time"].strip()
    fastest = [opt for opt in options if "最も早い" in (opt["price"] + opt["type"])
               or re.match(r"\s*(?:または\s*)?最も早い配送", opt["text"])]
    if fastest:
        # Amazon uses the price attribute for the *label* "最も早い" as well.
        # Such a delivery estimate is not itself proof that express is free.
        labels = [f"無料配送 {regular}"]
        for opt in fastest:
            if (not opt["time"] or opt["price"].strip() not in {"最も早い", "無料", ""}
                    or _AOD_FEE.search(opt["text"] + " " + opt.get("condition", ""))):
                continue
            labels.append(f"最も早い配送 {opt['time']}")
        # Use only these structured rows: unrelated dates, countdowns or
        # an explicitly paid express option in the card must not leak back in.
        return earlier_labelled_delivery(" | ".join(labels)) or regular
    # A paid structured option without a label must not be reintroduced as
    # "fastest" by the legacy visible-text fallback.
    if any(opt["price"].strip() not in {"無料", ""} for opt in options):
        return regular
    # Older layouts supply the second promise only in the visible message.
    for clause in re.findall(r"最も早い配送[^\n|／]{0,100}", offer_text):
        if _AOD_FEE.search(clause):
            return regular
    return (earlier_labelled_delivery(offer_text) or earlier_labelled_delivery(regular)
            or regular or offer_text)


async def read_lowest_amazon_fulfilled_offer(page, quantity: int = 1) -> Optional[dict[str, Any]]:
    """Find the lowest-priced AOD offer Amazon can ship free within one week.

    The offer panel is used because the BuyBox can be a merchant-fulfilled
    seller even though an orderable Amazon-fulfilled offer exists below it.
    """
    await open_all_offers(page)
    offers = page.locator("#aod-offer-list #aod-offer")
    candidates: list[dict[str, Any]] = []

    for position in range(await offers.count()):
        offer = offers.nth(position)
        try:
            ships_from = re.sub(r"\s+", " ", await safe_inner_text(offer.locator("#aod-offer-shipsFrom").first)).strip()
            if is_amazon_delivery_origin_offer_text(ships_from) or not re.match(r"^出荷元\s*", ships_from):
                continue
            ships_from = re.sub(r"^出荷元\s*", "", ships_from)
            if ships_from not in {"Amazon", "Amazon.co.jp"}:
                continue

            # Prefer the dedicated visible price-to-pay element.  Its
            # accessibility label may begin with a discount percentage, e.g.
            # "6パーセントの割引で￥2,500", so it must be parsed by yen mark
            # rather than by its first number.
            price = await get_aod_offer_price(offer)
            offer_text = await safe_inner_text(offer)
            options = await offer.locator(_AOD_DELIVERY_FIELDS).evaluate_all(_AOD_DELIVERY_SNAPSHOT)
            delivery_time = aod_delivery_promise(options, offer_text)
            if (
                # AOD cards can omit the condition label.  As with the Buy
                # Box, accept an unmarked offer and reject only explicit
                # used/refurbished conditions.
                not is_eligible_buybox_condition_text(offer_text)
                or price <= 0
                or not delivery_within_one_week(delivery_time)
            ):
                continue

            add_button = offer.locator("input[name='submit.addToCart']").first
            if await add_button.count() == 0:
                continue
            action = await add_button.locator("xpath=ancestor::*[@data-aod-atc-action][1]").get_attribute("data-aod-atc-action")
            index_match = re.search(r'"offerIndex"\s*:\s*(\d+)', action or "")
            max_qty_match = re.search(r'"maxQty"\s*:\s*(\d+)', action or "")
            max_qty = int(max_qty_match.group(1)) if max_qty_match else 1
            minimum_order_quantity = minimum_order_quantity_from_offer_text(offer_text, action)
            if max_qty < quantity:
                continue

            seller = re.sub(r"\s+", " ", await safe_inner_text(offer.locator("#aod-offer-soldBy").first)).strip()
            candidates.append({
                "price": price,
                "offer_index": int(index_match.group(1)) if index_match else position,
                "max_qty": max_qty,
                "minimum_order_quantity": minimum_order_quantity,
                "ships_from": ships_from,
                "seller": re.sub(r"^販売元\s*", "", seller),
                "delivery": delivery_time,
            })
        except Exception:
            continue

    return min(candidates, key=lambda item: item["price"]) if candidates else None


async def create_amazon_page(*, start_minimized: bool = False, browser_mode: str = "chrome") -> tuple[Any, Any, Any, Any]:
    if browser_mode not in {"chrome", "shell"}:
        raise ValueError("browser_mode must be chrome or shell")
    playwright = await async_playwright().start()
    launch_args = [
        "--disable-blink-features=AutomationControlled",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if start_minimized:
        launch_args.append("--start-minimized")
    browser = None
    try:
        if browser_mode == "shell":
            # Same bundled headless-shell engine as the read-only comparison.
            browser = await playwright.chromium.launch(headless=True)
        else:
            browser = await playwright.chromium.launch(channel="chrome", headless=False, args=launch_args)
        context = await browser.new_context(
            viewport={"width": 1280, "height": 900}, locale="ja-JP",
            **({"service_workers": "block"} if browser_mode == "shell" else {}),
        )
        page = await context.new_page()
    except BaseException:
        try:
            if browser is not None:
                await browser.close()
        finally:
            await playwright.stop()
        raise
    return playwright, browser, context, page


async def close_amazon_page(playwright, browser, context, page) -> None:
    try:
        if page is not None:
            await page.close()
    except Exception:
        pass

    try:
        if context is not None:
            await context.close()
    except Exception:
        pass

    try:
        if browser is not None:
            await browser.close()
    except Exception:
        pass

    try:
        if playwright is not None:
            await playwright.stop()
    except Exception:
        pass


async def capture_main_image(page, asin: str) -> dict:
    """Read the selected main image only. No extra navigation or image download."""
    result = {"amazon_main_image_url": "", "amazon_main_image_error": "main_image_unavailable",
              "amazon_main_image_checked_at": datetime.now(timezone.utc).isoformat(),
              "amazon_main_image_verified_asin": asin}
    if extract_asin(str(page.url)) != asin:
        return {}  # Neither a redirect nor an unverified page is this product.
    try:
        candidates = await page.evaluate("""asin => {
            const selectedAsin = document.querySelector('#ASIN')?.value;
            if (selectedAsin && selectedAsin.trim().toUpperCase() !== asin) return [];
            const image = document.querySelector('#landingImage, #imgBlkFront, #ebooksImgBlkFront');
            if (!image) return [];
            let dynamic = {};
            try { dynamic = JSON.parse(image.getAttribute('data-a-dynamic-image') || '{}'); } catch (_) {}
            const urls = Object.entries(dynamic).sort((a,b) =>
                ((b[1]?.[0] || 0)*(b[1]?.[1] || 0))-((a[1]?.[0] || 0)*(a[1]?.[1] || 0))).map(x => x[0]);
            return [image.getAttribute('data-old-hires'), ...urls, image.currentSrc, image.src];
        }""", asin)
        for value in candidates or []:
            url = str(value or "").strip()
            try:
                parts = urlsplit(url)
                valid = (parts.scheme == "https" and parts.hostname in {
                        "m.media-amazon.com", "images-na.ssl-images-amazon.com",
                        "images-fe.ssl-images-amazon.com", "images-eu.ssl-images-amazon.com"}
                        and not parts.username and not parts.password and parts.port in (None, 443)
                        and parts.path.startswith("/images/") and not parts.fragment and len(url) <= 2048)
            except ValueError:
                valid = False
            if valid:
                result.update(amazon_main_image_url=url, amazon_main_image_error="")
                break
    except Exception:
        result["amazon_main_image_error"] = "main_image_read_failed"
    return result


async def check_amazon_one(
    asin: str,
    page=None,
    page_timeout_ms: int = 60000,
    settle_timeout_ms: int = 1000,
    debug_html: bool = False,
    *,
    offer_trace: Optional[dict] = None,
) -> dict[str, Any]:
    asin = asin.strip().upper()
    # Only the price worker opts in. Keep transient text out of the listing
    # result and never re-read a page after it has switched to another offer.
    if offer_trace is not None:
        offer_trace.clear()

    result = {
        "asin": asin,
        "title": "",
        "amazon_price": None,
        "amazon_point": 0,
        "available_qty": None,
        "minimum_order_quantity": None,
        "gift_available": None,
        "shipping_status": "",
        "business_ng": False,
        "system_error": False,
        "ng_reason": "",
        "checked_at": now_dt(),
        "page_needs_reset": False,
        "amazon_confirmation_waiting": False,
        "defer_retry_seconds": 0,
        "skip_product_persistence": False,
    }

    own_page = page is None
    playwright = None
    browser = None
    context = None

    try:
        if own_page:
            playwright, browser, context, page = await create_amazon_page()

        try:
            url = build_amazon_product_url(asin)
            print(f"Amazon確認開始: {url}")

            body = ""
            for confirmation_attempt in range(1, AMAZON_CONFIRMATION_RETRY_LIMIT + 1):
                await page.goto(url, wait_until="domcontentloaded", timeout=page_timeout_ms)
                await page.wait_for_timeout(settle_timeout_ms)
                await _safety.check_human_verification_async(page)
                body = await get_first_text(page, "body")
                current_url = str(getattr(page, "url", "") or "")
                if not is_amazon_confirmation_page(current_url, body):
                    break

                # ← この位置でボタンを探して押下する
                continue_button = page.locator(
                    'form[action="/errors_page/validateCaptcha"] button[type="submit"]'
                )

                await continue_button.wait_for(state="visible", timeout=5_000)

                async with page.expect_navigation(wait_until="domcontentloaded"):
                    await continue_button.click()

                print(
                    "amazon_confirmation_page "
                    f"asin={asin} attempt={confirmation_attempt}/{AMAZON_CONFIRMATION_RETRY_LIMIT} "
                    "action=clicked"
                )

                # 現行どおり、元の商品URLを再度開いて確認するならここで次の周回へ
                if confirmation_attempt < AMAZON_CONFIRMATION_RETRY_LIMIT:
                    await page.wait_for_timeout(AMAZON_CONFIRMATION_RETRY_WAIT_MS)
                    continue

                result["system_error"] = True
                result["amazon_confirmation_waiting"] = True
                result["defer_retry_seconds"] = AMAZON_CONFIRMATION_RETRY_AFTER_SECONDS
                result["skip_product_persistence"] = True
                result["ng_reason"] = (
                    "Amazon確認待ち: ショッピング継続確認画面が5回続いたため、"
                    "15分後の巡回で再試行"
                )
                result["current_url"] = current_url
                return result

            if "下に表示されている文字を入力してください" in body:
                raise _safety.HumanVerificationRequired()

            if not await verify_product_identity(page, asin, result):
                return result

            # Amazon can initially activate a furusato-tax or Subscribe &
            # Save accordion for the same ASIN.  Always inspect the regular
            # one-time purchase row before reading price, stock, or BuyBox
            # eligibility.
            if await select_one_time_purchase(page):
                body = await get_first_text(page, "body")

            if not await verify_product_identity(page, asin, result):
                return result

            result["title"] = await get_title(page)
            result.update(await capture_main_image(page, asin))

            out_of_stock_text = await get_first_text(page, "#outOfStock")
            if "この商品の再入荷予定は立っておりません" in out_of_stock_text:
                result["business_ng"] = True
                result["ng_reason"] = "再入荷予定なし"
                result["shipping_status"] = "NG"
                return result

            unsupported_purchase_ui_reason = await detect_unsupported_direct_purchase_ui(page)
            if unsupported_purchase_ui_reason:
                result["business_ng"] = True
                result["system_error"] = False
                result["ng_reason"] = unsupported_purchase_ui_reason
                result["amazon_price"] = None
                result["available_qty"] = None
                result["gift_available"] = False
                result["shipping_status"] = "NG"
                return result

            buy_info = await read_buybox_info(page)
            if offer_trace is not None:
                offer_trace.update(buybox=buy_info["in_text"], source="buybox")

            if not buy_info["in_text"]:
                # A product page can omit the BuyBox entirely while still
                # exposing an orderable Amazon-fulfilled offer in AOD.  Check
                # that panel before classifying this as a BuyBox fetch error.
                lowest_offer = await read_lowest_amazon_fulfilled_offer(page)
                if lowest_offer is not None:
                    result["amazon_price"] = lowest_offer["price"]
                    result["amazon_point"] = await parse_point(page)
                    result["available_qty"] = lowest_offer["max_qty"]
                    apply_minimum_order_block(result, lowest_offer.get("minimum_order_quantity"))
                    result["gift_available"] = True
                    result["shipping_status"] = f"Amazon発送最安: {lowest_offer['delivery']}"
                    result["selected_offer"] = lowest_offer
                    log_shipping_evidence(asin, lowest_offer['delivery'], "OK", "Amazon発送最安", "offer")
                    return result

                # ``#corePriceDisplay_desktop_feature_div`` is also present
                # for a used-only BuyBox.  Do this after the AOD lookup so a
                # separately labelled new Amazon-fulfilled offer can still be
                # selected, but before any generic price fallback runs.
                if await has_used_only_buybox(page):
                    result["business_ng"] = True
                    result["system_error"] = False
                    result["ng_reason"] = "新品BuyBoxなし（中古品のみ）"
                    result["shipping_status"] = "NG"
                    result["amazon_price"] = None
                    result["amazon_point"] = await parse_point(page)
                    result["available_qty"] = None
                    result["gift_available"] = False
                    return result

                selector_diagnostics = await collect_selector_diagnostics(page)
                diagnostics_map = {
                    item["selector"]: item for item in selector_diagnostics
                }
                print("BuyBox取得失敗 diagnostics:")
                for item in selector_diagnostics:
                    preview = re.sub(r"\s+", " ", item["text"] or "")[:120]
                    print(
                        f"  {item['selector']}: count={item['count']} text={preview}"
                    )

                if debug_html:
                    debug_path = await save_debug_html(page, asin)
                    if debug_path is not None:
                        print(f"debug_html saved: {debug_path}")

                availability_text = diagnostics_map.get("#availability", {}).get(
                    "text", ""
                )
                merchant_info_text = diagnostics_map.get("#merchant-info", {}).get(
                    "text", ""
                )
                if offer_trace is not None:
                    offer_trace.update(source="fallback", merchant=merchant_info_text,
                                       availability=availability_text)
                buybox_text = diagnostics_map.get("#buybox", {}).get("text", "")
                desktop_buybox_text = diagnostics_map.get("#desktop_buybox", {}).get(
                    "text", ""
                )
                add_to_cart_text = diagnostics_map.get("#addToCart", {}).get("text", "")
                add_to_cart_count = diagnostics_map.get("#addToCart", {}).get(
                    "count", 0
                )
                buy_now_count = diagnostics_map.get("#buy-now-button", {}).get(
                    "count", 0
                )
                add_to_cart_is_offer_link = "すべての出品を見る" in add_to_cart_text
                has_purchase_button = buy_now_count > 0 or (
                    add_to_cart_count > 0 and not add_to_cart_is_offer_link
                )
                fallback_text = "\n".join(
                    filter(
                        None,
                        [
                            body,
                            out_of_stock_text,
                            availability_text,
                            merchant_info_text,
                            buybox_text,
                            desktop_buybox_text,
                            add_to_cart_text,
                        ],
                    )
                )
                fallback_price = int(buy_info["price"] or 0)
                if fallback_price <= 0:
                    fallback_price = await get_alt_price_from_buybox(page)
                if fallback_price <= 0:
                    fallback_price = await get_price_from_selector(
                        page, "#corePriceDisplay_desktop_feature_div"
                    )
                fallback_qty, minimum_order_quantity = await get_quantity_dropdown_details(page)
                if fallback_qty is None:
                    fallback_qty = parse_available_qty(fallback_text)
                apply_minimum_order_block(result, minimum_order_quantity)
                fallback_point = await parse_point(page)
                offer_listing_only = (
                    "すべての出品を見る" in buybox_text
                    or "すべての出品を見る" in desktop_buybox_text
                    or add_to_cart_is_offer_link
                )
                missing_core_purchase_info = (
                    fallback_price <= 0
                    and not availability_text
                    and not merchant_info_text
                    and buy_now_count <= 0
                )
                unavailable_reason = await detect_buybox_unavailable_reason(page, body)
                if unavailable_reason:
                    result["business_ng"] = True
                    result["ng_reason"] = unavailable_reason
                    result["shipping_status"] = "NG"
                    result["amazon_price"] = fallback_price if fallback_price > 0 else None
                    result["amazon_point"] = fallback_point
                    result["available_qty"] = fallback_qty
                    result["gift_available"] = is_gift_or_amazon_official(fallback_text) if fallback_text else None
                elif offer_listing_only and missing_core_purchase_info:
                    result["business_ng"] = True
                    result["system_error"] = False
                    result["ng_reason"] = "BuyBoxなし"
                    result["shipping_status"] = "NG"
                    result["amazon_price"] = None
                    result["amazon_point"] = fallback_point
                    result["available_qty"] = None
                    result["gift_available"] = False
                elif has_purchase_button or fallback_price > 0:
                    result["amazon_price"] = fallback_price if fallback_price > 0 else None
                    result["amazon_point"] = fallback_point
                    result["available_qty"] = fallback_qty
                    result["gift_available"] = is_gift_or_amazon_official(fallback_text) if fallback_text else None
                    result["shipping_status"] = availability_text or result["shipping_status"]
                else:
                    result["system_error"] = True
                    result["ng_reason"] = "BuyBox取得失敗"
                return result

            in_text = buy_info["in_text"]
            price = int(buy_info["price"] or 0)

            # A merchant-fulfilled or non-gift BuyBox can hide a valid FBA
            # offer.  Only inspect the all-offers panel in that case; keep a
            # valid Amazon-fulfilled BuyBox as-is.
            needs_offer_fallback = (
                not is_eligible_buybox_condition_text(in_text)
                or "ギフト" not in in_text
                or not is_amazon_fulfilled_offer_text(in_text)
            )
            if needs_offer_fallback:
                if offer_trace is not None:
                    offer_trace["tried_all_offers"] = True
                lowest_offer = await read_lowest_amazon_fulfilled_offer(page)
                if lowest_offer is not None:
                    result["amazon_price"] = lowest_offer["price"]
                    result["amazon_point"] = await parse_point(page)
                    result["available_qty"] = lowest_offer["max_qty"]
                    apply_minimum_order_block(result, lowest_offer.get("minimum_order_quantity"))
                    # Amazon fulfillment is the approved fallback condition.
                    # gift_available is the existing downstream eligibility
                    # flag, not a literal assertion that the offer card shows
                    # the word "ギフト".
                    result["gift_available"] = True
                    result["shipping_status"] = f"Amazon発送最安: {lowest_offer['delivery']}"
                    result["selected_offer"] = lowest_offer
                    return result

            status_error = judge_basic_ng(in_text, body)
            if not is_eligible_buybox_condition_text(in_text):
                status_error = status_error or "新品条件を確認できません"
            if not is_amazon_fulfilled_offer_text(in_text):
                status_error = status_error or "Amazon発送を確認できません"
            if status_error:
                result["business_ng"] = True
                result["ng_reason"] = status_error

            selected_buybox = await get_selected_new_buybox_row(page)
            qty, minimum_order_quantity = await get_quantity_dropdown_details(
                page,
                root=selected_buybox if selected_buybox is not None else page.locator("#buybox"),
            )
            if qty is None:
                qty = parse_available_qty(in_text)
            apply_minimum_order_block(result, minimum_order_quantity)
            shipping_status, shipping_message = parse_shipping_status(in_text)
            log_shipping_evidence(asin, in_text, shipping_status, shipping_message)

            if shipping_status != "OK":
                result["business_ng"] = True
                result["ng_reason"] = result["ng_reason"] or shipping_message

            if buy_info.get("price_source") == "prime_member":
                point = int(buy_info.get("prime_point") or 0)
                result["price_source"] = "prime_member"
                print(f"amazon_price_source asin={asin} source=prime_member price={price}")
            else:
                point = await parse_point(page)
                alt_price = await get_alt_price_from_buybox(page)
                if alt_price > 0:
                    price = alt_price
                    if offer_trace is not None:
                        offer_trace["source"] = "buybox_alt"

            if price <= 0:
                result["system_error"] = True
                result["ng_reason"] = result["ng_reason"] or "価格取得失敗"

            result["amazon_price"] = price if price > 0 else None
            result["amazon_point"] = point
            result["available_qty"] = qty
            result["gift_available"] = is_gift_or_amazon_official(in_text, body)
            result["shipping_status"] = shipping_message

            return result

        except Exception as e:
            # A challenge can replace a product/AOD page while waiting for it.
            if isinstance(e, _safety.HumanVerificationRequired):
                return _safety.block_verification_result(result)
            try:
                await _safety.check_human_verification_async(page)
            except _safety.HumanVerificationRequired:
                return _safety.block_verification_result(result)
            except Exception:
                pass
            result["system_error"] = True
            result["ng_reason"] = str(e)
            if not own_page:
                result["page_needs_reset"] = True
            return result

    finally:
        if page is not None:
            try:
                await _safety.check_human_verification_async(page)
            except _safety.HumanVerificationRequired:
                _safety.block_verification_result(result)
            except Exception:
                pass
        if own_page:
            await close_amazon_page(playwright, browser, context, page)


def save_to_db(data: dict[str, Any]) -> None:
    if data.get("skip_product_persistence"):
        print(
            "amazon_products save: skipped "
            f"asin={data.get('asin')} reason={data.get('ng_reason', '')}"
        )
        return

    data = dict(data)
    jan_code = re.sub(r"\D", "", str(data.get("jan_code") or data.get("ean") or ""))
    check_total = sum(int(digit) * (3 if position % 2 else 1) for position, digit in enumerate(jan_code[-2::-1], start=1)) if jan_code.isdigit() else -1
    data["jan_code"] = jan_code if len(jan_code) in {8, 12, 13, 14} and (check_total + int(jan_code[-1])) % 10 == 0 else None
    conn = connect_db()

    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO amazon_products (
                    asin,
                    title,
                    amazon_price,
                    amazon_point,
                    available_qty,
                    gift_available,
                    shipping_status,
                    business_ng,
                    system_error,
                    ng_reason,
                    jan_code,
                    checked_at,
                    updated_at
                )
                VALUES (
                    %(asin)s,
                    %(title)s,
                    %(amazon_price)s,
                    %(amazon_point)s,
                    %(available_qty)s,
                    %(gift_available)s,
                    %(shipping_status)s,
                    %(business_ng)s,
                    %(system_error)s,
                    %(ng_reason)s,
                    %(jan_code)s,
                    %(checked_at)s,
                    CURRENT_TIMESTAMP
                )
                ON CONFLICT (asin) DO UPDATE SET
                    title = EXCLUDED.title,
                    amazon_price = EXCLUDED.amazon_price,
                    amazon_point = EXCLUDED.amazon_point,
                    available_qty = EXCLUDED.available_qty,
                    gift_available = EXCLUDED.gift_available,
                    shipping_status = EXCLUDED.shipping_status,
                    business_ng = EXCLUDED.business_ng,
                    system_error = EXCLUDED.system_error,
                    ng_reason = EXCLUDED.ng_reason,
                    jan_code = COALESCE(EXCLUDED.jan_code, amazon_products.jan_code),
                    checked_at = EXCLUDED.checked_at,
                    updated_at = CURRENT_TIMESTAMP
                ;
                """,
                data,
            )

        conn.commit()

    finally:
        conn.close()


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("asin")
    parser.add_argument("--debug-html", action="store_true")
    args = parser.parse_args()

    if not args.asin:
        print("ASINを指定してください。")
        print("例: py price_check_one_asin_db.py B0XXXXXXXX")
        return 2

    asin = args.asin.strip().upper()

    data = await check_amazon_one(asin, debug_html=args.debug_html)

    print("取得結果:")
    for k, v in data.items():
        print(f"{k}: {v}")

    save_to_db(data)

    print("DB保存完了")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
