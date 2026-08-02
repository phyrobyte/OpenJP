import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import animepi_media


class MediaIndexTests(unittest.TestCase):
    def test_japanese_audio_is_preferred_over_default_english_audio(self):
        streams = [
            {
                "index": 1, "codec_name": "aac", "tags": {"language": "eng"},
                "disposition": {"default": 1},
            },
            {
                "index": 2, "codec_name": "aac", "tags": {"language": "jpn"},
                "disposition": {"default": 0},
            },
        ]
        self.assertEqual(animepi_media.select_audio_stream(streams)["index"], 2)

    def test_default_audio_is_used_without_a_japanese_track(self):
        streams = [
            {"index": 1, "tags": {"language": "eng"}, "disposition": {"default": 0}},
            {"index": 2, "tags": {}, "disposition": {"default": 1}},
        ]
        self.assertEqual(animepi_media.select_audio_stream(streams)["index"], 2)

    @mock.patch("animepi_media.media_summary")
    def test_rebuild_media_index_records_only_browser_ready_mp4(self, summary):
        with tempfile.TemporaryDirectory() as tmp:
            library = Path(tmp)
            ready = library / "ready.mp4"
            incompatible = library / "hevc.mp4"
            partial = library / "encode.part.mp4"
            for path in (ready, incompatible, partial):
                path.write_bytes(b"media")
            summary.side_effect = lambda path: {
                "video": "h264" if Path(path).name == ready.name else "hevc",
                "audio": "aac", "pix_fmt": "yuv420p",
                "video_tag": "avc1", "width": 1280, "height": 720,
            }
            result = animepi_media.rebuild_media_index({"library_dir": tmp})
            payload = json.loads((library / ".animepi_media_index.json").read_text())
            self.assertEqual(result, {"checked": 2, "verified": 1, "rejected": 1})
            self.assertEqual(list(payload["items"]), ["ready.mp4"])


if __name__ == "__main__":
    unittest.main()
