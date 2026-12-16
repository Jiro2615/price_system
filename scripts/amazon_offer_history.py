"""Price-check evidence only. Never persist a page, address or complete offer card."""
from datetime import date, datetime, timedelta
from pathlib import Path
import re
import time

import psycopg


_PARTY_STOP = re.compile(
    r"[\r\n]|(?:\s+|^)(?:出荷元|販売元|配送元|発送元|無料配送|最も早い配送|お届け先|"
    r"カスタマーサービス|返品|支払い方法|ギフト|詳細を見る|Amazon出品者スコア|"
    r"過去\d+か月間|全期間で|[（(][\d,]+件の評価)"
)
_DAY = re.compile(r"本日|今日|明日|翌日")


def _party(text):
    name = _PARTY_STOP.split(str(text or "").strip(), maxsplit=1)[0].strip()
    if re.search(r"お届け先|届け先|にお届け|場所を更新|https?://|\d{3}-\d{4}|selector_error", name):
        return None
    return name if 0 < len(name) <= 180 else None


def _buybox_parties(text):
    # Never combine a seller from a sibling / used-offer teaser with this price.
    text = re.split(r"Amazonの他の出品者|すべての出品", text, maxsplit=1)[0]
    if re.search(r"(?:^|\s)Amazon\.co\.jp\s*による発送と販売(?=\s|$)", text, re.I):
        return "Amazon.co.jp", "Amazon.co.jp"
    sentence = re.search(r"この商品は[、,]?\s*([^\n]+?)\s*が販売し[、,]?\s*([^\n]+?)\s*が発送します", text)
    if sentence:
        return _party(sentence[1]), _party(sentence[2])
    combined = re.search(r"(?:^|\s)出荷元\s*[/／]\s*販売元\s*[:：]?\s*", text)
    if combined:
        name = _party(text[combined.end():])
        return name, name

    def field(label):
        match = re.search(r"(?:^|\s)" + label + r"\s*[:：]?\s*", text)
        return _party(text[match.end():]) if match else None

    return field("販売元"), field("出荷元")


def _delivery_date(checker, text, checked_at, *, offer):
    # Follow the actual promise chosen by the reader, including the end of
    # a range and the earlier eligible option on a single BuyBox.
    if not text:
        return None
    promise = text if offer else checker.earlier_labelled_delivery(text) or text
    today = checked_at.date()
    end = checker.delivery_promise_end_date(promise, require_delivery_context=not offer)
    if end:
        try:
            year = today.year + int(end < (today.month, today.day))
            return date(year, *end)
        except ValueError:
            return None
    for relative in _DAY.finditer(promise):
        nearby = promise[max(0, relative.start() - 30):relative.end() + 30]
        if offer or re.search(r"配送|お届け|配達|到着", nearby):
            return today + timedelta(days=int(relative.group() in ("明日", "翌日")))
    return None


def describe_offer(checker, data, trace):
    """Reduce the same observation that supplied the saved price to safe fields."""
    if (not data.get("amazon_price") or not isinstance(data.get("checked_at"), datetime)
            or any(data.get(k) for k in ("system_error", "skip_product_persistence",
                                         "amazon_confirmation_waiting", "human_verification_required"))):
        return None
    offer = data.get("selected_offer")
    box = trace.get("buybox") or ""
    if offer:
        if offer.get("price") != data["amazon_price"]:
            return None
        seller = _party(offer.get("seller"))
        origin = _party(offer.get("ships_from"))
        promise = offer.get("delivery") or ""
        source = "all_offers"
        if "buybox" not in trace:
            trigger = "全出品"
        elif not box:
            trigger = "購入欄なし"
        elif not checker.is_eligible_buybox_condition_text(box):
            trigger = "購入欄が新品条件外"
        elif not checker.is_amazon_fulfilled_offer_text(box):
            trigger = "購入欄でAmazon出荷を確認できず"
        else:
            trigger = "購入欄にギフト表記なし"
        reason = trigger + "：Amazon出荷・送料無料・7日以内の候補で最安"
    else:
        source = data.get("price_source") or trace.get("source")
        if not source:
            return None
        seller, origin = _buybox_parties(box or trace.get("merchant") or "")
        promise = re.split(r"Amazonの他の出品者|すべての出品", box or trace.get("availability") or "", maxsplit=1)[0]
        reason = {
            "prime_member": "通常購入と同一販売元・Amazon出荷のPrime会員価格",
            "buybox_alt": "購入欄の別表示価格を優先",
            "buybox": "通常購入欄の表示価格",
            "fallback": "購入欄の情報不足により補完取得した価格",
        }.get(source, "価格の取得経路を特定できず")
        if trace.get("tried_all_offers"):
            reason += "（全出品に該当候補なし）"
    return {
        "seller": seller, "ships_from": origin,
        "delivery_date": _delivery_date(checker, promise, data["checked_at"], offer=bool(offer)),
        "source": source, "selection_reason": reason,
    }


