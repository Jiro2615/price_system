"""No Amazon access. Database tests require the disposable loopback fixture."""
from datetime import date, datetime, timedelta
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import amazon_offer_history as history
import price_check_one_asin_db as worker

checker = worker._shared_amazon_checker
NOW = datetime(2026, 12, 16, 5, 56, 25)
DATA = dict(asin="B0D95DBWG7", checked_at=NOW, amazon_price=6977, amazon_point=0,
            business_ng=False, system_error=False, ng_reason="", title="test",
            available_qty=1, gift_available=True, shipping_status="配送OK")


class OfferHistoryTests(unittest.TestCase):
    def describe(self, text, **extra):
        return history.describe_offer(checker, {**DATA, **extra}, {"buybox": text, "source": "buybox"})

    def test_only_selected_offer_not_unqualified_buybox(self):
        item = dict(price=6977, seller="AI電気 Amazon出品者スコアは5つ星中5つ星です （487件の評価）",
                    ships_from="Amazon", delivery="12月20日～21日 月曜日にお届け")
        evidence = self.describe("お届け先 住所\n販売元 別店舗\nすべての出品を見る", selected_offer=item)
        self.assertEqual((evidence["seller"], evidence["ships_from"]), ("AI電気", "Amazon"))
        self.assertEqual(evidence["delivery_date"], date(2026, 12, 21))
        self.assertEqual(evidence["source"], "all_offers")
        self.assertIn("最安", evidence["selection_reason"])
        self.assertNotIn("住所", str(evidence))
        self.assertIsNone(self.describe("", selected_offer={**item, "price": 9800}))

    def test_ordinary_prime_and_delivery_range(self):
        text = ("ギフト\n出荷元\nAmazon\n販売元\nSouth's Choice\n"
                "無料配送 12月25日にお届け または 最も早い配送 12月18日～19日にお届け")
        with patch.object(checker, "date", wraps=date) as clock:
            clock.today.return_value = NOW.date()
            regular = self.describe(text)
            prime = self.describe(text, price_source="prime_member")
        self.assertEqual(regular["seller"], "South's Choice")
        self.assertEqual(regular["ships_from"], "Amazon")
        self.assertEqual(regular["delivery_date"], date(2026, 12, 19))
        self.assertEqual(regular["source"], "buybox")
        self.assertIn("Prime", prime["selection_reason"])

    def test_direct_and_unknown_fields_are_not_inferred_from_unrelated_rows(self):
        for label in ("出荷元 / 販売元 Amazon.co.jp", "Amazon.co.jpによる発送と販売"):
            result = self.describe(label + "\n無料配送 明日お届け")
            self.assertEqual((result["seller"], result["ships_from"]), ("Amazon.co.jp", "Amazon.co.jp"))
            self.assertEqual(result["delivery_date"], NOW.date() + timedelta(days=1))
        result = self.describe("Amazonによるカスタマーサービス\nすべての出品\n販売元 別店舗")
        self.assertIsNone(result["seller"])
        self.assertIsNone(result["ships_from"])
        self.assertIsNone(result["delivery_date"])

    def test_no_price_or_technical_failure_is_not_a_selection(self):
        for flag in ("system_error", "skip_product_persistence", "amazon_confirmation_waiting",
                     "human_verification_required"):
            self.assertIsNone(self.describe("出荷元 Amazon", **{flag: True}))
        self.assertIsNone(self.describe("出荷元 Amazon", amazon_price=None))

    def test_year_rollover(self):
        result = self.describe("無料配送 12月31日～1月2日にお届け")
        self.assertEqual(result["delivery_date"], date(2027, 1, 2))

    def test_fallback_uses_only_the_merchant_and_availability(self):
        result = history.describe_offer(checker, DATA, {
            "source": "fallback", "merchant": "この商品は、ABC 店 が販売し、Amazon.co.jp が発送します。",
            "availability": "明日お届け",
        })
        self.assertEqual((result["seller"], result["ships_from"]), ("ABC 店", "Amazon.co.jp"))
        self.assertEqual(result["delivery_date"], date(2026, 12, 17))


class WorkerCaptureTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_reader_without_buying_or_saving(self):
        page = AsyncMock()
        page.url = checker.build_amazon_product_url(DATA["asin"])
        with (patch.object(checker, "verify_product_identity", return_value=True),
              patch.object(checker._safety, "check_human_verification_async"),
              patch.object(checker, "get_first_text", return_value=""),
              patch.object(checker, "select_one_time_purchase", return_value=False),
              patch.object(checker, "get_title", return_value="test"),
              patch.object(checker, "capture_main_image", return_value={}),
              patch.object(checker, "detect_unsupported_direct_purchase_ui", return_value=""),
              patch.object(checker, "now_dt", return_value=NOW),
              patch.object(checker, "read_buybox_info", return_value={"price": 8888, "in_text": "出荷元 店舗\n販売元 先頭"}),
              patch.object(checker, "parse_point", return_value=0),
              patch.object(checker, "read_lowest_amazon_fulfilled_offer", return_value={
                  "price": 6977, "max_qty": 1, "seller": "選択店", "ships_from": "Amazon",
                  "delivery": "12月21日 月曜日にお届け"})):
            result = await worker.check_amazon_one(DATA["asin"], page=page)
            with (patch.object(checker, "read_buybox_info", return_value={
                    "in_text": "ギフト\n出荷元 Amazon\n販売元 通常店\n無料配送 明日お届け", "price": 9800}),
                  patch.object(checker, "get_selected_new_buybox_row", return_value=object()),
                  patch.object(checker, "get_quantity_dropdown_details", return_value=(1, None)),
                  patch.object(checker, "get_alt_price_from_buybox", return_value=0),
                  patch.object(checker, "log_shipping_evidence")):
                regular = await worker.check_amazon_one(DATA["asin"], page=page)
                self.assertEqual(regular["amazon_price"], 9800)
                self.assertEqual(regular["offer_observation"]["seller"], "通常店")
                self.assertEqual(regular["offer_observation"]["delivery_date"], date(2026, 12, 17))
                self.assertNotIn("最安", regular["offer_observation"]["selection_reason"])
        self.assertEqual(result["amazon_price"], DATA["amazon_price"])
        self.assertEqual(result["offer_observation"]["seller"], "選択店")
        self.assertNotIn("先頭", str(result))


@unittest.skipUnless(os.getenv("OFFER_HISTORY_TEST_DSN"), "isolated PostgreSQL only")
class PostgresHistoryTests(unittest.TestCase):
    def test_retry_and_new_price(self):
        import psycopg
        dsn = os.environ["OFFER_HISTORY_TEST_DSN"]
        config = psycopg.conninfo.conninfo_to_dict(dsn)
        self.assertEqual(config["host"], "127.0.0.1")
        self.assertEqual(config["user"], "offer_fixture")
        with psycopg.connect(dsn) as conn:
            conn.execute("SET LOCAL search_path = pg_temp")
            conn.execute("CREATE TEMP TABLE anchor(id int)")
            first = history.describe_offer(checker, DATA, {"buybox": "出荷元 Amazon\n販売元 旧店", "source": "buybox"})
            row = {**DATA, "offer_observation": first}
            with conn.cursor() as cur, patch.object(history, "_schema_ready", False):
                self.assertEqual(history.recent_offers(cur, row["asin"]), [])
                with (patch.object(history, "_retry_schema_at", 0),
                      patch.object(history, "_migration", Path("missing_migration.sql"))):
                    self.assertFalse(history.record_offer(cur, row))
                history.record_offer(cur, row)
                history.record_offer(cur, row)
                history.record_offer(cur, {**row, "amazon_price": 9800, "checked_at": NOW + timedelta(hours=2),
                                           "offer_observation": {**first, "seller": "新店"}})
                history.record_offer(cur, {**row, "amazon_price": 9800, "checked_at": NOW + timedelta(hours=3),
                                           "offer_observation": {**first, "seller": "別店舗"}})
                rows = history.recent_offers(cur, row["asin"])
                self.assertEqual([(r[2], r[3]) for r in rows], [(9800, "別店舗"), (9800, "新店"), (6977, "旧店")])
                self.assertEqual(history.recent_offers(cur, "B000000000"), [])
            conn.rollback()

    def test_worker_saves_price_and_its_own_evidence_together(self):
        import psycopg
        dsn = os.environ["OFFER_HISTORY_TEST_DSN"]
        config = psycopg.conninfo.conninfo_to_dict(dsn)
        self.assertEqual((config["host"], config["user"]), ("127.0.0.1", "offer_fixture"))
        with psycopg.connect(dsn) as conn:
            conn.execute("SET LOCAL search_path = pg_temp")
            conn.execute("""CREATE TEMP TABLE amazon_products (
                asin text PRIMARY KEY, title text, amazon_price int, amazon_point int, available_qty int,
                gift_available boolean, shipping_status text, business_ng boolean, system_error boolean,
                ng_reason text, jan_code text, checked_at timestamp, updated_at timestamp)""")
            evidence = history.describe_offer(checker, DATA, {
                "source": "buybox", "buybox": "出荷元 Amazon\n販売元 テスト店\n無料配送 明日お届け"})
            with (patch.object(worker, "connect_db", return_value=conn),
                  patch.object(conn, "close"), patch.object(conn, "commit"),
                  patch.object(history, "_schema_ready", False)):
                worker.save_to_db({**DATA, "offer_observation": evidence, "store_code": "rakuten_2"})
            self.assertEqual(conn.execute("""SELECT p.amazon_price, h.amazon_price, h.store_code, h.seller,
                    h.ships_from, h.delivery_date, h.selection_reason
                FROM pg_temp.amazon_products p
                JOIN pg_temp.amazon_price_offer_history h USING (asin, checked_at)""").fetchall(),
                [(6977, 6977, "rakuten_2", "テスト店", "Amazon", date(2026, 12, 17), "通常購入欄の表示価格")])
            conn.rollback()
