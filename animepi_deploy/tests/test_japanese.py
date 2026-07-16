import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from animepi_app import japanese


class JapaneseLayerTests(unittest.TestCase):
    def setUp(self):
        japanese.close_connection()
        japanese._tokenizer = None
        japanese._mode = None

    def tearDown(self):
        japanese.close_connection()

    def test_release_tracks_compatibility_entrypoint(self):
        release = Path(__file__).resolve().parents[1]
        self.assertTrue((release / "animepi_jp.py").is_file())

    def test_furigana_keeps_okurigana_outside_ruby(self):
        self.assertEqual(japanese.furigana("食べる", "たべる"), [["食", "た"], ["べる", ""]])

    def test_dictionary_lookup_and_health_use_configured_database(self):
        with tempfile.TemporaryDirectory() as temporary:
            database_path = Path(temporary) / "dictionary.sqlite"
            database = sqlite3.connect(database_path)
            database.executescript(
                """
                CREATE TABLE entries(id INTEGER PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE terms(term TEXT NOT NULL, entry_id INTEGER NOT NULL);
                CREATE TABLE pitch(term TEXT NOT NULL, reading TEXT NOT NULL, accents TEXT NOT NULL);
                """
            )
            entry = {
                "id": "1358280",
                "kanji": ["食べる"],
                "kana": ["たべる"],
                "senses": [{"pos": ["verb"], "gloss": ["to eat"]}],
            }
            database.execute("INSERT INTO entries VALUES(?, ?)", (1, json.dumps(entry)))
            database.execute("INSERT INTO terms VALUES(?, ?)", ("食べる", 1))
            database.execute("INSERT INTO pitch VALUES(?, ?, ?)", ("食べる", "たべる", "2"))
            database.commit()
            database.close()

            with mock.patch.object(japanese, "DB_PATH", database_path):
                entries = japanese.lookup("食べる")
                self.assertEqual(entries[0]["senses"][0]["gloss"], ["to eat"])
                self.assertEqual(entries[0]["pitch"], [{"reading": "たべる", "accents": [2]}])
                self.assertTrue(japanese.health()["ok"])

    def test_tokenizer_produces_clickable_dictionary_lemma(self):
        tokens = japanese.tokenize("ご飯を食べる")
        food = next(token for token in tokens if token["lemma"] == "食べる")
        self.assertTrue(food["content"])
        self.assertEqual(food["reading"], "たべる")


if __name__ == "__main__":
    unittest.main()
