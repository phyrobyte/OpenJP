import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from animepi_app.storage import Database, repositories
from animepi_app.subtitles import SubtitleRepository, fit_transform, Anchor


def anchors_with_residual(count, residual_ms):
    """Anchors on a 1:1 timeline, alternating +/- residual around the fit."""
    out = []
    for i in range(count):
        subtitle_ms = 1000 + i * 5000
        drift = residual_ms if i % 2 else -residual_ms
        out.append(Anchor(subtitle_ms=subtitle_ms, video_ms=subtitle_ms + drift, score=0.9))
    return out


class AutoApplyThresholdTests(unittest.TestCase):
    def test_tight_alignment_auto_applies(self):
        transform = fit_transform(anchors_with_residual(40, 20), 200_000, 40)
        self.assertTrue(transform.auto_apply)

    def test_loose_alignment_lands_in_review(self):
        """The case seen in the real library: plenty of anchors and good
        coverage, but residuals too large for the engine to trust itself."""
        transform = fit_transform(anchors_with_residual(40, 550), 200_000, 40)
        self.assertFalse(transform.auto_apply)
        self.assertGreater(transform.median_residual_ms, 200)


class AcceptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.db.migrate()
        self.syncs = SubtitleRepository(self.db)
        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT INTO media_sources(id,relative_path,fingerprint,probe,updated_at)"
                " VALUES('src','a.mkv','fp','{}',0)"
            )
            conn.execute(
                "INSERT INTO subtitle_tracks(id,source_id,relative_path,language,fingerprint,cue_count,updated_at)"
                " VALUES('trk','src','a.ja.srt','ja','tfp',10,0)"
            )
        self.sync = self.syncs.enqueue_sync("src", "trk", "afp")

    def tearDown(self):
        self.tmp.cleanup()

    def _to_status(self, status):
        with self.db.transaction(immediate=True) as conn:
            conn.execute("UPDATE subtitle_sync SET status=?,stage=? WHERE id=?",
                         (status, status, self.sync["id"]))

    def test_new_sync_is_not_accepted(self):
        self.assertIsNone(self.syncs.sync(self.sync["id"]).get("accepted_at"))

    def test_accepting_a_review_sync_records_a_timestamp(self):
        self._to_status("review")
        row = self.syncs.accept(self.sync["id"])
        self.assertTrue(row["accepted_at"])

    def test_acceptance_can_be_reverted(self):
        self._to_status("review")
        self.syncs.accept(self.sync["id"])
        row = self.syncs.accept(self.sync["id"], accepted=False)
        self.assertIsNone(row["accepted_at"])

    def test_cannot_accept_a_rejected_sync(self):
        self._to_status("rejected")
        with self.assertRaises(ValueError):
            self.syncs.accept(self.sync["id"])

    def test_unknown_sync_raises(self):
        with self.assertRaises(KeyError):
            self.syncs.accept("nope")

    def test_episode_status_exposes_acceptance(self):
        self._to_status("review")
        self.syncs.accept(self.sync["id"])
        track = self.syncs.episode_status("src")["tracks"][0]
        self.assertTrue(track["accepted_at"])


if __name__ == "__main__":
    unittest.main()
