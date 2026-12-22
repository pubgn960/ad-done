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

    def test_google_multiple_packs_trailing_dollar_format(self):
        announcement = """Google Multiple Packs\n4800 cp 39.00$\n7200 cp 58.00$\n9600 cp 77.00$\n12000 cp 96.00$\n14400 cp 115.00$\n16800 cp 134.00$\n19200 cp 152.00$\n24000 cp 182.00$"""
        draft = parse_price_announcement(announcement)
        self.assertEqual(draft["normal_prices"], {
            24000: "$182", 19200: "$152", 16800: "$134", 14400: "$115",
            12000: "$96", 9600: "$77", 7200: "$58", 4800: "$39",
        })
        # No delivery timing was supplied, so the parser must not invent one.
        self.assertEqual(draft["delivery_info"], {})
        self.assertIn("No explicit delivery timing was found.", draft["warnings"])

    def test_empty_announcement_returns_warnings(self):
        draft = parse_price_announcement("")
        self.assertFalse(draft["normal_prices"])
        self.assertTrue(draft["warnings"])


if __name__ == "__main__":
    unittest.main()
