import unittest

from torium.listings import _basic_choice_body


class BasicChoiceBodyTest(unittest.TestCase):
    def test_picks_free_basic_package_from_context(self):
        context = {
            "choices": [
                {"name": "Plus", "price": 490, "specification-urn": "urn:product:package-specification:11"},
                {"name": "Basic", "price": 0, "specification-urn": "urn:product:package-specification:155407258"},
            ]
        }
        self.assertEqual(
            _basic_choice_body(context),
            b"choices=urn%3Aproduct%3Apackage-specification%3A155407258",
        )

    def test_refuses_when_basic_is_not_free(self):
        context = {
            "choices": [
                {"name": "Basic", "price": 100, "specification-urn": "urn:product:package-specification:155407258"},
            ]
        }
        with self.assertRaises(RuntimeError):
            _basic_choice_body(context)

    def test_refuses_when_no_choices(self):
        with self.assertRaises(RuntimeError):
            _basic_choice_body({})


if __name__ == "__main__":
    unittest.main()
