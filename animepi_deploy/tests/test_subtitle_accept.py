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


class Cue:
    """Minimal stand-in for the parsed-cue shape align_to_reference reads."""
    def __init__(self, start_ms, alignable=True):
        self.start_ms = start_ms
        self.alignable = alignable


class AlignToReferenceTests(unittest.TestCase):
    """Carrying a good track's alignment onto one the engine could not align."""

    def _cues(self, starts):
        return [Cue(s) for s in starts]

    def test_recovers_a_constant_offset(self):
        from animepi_app.subtitles import align_to_reference
        base = [1000 + i * 4000 for i in range(40)]
        target = self._cues(base)
        reference = [t + 2500 for t in base]          # reference sits 2.5s later
        anchors = align_to_reference(target, reference)
        self.assertTrue(anchors)
        for a in anchors:
            self.assertAlmostEqual(a["video_ms"] - a["subtitle_ms"], 2500, delta=60)

    def test_recovers_offset_plus_drift(self):
        from animepi_app.subtitles import align_to_reference
        base = [1000 + i * 4000 for i in range(40)]
        target = self._cues(base)
        # 1.5s late and running 0.2% slow -- the classic framerate drift case.
        reference = [t * 1.002 + 1500 for t in base]
        anchors = align_to_reference(target, reference)
        self.assertTrue(anchors)
        first, last = anchors[0], anchors[-1]
        self.assertGreater(
            last["video_ms"] - last["subtitle_ms"],
            first["video_ms"] - first["subtitle_ms"],
        )

    def test_unrelated_tracks_produce_nothing(self):
        from animepi_app.subtitles import align_to_reference
        target = self._cues([1000 + i * 4000 for i in range(40)])
        # Reference from different media: no consistent correspondence.
        reference = [i * 977 + 137 for i in range(40)]
        anchors = align_to_reference(target, reference, search_ms=5000)
        self.assertEqual(anchors, [])

    def test_too_few_cues_is_refused(self):
        from animepi_app.subtitles import align_to_reference
        self.assertEqual(align_to_reference(self._cues([1000, 2000]), [1000, 2000]), [])

    def test_anchor_count_stays_bounded(self):
        from animepi_app.subtitles import align_to_reference
        base = [1000 + i * 1000 for i in range(400)]
        anchors = align_to_reference(self._cues(base), [t + 500 for t in base])
        self.assertLessEqual(len(anchors), 30)


class TrackRoleClassificationTests(unittest.TestCase):
    """Telling a Signs & Songs track from real subtitles.

    Releases ship an English signs track next to Japanese dialogue; offering
    it as "English subtitles" is what made synchronisation look broken.
    """

    def _ass(self, styles):
        import tempfile
        from pathlib import Path
        body = "\n".join(
            f"Dialogue: 0,0:00:{i:02d}.00,0:00:{i + 1:02d}.00,{style},,0,0,0,,line"
            for i, style in enumerate(styles)
        )
        tmp = tempfile.NamedTemporaryFile("w", suffix=".ass", delete=False, encoding="utf-8")
        tmp.write(body)
        tmp.close()
        return Path(tmp.name)

    def test_signs_and_songs_track_is_detected(self):
        import animepi_web
        path = self._ass(["Sign"] * 40 + ["Song-OP"] * 10 + ["Default"])
        self.assertEqual(animepi_web.subtitle_content_role(path), "signs")

    def test_real_subtitles_are_dialogue(self):
        import animepi_web
        self.assertEqual(animepi_web.subtitle_content_role(self._ass(["Default"] * 60)), "dialogue")

    def test_positional_styles_are_not_mistaken_for_signs(self):
        """Regression: `op\\b` matched "Top" and `ed\\b` matched "Dubbed",
        condemning ordinary dialogue tracks as signs."""
        import animepi_web
        path = self._ass(["Top", "Dubbed", "Italicized", "Default", "Narration"] * 12)
        self.assertEqual(animepi_web.subtitle_content_role(path), "dialogue")

    def test_a_few_signs_do_not_condemn_a_dialogue_track(self):
        import animepi_web
        path = self._ass(["Default"] * 50 + ["Sign"] * 8)
        self.assertEqual(animepi_web.subtitle_content_role(path), "dialogue")


class LatinLanguageTests(unittest.TestCase):
    def test_spanish_is_not_reported_as_english(self):
        """The real case: a track labelled `und` carrying Spanish dialogue."""
        import animepi_web
        sample = ("cadenas que inhiben la magia por fin he conseguido sangre real "
                  "usted es mi secuestrador hay alguien de la que los una con para ")
        self.assertEqual(animepi_web._latin_language(sample * 3), "es")

    def test_english_is_recognised(self):
        import animepi_web
        sample = ("what is that you know the thing and this is what you want to do "
                  "with the others that is ")
        self.assertEqual(animepi_web._latin_language(sample * 3), "en")

    def test_ambiguous_text_is_refused(self):
        import animepi_web
        self.assertEqual(animepi_web._latin_language("aaa bbb ccc"), "")