_schema_ready = False
_retry_schema_at = 0.0
_migration = Path(__file__).resolve().parents[1] / "docs/migrations/20261216_amazon_price_offer_history.sql"


def record_offer(cur, data):
    """Write in the existing product transaction. Retries use the same check timestamp."""
    global _schema_ready, _retry_schema_at
    evidence = data.get("offer_observation")
    if not evidence or not data.get("amazon_price") or data.get("system_error") or data.get("skip_product_persistence"):
        return False
    if not _schema_ready:
        if time.monotonic() < _retry_schema_at:
            return False
        cur.execute("SELECT to_regclass('amazon_price_offer_history')")
        if not cur.fetchone()[0]:
            try:
                # Savepoint only during setup: a restricted worker must still
                # save the product and log the selected offer.
                with cur.connection.transaction():
                    cur.execute("SELECT pg_advisory_xact_lock(hashtext('amazon_price_offer_history'))")
                    cur.execute(_migration.read_text(encoding="utf-8"))
            except (psycopg.errors.InsufficientPrivilege, OSError) as exc:
                _retry_schema_at = time.monotonic() + 300
                print(f"PRICE_OFFER 履歴テーブル未作成、ログのみ保存: {type(exc).__name__}")
                return False
        else:
            # Do not cache an uncommitted CREATE: a later rollback could undo it.
            _schema_ready = True
    cur.execute("""
        INSERT INTO amazon_price_offer_history
          (asin, checked_at, amazon_price, seller, ships_from, delivery_date, source,
           selection_reason, business_ng, worker_id, store_code)
        VALUES (%(asin)s, %(checked_at)s, %(amazon_price)s, %(seller)s, %(ships_from)s,
                %(delivery_date)s, %(source)s, %(selection_reason)s, %(business_ng)s,
                %(worker_id)s, %(store_code)s)
        ON CONFLICT (asin, checked_at) DO NOTHING
    """, {**evidence, "asin": data["asin"], "checked_at": data["checked_at"],
          "amazon_price": data["amazon_price"], "business_ng": bool(data.get("business_ng")),
          "worker_id": data.get("worker_id") or None, "store_code": data.get("store_code") or None})
    return True


def recent_offers(cur, asin):
    """Read only. Use the ASIN/time primary key; never initialize tables here."""
    cur.execute("SELECT to_regclass('amazon_price_offer_history')")
    if not cur.fetchone()[0]:
        return []
    cur.execute("""
        SELECT checked_at, store_code, amazon_price, seller, ships_from, delivery_date,
               selection_reason, business_ng
        FROM amazon_price_offer_history WHERE asin = %s
        ORDER BY checked_at DESC LIMIT 30
    """, (asin,))
    return cur.fetchall()


if __name__ == "__main__":
    import argparse
    from db_config import connect_db

    parser = argparse.ArgumentParser(description="ASINの価格チェック履歴を新しい順に最大30件表示")
    parser.add_argument("asin", type=str.upper)
    args = parser.parse_args()
    if not re.fullmatch("[A-Z0-9]{10}", args.asin):
        parser.error("ASINは半角英数字10文字で指定してください")
    with connect_db(options="-c default_transaction_read_only=on -c statement_timeout=5000") as conn:
        with conn.cursor() as cursor:
            rows = recent_offers(cursor, args.asin)
    if not rows:
        print("価格チェックの履歴はまだありません。")
    for at, store, price, seller, origin, delivery, reason, ng in rows:
        print(f"{at}  {store or '店舗指定なし'}  {price:,}円{'（NG）' if ng else ''}  "
              f"販売元: {seller or '未取得'}  出荷元: {origin or '未取得'}  "
              f"配送日: {delivery or '未取得'}  選択理由: {reason}")
