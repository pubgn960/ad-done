import unittest

from smart_price_reader import parse_price_announcement


SAMPLE_ANNOUNCEMENT = """Fast Speed 1-3h Delivery
maximum 24h
🎯 Activision and Facebook

Price 15.5$
(10 Cp Accounts) Bonus Deal Offer
(🎮 3320 CP + EPIC SKIN)

Price 26$
(20cp Accounts) Bonus Deal Offer
(🎮 3320 CP + EPIC SKIN)

━━━━━━━━━━━━━━━━━━
💰 CP PRICES
━━━━━━━━━━━━━━━━━━

1-3h Delivery Maximum 24h

80 CP → $1.00
420 CP → $5
880 CP → $9
2400 CP → $21.5
5000 CP → $41.5
10800 CP → $82.5

🔐 Always Change Password After Done"""


class SmartPriceReaderTests(unittest.TestCase):
    def test_user_sample_is_extracted_correctly(self):
        draft = parse_price_announcement(SAMPLE_ANNOUNCEMENT)
        self.assertEqual(draft["account_type"], "Activision and Facebook")
        self.assertEqual(draft["bonus_offers"][0]["price"], "$15.5")
        self.assertEqual(draft["bonus_offers"][1]["price"], "$26")
        self.assertIn("(🎮 3320 CP + EPIC SKIN)", draft["bonus_offers"][0]["details"])
        self.assertEqual(draft["normal_prices"], {
            80: "$1", 420: "$5", 880: "$9", 2400: "$21.5",
            5000: "$41.5", 10800: "$82.5",
        })
        self.assertEqual(draft["password_instruction"], "Always Change Password After Done")
        self.assertIn("Maximum", draft["delivery_info"])

    def test_normal_prices_accept_multiple_separators(self):
        draft = parse_price_announcement("CP Prices\n10,800 CP → $82.5\n2400 = 21\n880 CP: 9.5")
        self.assertEqual(draft["normal_prices"], {10800: "$82.5", 2400: "$21", 880: "$9.5"})

    def test_bonus_prices_can_be_on_same_line_or_previous_line(self):
        draft = parse_price_announcement(
            "Bonus Account Offers\n10 CP Account → $2\nPrice 4$\n20 CP Account - special package"
        )
        self.assertEqual(draft["bonus_offers"][0]["price"], "$2")
        self.assertEqual(draft["bonus_offers"][1]["price"], "$4")

    def test_delivery_information_is_retained(self):
        draft = parse_price_announcement("Fast Speed 1-3h Delivery\nmaximum 24h")
        self.assertEqual(draft["delivery_info"]["Fast"], "Fast Speed 1-3h Delivery")
        self.assertEqual(draft["delivery_info"]["Maximum"], "maximum 24h")

    def test_double_cp_is_not_added_to_normal_prices(self):
        draft = parse_price_announcement("CP Prices\n10800 CP → $82.5\nDouble CP 8000+8000 → $82.5")
        self.assertEqual(draft["normal_prices"], {10800: "$82.5"})

    def test_empty_announcement_returns_warnings(self):
        draft = parse_price_announcement("")
        self.assertFalse(draft["normal_prices"])
        self.assertTrue(draft["warnings"])


if __name__ == "__main__":
    unittest.main()
