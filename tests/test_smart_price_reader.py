import unittest

from smart_price_reader import parse_price_announcement


class SmartPriceReaderTests(unittest.TestCase):
    def test_normal_prices_accept_common_announcement_format(self):
        draft = parse_price_announcement(
            "Normal CP Prices\n10,800 CP → $82.5\n2400 = 21\n880 CP: 9.5"
        )
        self.assertEqual(draft["normal_prices"], {10800: "$82.5", 2400: "$21", 880: "$9.5"})

    def test_bonus_offers_are_separate_and_missing_price_is_not_guessed(self):
        draft = parse_price_announcement(
            "Bonus Account Offers\n10 CP Account → $2\n20 CP Account - special package\n30 CP Account: $5"
        )
        self.assertEqual([x["account_cp"] for x in draft["bonus_offers"]], [10, 20, 30])
        self.assertEqual(draft["bonus_offers"][0]["price"], "$2")
        self.assertIsNone(draft["bonus_offers"][1]["price"])

    def test_delivery_information_is_retained_verbatim(self):
        draft = parse_price_announcement(
            "Delivery Information\nFast Speed 1-3h Delivery maximum 24h\nNormal Delivery 1-12h"
        )
        self.assertEqual(draft["delivery_info"]["Fast"], "Fast Speed 1-3h Delivery maximum 24h")
        self.assertEqual(draft["delivery_info"]["Normal"], "Normal Delivery 1-12h")

    def test_double_cp_is_not_added_to_normal_prices(self):
        draft = parse_price_announcement("Normal CP Prices\n10800 CP → $82.5\nDouble CP 8000+8000 → $82.5")
        self.assertEqual(draft["normal_prices"], {10800: "$82.5"})

    def test_empty_announcement_returns_warnings(self):
        draft = parse_price_announcement("")
        self.assertFalse(draft["normal_prices"])
        self.assertTrue(draft["warnings"])


if __name__ == "__main__":
    unittest.main()
