import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from animepi_app.storage import Database
from animepi_app.subtitles import SubtitleRepository

REPO = Path(__file__).resolve().parents[1]

SUBTITLE_TRACK_COLUMNS = (
    "dialogue_count", "excluded_count", "classification", "detected_language", "role",
)


class FreshDatabaseTests(unittest.TestCase):
    """A brand new install must end up with the same schema as an upgraded one.

    These are separated because the columns can arrive by two routes -- the
    CREATE TABLE for a new database, or the `additions` migration for an
    existing one -- and a gap in either is invisible until someone installs
    fresh.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "fresh.db")
        self.db.migrate()

    def tearDown(self):
        self.tmp.cleanup()

    def _columns(self, table):
        with self.db.connect() as conn:
            return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}

    def test_subtitle_tracks_has_every_column_register_track_writes(self):
        columns = self._columns("subtitle_tracks")
        for name in SUBTITLE_TRACK_COLUMNS:
            self.assertIn(name, columns, f"fresh database is missing {name}")

    def test_register_track_works_against_a_fresh_database(self):
        """Regression: the columns register_track INSERTs into were dropped
        from fresh installs by a duplicate key in the migration dict, so the
        very first subtitle operation raised OperationalError."""
        subtitle = Path(self.tmp.name) / "episode.ja.srt"
        subtitle.write_text(
            "1\n00:00:01,000 --> 00:00:03,000\nこんにちは\n\n"
            "2\n00:00:04,000 --> 00:00:06,000\n元気ですか\n\n"
            "3\n00:00:07,000 --> 00:00:09,000\nさようなら\n",
            encoding="utf-8",
        )
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT INTO media_sources(id,relative_path,fingerprint,probe,updated_at)"
                " VALUES('src','episode.mkv','fp','{}',0)"
            )
        repository = SubtitleRepository(self.db)
        track = repository.register_track("src", "episode.ja.srt", "ja", subtitle)
        self.assertEqual(track["cue_count"], 3)
        self.assertEqual(track["dialogue_count"], 3)
        self.assertEqual(track["detected_language"], "ja")
        self.assertEqual(track["role"], "dialogue")

    def test_migration_is_idempotent(self):
        before = self._columns("subtitle_tracks")
        self.db.migrate()
        self.assertEqual(self._columns("subtitle_tracks"), before)


class MigrationDictTests(unittest.TestCase):
    def test_additions_has_no_duplicate_table_keys(self):
        """A duplicate key in a dict literal is silently dropped by Python.

        This is not a style nit: it is exactly how three subtitle_tracks
        columns went missing from every fresh install, with no error anywhere.
        """
        source = (REPO / "animepi_app" / "storage.py").read_text(encoding="utf-8")
        block = source.split("additions = {", 1)[1].split("\n            }", 1)[0]
        keys = re.findall(r'^\s{16}"([a-z_]+)": \{', block, re.M)
        duplicates = sorted({key for key in keys if keys.count(key) > 1})
        self.assertEqual(duplicates, [], f"duplicate table keys in additions: {duplicates}")


if __name__ == "__main__":
    unittest.main()
