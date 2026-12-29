import unittest

from email_parser import validate_facebook_order, validate_order_fields


class TestSpanishFacebookOrderLabels(unittest.TestCase):
    def test_spanish_labels_and_plus_separated_normal_packs(self):
        message = (
            "808#\n"
            "Facebook\n"
            "Nick:zeycor\n"
            "Número: +584241714654\n"
            "Contraseña: test_password\n"
            "\n"
            "Código\n"
            "3570 4502\n"
            "3756 7667\n"
            "4771 9290\n"
            "\n"
            "5000+2400"
        )

        result = validate_facebook_order(message)
        self.assertIsNotNone(result)
        self.assertEqual(result["email"], "+584241714654")
        self.assertEqual(result["login_method"], "Facebook")
        self.assertEqual(result["order_type"], "multi_cp")
        self.assertEqual(result["total_cp"], 7400)
        self.assertEqual(
            [item["total_cp"] for item in result["packages"]],
            [5000, 2400],
        )

        unified = validate_order_fields(message)
        self.assertIsNotNone(unified)
        self.assertEqual(unified["total_cp"], 7400)


if __name__ == "__main__":
    unittest.main()
