import importlib.util
import unittest
from pathlib import Path


CORE_PATH = Path(__file__).resolve().parents[2] / "animepi_anki_addon" / "core.py"
SPEC = importlib.util.spec_from_file_location("animepi_addon_core", CORE_PATH)
core = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(core)


class AnkiAddonCoreTests(unittest.TestCase):
    def test_url_validation_rejects_public_plain_http(self):
        self.assertEqual(core.validate_base_url("http://192.168.0.238:8090/"), "http://192.168.0.238:8090")
        with self.assertRaises(ValueError):
            core.validate_base_url("http://example.com")
        self.assertEqual(core.validate_base_url("https://example.com"), "https://example.com")

    def test_review_payload_contains_metadata_but_no_content(self):
        row = (1700000000000, 2, 2, 10, 3, 900, 1, " animepi animepi::id::0123456789abcdef0123456789abcdef ")
        payload = core.review_payload(row)
        self.assertEqual(payload["rating"], 2)
        self.assertEqual(payload["animepi_id"], "0123456789abcdef0123456789abcdef")
        self.assertNotIn("front", payload)
        self.assertNotIn("answer", payload)

    def test_scan_has_overlap_for_delayed_mobile_reviews(self):
        self.assertLess(core.scan_floor(1700000000000), 1700000000000)


if __name__ == "__main__":
    unittest.main()
