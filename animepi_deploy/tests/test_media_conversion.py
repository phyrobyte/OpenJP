import os
import sys
import signal
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import animepi_media
import animepi


class MediaConversionTests(unittest.TestCase):
    def test_acquisition_entrypoint_never_runs_conversion_inline(self):
        result = animepi_media.build_web_copies({"media": {"replace_original": False}})
        self.assertEqual(result["made"], 0)

    def test_only_multiple_video_streams_block_canonical_replacement(self):
        blockers = animepi_media.replacement_blockers({
            "video_streams": 2, "audio_streams": 2, "subtitle_streams": 3,
            "chapters": 4, "attachment_streams": 1,
        })
        self.assertEqual(blockers, ["multiple video streams"])

    @patch("animepi_media.record_verified_media")
    @patch("animepi_media.has_canonical_streams", return_value=True)
    @patch("animepi_media.replace_with_canonical")
    def test_convert_selected_always_uses_canonical_replacement(self, replace, _canonical, record):
        replace.return_value = (Path(__file__), True, "replaced")
        cfg = {"library_dir": ".", "media": {"replace_original": False}}
        result = animepi_media.convert_selected(cfg, Path("Episode.mkv"))
        self.assertTrue(result[1])
        replace.assert_called_once()
        record.assert_called_once()

    def test_japanese_audio_wins_over_default_english_audio(self):
        selected = animepi_media.select_audio_stream([
            {"index": 1, "tags": {"language": "eng"}, "disposition": {"default": 1}},
            {"index": 2, "tags": {"language": "jpn"}, "disposition": {"default": 0}},
        ])
        self.assertEqual(selected["index"], 2)

    def test_default_audio_wins_when_no_japanese_track_is_labeled(self):
        selected = animepi_media.select_audio_stream([
            {"index": 1, "tags": {"language": "eng"}, "disposition": {"default": 0}},
            {"index": 3, "tags": {}, "disposition": {"default": 1}},
        ])
        self.assertEqual(selected["index"], 3)

    def test_verified_media_index_is_atomic_and_signature_scoped(self):
        with tempfile.TemporaryDirectory() as td:
            lib = Path(td)
            media = lib / "Episode.mp4"
            media.write_bytes(b"canonical")
            cfg = {"library_dir": str(lib)}
            entry = animepi_media.record_verified_media(cfg, media, {
                "video": "h264", "audio": "aac", "pix_fmt": "yuv420p",
                "video_tag": "avc1", "width": 1280, "height": 720,
            })
            index = animepi_media.load_media_index(cfg)
            self.assertEqual(index["items"][media.name]["mtime_ns"], media.stat().st_mtime_ns)
            self.assertTrue(entry["playable"])

    @patch("animepi_media.media_summary")
    def test_rebuild_media_index_records_only_canonical_mp4(self, summary):
        with tempfile.TemporaryDirectory() as td:
            lib = Path(td)
            ready = lib / "Episode.web.mp4"
            rejected = lib / "Other.mp4"
            ready.write_bytes(b"ready")
            rejected.write_bytes(b"other")
            summary.side_effect = [
                {"video": "h264", "audio": "aac", "pix_fmt": "yuv420p", "height": 720},
                {"video": "hevc", "audio": "aac", "pix_fmt": "yuv420p10le", "height": 720},
            ]
            result = animepi_media.rebuild_media_index({"library_dir": td, "media": {"max_height": 720}})
            self.assertEqual(result, {"checked": 2, "verified": 1, "rejected": 1})
            index = animepi_media.load_media_index({"library_dir": td})
            self.assertIn("Episode.web.mp4", index["items"])
            self.assertNotIn("Other.mp4", index["items"])

    @patch("animepi_media.cpu_temp_c", return_value=66.0)
    @patch("animepi_media.subprocess.Popen")
    def test_conversion_refuses_to_start_when_pi_is_hot(self, popen, _temp):
        with self.assertRaisesRegex(RuntimeError, "too warm"):
            animepi_media.run_conversion(["ffmpeg"], start_temp_c=65.0)
        popen.assert_not_called()

    @patch("animepi_media.time.sleep")
    @patch("animepi_media.cpu_temp_c", side_effect=[60.0, 73.0, 66.0])
    @patch("animepi_media.subprocess.Popen")
    def test_conversion_pauses_and_resumes_at_thermal_limit(self, popen, _temp, _sleep):
        process = popen.return_value
        process.poll.side_effect = [None, None, 0]
        process.returncode = 0
        animepi_media.run_conversion(["ffmpeg"], max_temp_c=72.0)
        self.assertEqual(
            [call.args[0] for call in process.send_signal.call_args_list],
            [signal.SIGSTOP, signal.SIGCONT],
        )
        process.terminate.assert_not_called()

    def test_generated_files_are_never_sources(self):
        self.assertTrue(animepi_media.is_generated(Path("Episode.web.mp4")))
        self.assertTrue(animepi_media.is_generated(Path("Episode.123.part.mp4")))
        self.assertFalse(animepi_media.is_generated(Path("Episode.mp4")))

    @patch("animepi_media.run_conversion")
    @patch("animepi_media.verify_output")
    @patch("animepi_media.has_canonical_streams", return_value=True)
    @patch("animepi_media.media_summary")
    def test_replace_reuses_verified_web_copy(self, summary, _canonical, verify, convert):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "Episode.mkv"
            web_copy = source.with_suffix(".web.mp4")
            source.write_bytes(b"original")
            web_copy.write_bytes(b"compatible")
            os.utime(web_copy, (1, 1))
            summary.return_value = {"duration": 1200, "size": len(b"original")}
            verify.return_value = (
                {"duration": 1200, "size": len(b"original")},
                {"duration": 1200, "size": len(b"compatible")},
            )

            output, made, message = animepi_media.replace_with_canonical(source)

            self.assertTrue(made)
            self.assertEqual(output.read_bytes(), b"compatible")
            self.assertFalse(source.exists())
            self.assertFalse(web_copy.exists())
            self.assertIn("reused verified canonical copy", message)
            convert.assert_not_called()

    def test_manifest_excludes_generated_media_outputs(self):
        with tempfile.TemporaryDirectory() as td:
            lib = Path(td) / "library"
            season = lib / "Series" / "Season 01"
            season.mkdir(parents=True)
            (season / "Series - S01E01.mkv").touch()
            (season / "Series - S01E01.web.mp4").touch()
            (season / "Series - S01E01.123.part.mp4").touch()
            manifest = animepi.build_manifest({
                "library_dir": str(lib),
                "manifest": str(lib / "manifest.json"),
            })
            episodes = manifest["series"][0]["seasons"][0]["episodes"]
            self.assertEqual([ep["video"] for ep in episodes], ["Series/Season 01/Series - S01E01.mkv"])

    @patch("animepi_media.media_summary")
    def test_canonical_requires_browser_codecs_but_preserves_1080p(self, summary):
        summary.return_value = {
            "video": "h264", "audio": "aac", "pix_fmt": "yuv420p",
            "height": 720,
        }
        self.assertTrue(animepi_media.is_canonical(Path("Episode.mp4")))
        summary.return_value["height"] = 1080
        self.assertTrue(animepi_media.is_canonical(Path("Episode.mp4")))
        summary.return_value["video"] = "hevc"
        self.assertFalse(animepi_media.is_canonical(Path("Episode.mp4")))

    @patch("animepi_media.media_summary")
    def test_h264_aac_source_can_fast_remux(self, summary):
        summary.return_value = {
            "video": "h264", "audio": "aac", "pix_fmt": "yuv420p",
        }
        self.assertTrue(animepi_media.can_fast_remux(Path("Episode.mkv")))

    @patch("animepi_media.run_conversion")
    @patch("animepi_media.run")
    @patch("animepi_media.verify_output")
    @patch("animepi_media.has_canonical_streams", return_value=True)
    @patch("animepi_media.preserve_embedded_subtitles", return_value=(0, ""))
    @patch("animepi_media.media_summary")
    def test_fast_remux_does_not_use_thermal_transcode_gate(
        self, summary, _preserve, _canonical, verify, run, run_conversion
    ):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "Episode.mkv"
            source.write_bytes(b"source")
            summary.return_value = {
                "video": "h264", "audio": "aac", "pix_fmt": "yuv420p",
                "height": 1080, "duration": 1200, "size": 6,
            }
            verify.return_value = (
                {"duration": 1200, "size": 6}, {"duration": 1200, "size": 5},
            )

            def make_output(command, timeout=None):
                Path(command[-1]).write_bytes(b"ready")

            run.side_effect = make_output
            output, made, message = animepi_media.replace_with_canonical(source)

            self.assertTrue(made)
            self.assertEqual(output.suffix, ".mp4")
            self.assertIn("fast remux", message)
            run_conversion.assert_not_called()

    @patch("animepi_media.run")
    @patch("animepi_media.media_summary")
    def test_verified_output_must_be_smaller_and_duration_matched(self, summary, run):
        summary.side_effect = [
            {"video": "hevc", "audio": "aac", "pix_fmt": "yuv420p", "duration": 1440, "size": 5_000_000},
            {"video": "h264", "audio": "aac", "pix_fmt": "yuv420p", "duration": 1439, "size": 3_000_000},
        ]
        before, after = animepi_media.verify_output(Path("source.mkv"), Path("output.mp4"))
        self.assertEqual(before["size"], 5_000_000)
        self.assertEqual(after["size"], 3_000_000)
        run.assert_called_once()

    @patch("animepi_media.run")
    @patch("animepi_media.media_summary")
    def test_verified_output_may_grow_when_making_browser_compatible(self, summary, run):
        summary.side_effect = [
            {"video": "hevc", "audio": "aac", "pix_fmt": "yuv420p", "duration": 1440, "size": 5_000_000},
            {"video": "h264", "audio": "aac", "pix_fmt": "yuv420p", "duration": 1440, "size": 7_000_000},
        ]
        before, after = animepi_media.verify_output(Path("source.mkv"), Path("output.mp4"))
        self.assertEqual(before["size"], 5_000_000)
        self.assertEqual(after["size"], 7_000_000)

    @patch("animepi_media.media_summary")
    def test_verified_output_rejects_excessive_growth(self, summary):
        summary.side_effect = [
            {"video": "hevc", "audio": "aac", "pix_fmt": "yuv420p", "duration": 1440, "size": 5_000_000},
            {"video": "h264", "audio": "aac", "pix_fmt": "yuv420p", "duration": 1440, "size": 20_000_000},
        ]
        with self.assertRaisesRegex(RuntimeError, "grew too much"):
            animepi_media.verify_output(Path("source.mkv"), Path("output.mp4"))

    @patch("animepi_media.media_summary")
    def test_long_episode_slot_is_held_before_encoding(self, summary):
        summary.return_value = {"duration": 3601}
        output, made, message = animepi_media.replace_with_canonical(
            Path("Episode.mkv"), max_episode_minutes=50
        )
        self.assertIsNone(output)
        self.assertFalse(made)
        self.assertIn("needs review", message)

    @patch("animepi_media.verify_output")
    @patch("animepi_media.build_cmd")
    @patch("animepi_media.has_canonical_streams")
    @patch("animepi_media.media_summary")
    def test_replace_with_canonical_rolls_back_if_final_verification_fails(self, summary, canonical, build_cmd, verify):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / "Episode.mkv"
            source.write_bytes(b"original")
            summary.return_value = {"duration": 1200, "size": 5_000_000}
            verify.return_value = (
                {"duration": 1200, "size": 5_000_000},
                {"duration": 1200, "size": 4_000_000},
            )
            canonical.return_value = False

            def fake_build(_video, out_tmp, **_kwargs):
                Path(out_tmp).write_bytes(b"converted")
                return ["true"]

            build_cmd.side_effect = fake_build
            with self.assertRaisesRegex(RuntimeError, "replacement verification failed"):
                animepi_media.replace_with_canonical(source)

            self.assertTrue(source.exists())
            self.assertEqual(source.read_bytes(), b"original")
            self.assertFalse(source.with_suffix(".mp4").exists())

if __name__ == "__main__":
    unittest.main()
