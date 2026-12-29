"""Regression tests for the strict Smart Order Detection v2 gate."""

import unittest

from order_parser import parse_order_v2


class TestSmartOrderDetectionV2(unittest.TestCase):
    def test_complete_activision_order_is_detected(self):
        parsed = parse_order_v2(
            "Activision\nEmail: player@example.com\nPassword: secret-value\nCP PACK: 5000"
        )
        self.assertTrue(parsed["order_detected"])
        self.assertEqual(parsed["login_method"], "Activision")
        self.assertEqual(parsed["email"], "player@example.com")
        self.assertTrue(parsed["password"])
        self.assertTrue(parsed["packages"])

    def test_complete_facebook_order_is_detected(self):
        parsed = parse_order_v2(
            "Facebook\nPhone: +923001234567\nPassword: secret-value\nCP: 2400"
        )
        self.assertTrue(parsed["order_detected"])
        self.assertEqual(parsed["login_method"], "Facebook")

    def test_each_required_condition_is_mandatory(self):
        cases = [
            "Email: player@example.com\nPassword: secret-value\nCP: 2400",
            "Activision\nPassword: secret-value\nCP: 2400",
            "Activision\nEmail: player@example.com\nCP: 2400",
            "Activision\nEmail: player@example.com\nPassword: secret-value",
        ]
        for message in cases:
            with self.subTest(message=message):
                self.assertFalse(parse_order_v2(message)["order_detected"])

    def test_customer_reference_is_not_a_cp_package(self):
        parsed = parse_order_v2(
            "991#\nActivision\nEmail: player@example.com\n"
            "Password: secret-value\nOrder #: 5000"
        )
        self.assertFalse(parsed["order_detected"])
        self.assertEqual(parsed["packages"], [])

    def test_double_cp_and_multiplier_are_parsed(self):
        parsed = parse_order_v2(
            "Facebook\nEmail: player@example.com\nPassword: secret-value\n"
            "CP PACK: 2k+2k"
        )
        self.assertTrue(parsed["order_detected"])
        self.assertTrue(parsed["packages"])


if __name__ == "__main__":
    unittest.main()
