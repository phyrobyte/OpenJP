import tempfile
import unittest
from pathlib import Path
from unittest import mock
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import animepi


def config(**overrides):
    policy = dict(animepi.DEFAULT_ACQUISITION)
    policy.update(overrides)
    return {"acquisition": policy}


def torrent(name, ident="1", verified=True):
    return {
        "name": name,
        "id": ident,
        "magnet": f"magnet:?xt=urn:btih:{ident}",
        "_subcategory_verified": verified,
    }


SERIES = {"title": "Sousou no Frieren", "quality": "1080p", "group": ""}


class AcquisitionGuardTests(unittest.TestCase):
    @mock.patch("animepi.build_manifest")
    @mock.patch("animepi.fetch_jp_subs")
    @mock.patch("animepi_web.refresh_artwork")
    @mock.patch("animepi_web.load_state")
    @mock.patch("animepi_subs.convert_existing_sidecars")
    @mock.patch("animepi_subs.extract_embedded_subs")
    def test_postprocess_honors_disabled_automation_settings(
        self, extract, convert, load_web_state, artwork, jimaku, manifest,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            series = Path(tmp) / "Show"
            series.mkdir()
            load_web_state.return_value = {
                "settings": {
                    "automation": {
                        "auto_extract": False,
                        "auto_jimaku": False,
                        "auto_artwork": False,
                    },
                    "allow_anilist": True,
                },
            }
            animepi.run_postprocess(
                {"library_dir": tmp, "jimaku_token": "configured"},
                mock.Mock(), scope_dirs=[series],
            )
        extract.assert_not_called()
        convert.assert_not_called()
        jimaku.assert_not_called()
        artwork.assert_not_called()
        manifest.assert_called_once()

    def test_ordinal_season_names_are_parsed(self):
        self.assertEqual(animepi.parse_episode("Jujutsu Kaisen 2nd Season - 03.mkv"), (2, 3))

    def test_daily_acquisition_counts_reset_and_support_legacy_state(self):
        current = {"daily_acquisition": {"date": "2026-07-13", "series": {"Frieren": 2}}}
        self.assertEqual(animepi.daily_acquisition_counts(current, "2026-07-13"), ("2026-07-13", {"Frieren": 2}))
        self.assertEqual(animepi.daily_acquisition_counts(current, "2026-07-14"), ("2026-07-14", {}))
        legacy = {"daily_acquisition": {"date": "2026-07-13", "series": ["Frieren"]}}
        self.assertEqual(animepi.daily_acquisition_counts(legacy, "2026-07-13")[1], {"Frieren": 1})

    def test_rejects_all_dub_spellings(self):
        names = [
            "[SilverArlert] Sousou no Frieren - 01 (1080p) [Arabic Dub].mp4",
            "Sousou.no.Frieren.S01E01.DUB.1080p.mkv",
            "Sousou no Frieren - 01 [1080p Dual Audio]",
            "Sousou no Frieren - 01 [1080p][Dual-Audio]",
            "Sousou no Frieren - 01 [1080p Multi Audio]",
        ]
        for index, name in enumerate(names):
            with self.subTest(name=name):
                status, reason = animepi.classify_candidate(torrent(name, str(index)), SERIES, config())
                self.assertEqual((status, reason), ("rejected", "dub_audio"))

    def test_accepts_trusted_english_sub_groups(self):
        for group in ("SubsPlease", "Erai-raws"):
            name = f"[{group}] Sousou no Frieren - 01 (1080p).mkv"
            status, reason = animepi.classify_candidate(torrent(name), SERIES, config())
            self.assertEqual(status, "accepted")
            self.assertEqual(reason, "trusted_english_sub_group")

    def test_requires_verified_english_category(self):
        item = torrent("[SubsPlease] Sousou no Frieren - 01 (1080p).mkv", verified=False)
        self.assertEqual(
            animepi.classify_candidate(item, SERIES, config()),
            ("rejected", "subcategory_unverified"),
        )

    def test_rejects_standalone_non_english_language_label(self):
        item = torrent("[Unknown] Sousou no Frieren - 01 [WEB-DL][1080p][Arabic].mkv")
        self.assertEqual(
            animepi.classify_candidate(item, SERIES, config()),
            ("rejected", "non_english_release"),
        )

    def test_rejects_movies_recaps_and_collections(self):
        for marker in ("Movie", "Recap", "Complete Collection"):
            item = torrent(f"[SubsPlease] Sousou no Frieren {marker} - 01 (1080p).mkv")
            self.assertEqual(animepi.classify_candidate(item, SERIES, config())[0], "rejected")
            self.assertEqual(animepi.classify_candidate(item, SERIES, config())[1], "wrong_media_type")

    def test_rejects_episode_ranges_when_batches_are_disabled(self):
        names = (
            "[Erai-raws] Sousou no Frieren - 01 ~ 23 [1080p]",
            "[SubsPlease] Sousou no Frieren S01E01-E23 (1080p)",
            "[sam] Sousou no Frieren (001-026) [BD 1080p]",
        )
        for name in names:
            with self.subTest(name=name):
                self.assertEqual(
                    animepi.classify_candidate(torrent(name), SERIES, config())[1],
                    "wrong_media_type",
                )

    def test_does_not_confuse_part_and_episode_numbers_for_a_range(self):
        name = "[Erai-raws] Sousou no Frieren Part 2 - 12 [1080p].mkv"
        self.assertFalse(animepi.is_episode_range(name))

    def test_untrusted_audio_is_held_for_review(self):
        item = torrent("[Unknown] Sousou no Frieren - 01 (1080p).mkv")
        self.assertEqual(
            animepi.classify_candidate(item, SERIES, config()),
            ("needs_review", "audio_unverified"),
        )

    def test_per_source_required_and_blocked_terms(self):
        series = {**SERIES, "required_terms": ["WEB-DL"], "exclude_terms": ["recap", "NCOP"]}
        accepted = torrent("[SubsPlease] Sousou no Frieren - 01 [1080p WEB-DL].mkv")
        missing = torrent("[SubsPlease] Sousou no Frieren - 01 [1080p].mkv")
        blocked = torrent("[SubsPlease] Sousou no Frieren Recap - 01 [1080p WEB-DL].mkv")
        self.assertEqual(animepi.classify_candidate(accepted, series, config())[0], "accepted")
        self.assertEqual(animepi.classify_candidate(missing, series, config())[1], "missing_required_source_term")
        self.assertEqual(animepi.classify_candidate(blocked, series, config())[1], "excluded_source_term")

    def test_per_source_expected_season(self):
        series = {**SERIES, "aliases": ["Sousou no Frieren"], "expected_season": 2}
        right = torrent("[SubsPlease] Sousou no Frieren S02E01 (1080p).mkv")
        wrong = torrent("[SubsPlease] Sousou no Frieren S01E01 (1080p).mkv")
        self.assertEqual(animepi.classify_candidate(right, series, config())[0], "accepted")
        self.assertEqual(animepi.classify_candidate(wrong, series, config())[1], "wrong_season")

    def test_wrong_title_is_held_for_review(self):
        item = torrent("[SubsPlease] Black Clover - 01 (1080p).mkv")
        self.assertEqual(animepi.classify_candidate(item, SERIES, config())[1], "title_unverified")

    def test_keeps_only_one_accepted_release_per_episode(self):
        rows = animepi.select_torrents([
            torrent("[SubsPlease] Sousou no Frieren - 01 (1080p).mkv", "a"),
            torrent("[Erai-raws] Sousou no Frieren - 01 [1080p].mkv", "b"),
        ], SERIES, config())
        self.assertEqual([row["status"] for row in rows], ["accepted", "rejected"])
        self.assertEqual(rows[1]["reason"], "duplicate_candidate")

    def test_browser_native_release_replaces_hevc_duplicate(self):
        rows = animepi.select_torrents([
            torrent("[Trusted] Sousou no Frieren - 01 (1080p HEVC x265 JPN).mkv", "hevc"),
            torrent("[Trusted] Sousou no Frieren - 01 (1080p AVC x264 JPN).mkv", "avc"),
        ], SERIES, config(trusted_groups=["Trusted"]))
        self.assertEqual([row["status"] for row in rows], ["rejected", "accepted"])
        self.assertEqual(rows[0]["reason"], "browser_incompatible_codec")
        self.assertGreater(rows[1]["playback_preference"], rows[0]["playback_preference"])

    def test_any_codec_policy_can_accept_hevc(self):
        item = torrent("[Trusted] Sousou no Frieren - 01 (1080p HEVC x265 JPN).mkv")
        self.assertEqual(
            animepi.classify_candidate(
                item, SERIES, config(trusted_groups=["Trusted"], browser_native_only=False)
            )[0],
            "accepted",
        )

    def test_subcategory_error_fails_closed(self):
        class Response:
            status_code = 400

        class Session:
            def get(self, *args, **kwargs):
                return Response()

        self.assertEqual(animepi.nyaa_search("test", "eng", Session()), [])

    def test_fast_transmission_list_parser_counts_pending_and_names(self):
        output = """    ID    Done       Have  ETA            Up    Down  Ratio  Status       Name
   10    100%    1.47 GB  Done          0.0     0.0   0.00  Idle         Complete Show.mkv
   11   0.00%       None  Unknown       0.0     0.0   0.00  Queued       [SubsPlease] Show - 01 (1080p).mkv
   12    65.2%   957.4 MB  5 min         0.0  1540.1   0.00  Up & Down    [Erai-raws] Show - 02 [1080p].mkv
Sum:                 None                0.0     0.0
"""
        rows = animepi.parse_transmission_items(output)
        self.assertEqual(len(rows), 3)
        self.assertEqual(sum(row["percent"] < 100 for row in rows), 2)
        self.assertEqual(rows[1]["name"], "[SubsPlease] Show - 01 (1080p).mkv")
        self.assertEqual(rows[2]["state"], "Up & Down")


if __name__ == "__main__":
    unittest.main()
