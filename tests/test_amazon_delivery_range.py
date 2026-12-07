import unittest
from datetime import date
from unittest.mock import patch

from scripts.price_check_one_asin_db import (
    delivery_promise_end_date,
    earlier_labelled_delivery,
    delivery_within_one_week,
    parse_shipping_status,
)


class AmazonDeliveryRangeTests(unittest.TestCase):
    def test_real_buybox_and_edge_cases_on_december_7(self):
        cases = [
            ("無料配送 12月16日 水曜日にお届け | または 最も早い配送 12月10日 木曜日にお届け"
             "（8 時間 54 分以内にご注文の場合）", "最も早い配送 12月10日にお届け", "OK"),
            ("最も早い配送 12月16日にお届け／無料配送 12月10日にお届け", "無料配送 12月10日にお届け", "OK"),
            ("無料配送 12月8日～18日にお届け または 最も早い配送 12月9日（水）〜15日（火）にお届け",
             "最も早い配送 12月15日にお届け", "NG"),
            ("無料配送 12月8日～18日にお届け または 最も早い配送 明日にお届け", "最も早い配送 明日にお届け", "OK"),
            ("無料配送 12月16日にお届け 最も早い配送 12月10日までに注文", None, "NG"),
            ("無料配送 12月16日にお届け Amazonの他の出品者 最も早い配送 12月8日にお届け", None, "NG"),
            ("無料配送 12月10日-16日にお届け", None, "NG"),
            ("無料配送 12月16日にお届け 最も早い配送 12月14日にお届け", "最も早い配送 12月14日にお届け", "NG"),
            ("通常1~2か月以内に発送します 無料配送 12月16日にお届け 最も早い配送 12月10日にお届け",
             "最も早い配送 12月10日にお届け", "NG"),
        ]
        with patch("scripts.price_check_one_asin_db.date", wraps=date) as clock:
            clock.today.return_value = date(2026, 12, 7)
            for source, selected, status in cases:
                with self.subTest(source=source):
                    self.assertEqual(earlier_labelled_delivery(source), selected)
                    self.assertEqual(parse_shipping_status(source)[0], status)

    def test_paired_ranges_across_new_year(self):
        with patch("scripts.price_check_one_asin_db.date", wraps=date) as clock:
            clock.today.return_value = date(2026, 12, 29)
            text = "無料配送 1月1日〜9日にお届け または 最も早い配送 12月30日〜1月2日にお届け"
            self.assertEqual(earlier_labelled_delivery(text), "最も早い配送 1月2日にお届け")
            self.assertEqual(parse_shipping_status(text), ("OK", "配送OK"))

    def test_uses_the_end_of_a_same_month_delivery_range(self) -> None:
        self.assertEqual(
            delivery_promise_end_date("無料配送 9月9日-15日にお届け", require_delivery_context=True),
            (9, 15),
        )

    def test_uses_the_end_of_a_cross_month_delivery_range(self) -> None:
        self.assertEqual(
            delivery_promise_end_date("無料配送 12月30日-1月2日にお届け", require_delivery_context=True),
            (1, 2),
        )

    def test_aod_range_is_judged_by_its_last_date(self) -> None:
        with patch(
            "scripts.price_check_one_asin_db.calc_diff_days", return_value=7
        ) as calc_diff_days:
            self.assertTrue(delivery_within_one_week("9月9日-15日"))
        calc_diff_days.assert_called_once_with(9, 15)

    def test_buybox_range_is_judged_by_its_last_date(self) -> None:
        with patch(
            "scripts.price_check_one_asin_db.calc_diff_days", return_value=6
        ) as calc_diff_days:
            self.assertEqual(
                parse_shipping_status("無料配送 9月9日-15日にお届け"),
                ("OK", "配送OK"),
            )
        calc_diff_days.assert_called_once_with(9, 15)


if __name__ == "__main__":
    unittest.main()
