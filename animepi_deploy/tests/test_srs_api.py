import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import animepi_web
from animepi_app import srs


class SrsApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        library = Path(cls.tmp.name) / "library"
        library.mkdir()
        config = Path(cls.tmp.name) / "animepi.config.json"
        config.write_text(json.dumps({"library_dir": str(library)}), encoding="utf-8")
        cls.config_path = str(config)

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), animepi_web.AnimePiHandler)
        cls.server.config_path = cls.config_path
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

        cls.cookie = cls._register("phyrobyte", "correct horse battery")

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    @classmethod
    def _raw(cls, method, path, body=None, cookie=None):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(cls.base + path, data=data, method=method)
        if data:
            request.add_header("Content-Type", "application/json")
        if cookie:
            request.add_header("Cookie", f"animepi_session={cookie}")
        return urllib.request.urlopen(request, timeout=10)

    @classmethod
    def _register(cls, username, password):
        response = cls._raw("POST", "/api/auth/register",
                            {"username": username, "password": password})
        header = response.headers.get("Set-Cookie", "")
        return header.split("animepi_session=", 1)[1].split(";", 1)[0]

    def api(self, method, path, body=None):
        response = self._raw(method, path, body, cookie=self.cookie)
        return json.loads(response.read() or b"{}")

    # --- auth -----------------------------------------------------------

    def test_srs_endpoints_require_authentication(self):
        for method, path in (("GET", "/api/srs/due"), ("GET", "/api/srs/summary"),
                             ("POST", "/api/srs/mine"), ("POST", "/api/srs/review")):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self._raw(method, path, {} if method == "POST" else None)
            self.assertIn(caught.exception.code, (401, 403), f"{method} {path}")

    # --- mining ---------------------------------------------------------

    def test_mine_creates_a_card(self):
        result = self.api("POST", "/api/srs/mine", {
            "lemma": "食べる", "reading": "たべる", "pos": "動詞",
            "glossary": "to eat", "sentence": "魚を食べる", "title": "Bleach",
        })
        self.assertTrue(result["ok"])
        self.assertEqual(result["card"]["state"], srs.NEW)

    def test_mine_rejects_empty_word(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.api("POST", "/api/srs/mine", {"lemma": "   "})
        self.assertEqual(caught.exception.code, 400)

    # --- review ---------------------------------------------------------

    def test_review_reschedules_the_card(self):
        self.api("POST", "/api/srs/mine", {"lemma": "走る", "reading": "はしる"})
        key = "走る␟はしる␟"
        result = self.api("POST", "/api/srs/review",
                          {"key": key, "rating": srs.GOOD, "duration_ms": 900})
        self.assertTrue(result["ok"])
        self.assertEqual(result["card"]["state"], srs.REVIEW)
        self.assertEqual(result["card"]["reps"], 1)

    def test_review_rejects_bad_rating(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.api("POST", "/api/srs/review", {"key": "whatever", "rating": 9})
        self.assertEqual(caught.exception.code, 400)

    def test_review_of_unknown_card_is_404(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.api("POST", "/api/srs/review", {"key": "nope", "rating": 3})
        self.assertEqual(caught.exception.code, 404)

    # --- queue / summary -------------------------------------------------

    def test_due_queue_shape(self):
        queue = self.api("GET", "/api/srs/due")
        for field in ("due", "deferred_to_immersion", "suppressed_recent", "total_due"):
            self.assertIn(field, queue)

    def test_summary_reports_funnel_and_metrics(self):
        self.api("POST", "/api/srs/mine", {"lemma": "泳ぐ"})
        summary = self.api("GET", "/api/srs/summary")
        self.assertEqual(set(summary["funnel"]), set(
            ("encountered", "noticed", "grounded", "retrievable", "maintained")))
        self.assertGreaterEqual(summary["funnel"]["grounded"], 1)
        self.assertIn("due", summary["metrics"])
        self.assertIn("new_card_limit", summary)

    def test_learning_summary_no_longer_advertises_anki(self):
        summary = self.api("GET", "/api/learning/summary")
        self.assertNotIn("anki", summary)
        self.assertIn("funnel", summary)


if __name__ == "__main__":
    unittest.main()
