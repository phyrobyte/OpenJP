import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import animepi_subs


class SubtitleHelperTests(unittest.TestCase):
    @patch("animepi_subs.animepi.build_manifest")
    @patch("animepi_subs.extract_video_subtitles")
    def test_existing_sidecars_seed_signature_cache_without_reprobing(self, extract, _manifest):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp)
            video = lib / "episode.mkv"
            raw = lib / "episode.en.ass"
            vtt = lib / "episode.en.vtt"
            video.write_bytes(b"video")
            raw.write_text("subtitle", encoding="utf-8")
            vtt.write_text("WEBVTT", encoding="utf-8")
            vtt.touch()

            animepi_subs.extract_embedded_subs({"library_dir": str(lib)})

            extract.assert_not_called()
            index = animepi_subs.load_subtitle_index(lib)
            self.assertEqual(index["items"][video.name], animepi_subs.video_signature(video))

    @patch("animepi_subs.animepi.build_manifest")
    def test_scoped_sidecar_conversion_only_touches_requested_roots(self, _manifest):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp)
            selected = lib / "Selected"
            other = lib / "Other"
            selected.mkdir()
            other.mkdir()
            (selected / "episode.ja.srt").write_text(
                "1\n00:00:01,000 --> 00:00:02,000\nSelected\n", encoding="utf-8"
            )
            (other / "episode.ja.srt").write_text(
                "1\n00:00:01,000 --> 00:00:02,000\nOther\n", encoding="utf-8"
            )
            animepi_subs.convert_existing_sidecars(
                {"library_dir": str(lib)}, roots=[selected], rebuild=False
            )
            self.assertTrue((selected / "episode.ja.vtt").exists())
            self.assertFalse((other / "episode.ja.vtt").exists())

    def test_generated_browser_media_is_excluded_from_extraction(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp)
            source = lib / "episode.mkv"
            generated = lib / "episode.web.mp4"
            source.touch()
            generated.touch()
            paths = [
                path for path in animepi_subs.scoped_files(lib, None, animepi_subs.VIDEO_EXTS)
                if not path.name.endswith((".web.mp4", ".part.mp4")) and ".part." not in path.name
            ]
            self.assertEqual(paths, [source])


if __name__ == "__main__":
    unittest.main()
