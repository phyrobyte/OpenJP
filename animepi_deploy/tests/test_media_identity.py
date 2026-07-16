import json
import tempfile
import unittest
from pathlib import Path
import sys
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import animepi
import animepi_subs
import animepi_web


class MediaIdentityTests(unittest.TestCase):
    def test_hevc_codec_strings_distinguish_main_and_main10(self):
        self.assertEqual(animepi_web.hevc_codec_string("Main", 120), "hvc1.1.6.L120.B0")
        self.assertEqual(animepi_web.hevc_codec_string("Main 10", 150), "hvc1.2.4.L150.B0")

    def test_direct_stream_identity_changes_with_source_and_rejects_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lib = root / "library"
            lib.mkdir()
            media = lib / "episode.mkv"
            media.write_bytes(b"first")
            cfg = {"library_dir": str(lib)}
            source, first_key, output = animepi_web.direct_stream_identity(cfg, media.name)
            self.assertEqual(source, media.resolve())
            self.assertEqual(output.parent, (root / ".animepi_stream_cache").resolve())
            media.write_bytes(b"a changed source")
            _, second_key, _ = animepi_web.direct_stream_identity(cfg, media.name)
            self.assertNotEqual(first_key, second_key)
            with self.assertRaises(ValueError):
                animepi_web.direct_stream_identity(cfg, "../outside.mkv")

    @mock.patch("animepi_web.browser_media_status")
    def test_direct_stream_only_accepts_supported_hevc_pixel_formats(self, media_status):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp) / "library"
            lib.mkdir()
            media = lib / "episode.mkv"
            media.write_bytes(b"source")
            cfg = {"library_dir": str(lib)}
            media_status.return_value = {
                "video_codec": "hevc", "pixel_format": "yuv444p10le",
                "profile": "Main 10", "level": 120,
            }
            self.assertFalse(animepi_web.direct_stream_status(cfg, media.name)["eligible"])
            media_status.return_value["pixel_format"] = "yuv420p10le"
            self.assertTrue(animepi_web.direct_stream_status(cfg, media.name)["eligible"])

    def test_hvc1_hevc_is_offered_only_as_a_device_candidate(self):
        status = {
            "video_codec": "hevc", "codec_tag": "hvc1", "audio_codec": "aac",
            "pixel_format": "yuv420p10le", "playable": False,
        }
        self.assertTrue(animepi_web.device_playback_candidate(status))
        self.assertFalse(animepi_web.device_playback_candidate({**status, "codec_tag": "hev1"}))
        self.assertFalse(animepi_web.device_playback_candidate({**status, "audio_codec": "ac3"}))

    def test_file_etag_and_media_version_change_with_file_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp) / "episode.mp4"
            media.write_bytes(b"first")
            first_etag = animepi_web.file_etag(media)
            first_version = animepi_web.media_version(media)
            media.write_bytes(b"a different payload")
            self.assertNotEqual(animepi_web.file_etag(media), first_etag)
            self.assertNotEqual(animepi_web.media_version(media), first_version)

    def test_manifest_payload_reuses_serialized_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp)
            manifest = lib / "manifest.json"
            manifest.write_text(json.dumps({"generated": 1, "series": []}), encoding="utf-8")
            cfg = {"library_dir": str(lib), "manifest": str(manifest)}
            animepi_web.MANIFEST_CACHE.update({
                "path": None, "mtime_ns": None, "value": None, "created": 0,
                "encoded": None, "etag": None,
            })
            first_data, first_etag = animepi_web.manifest_payload(cfg)
            second_data, second_etag = animepi_web.manifest_payload(cfg)
            self.assertIs(first_data, second_data)
            self.assertEqual(first_etag, second_etag)

    def test_subtitle_language_requires_exact_language_evidence(self):
        used = set()
        self.assertEqual(animepi_subs.subtitle_lang({"id": 1, "properties": {"language_ietf": "ja-JP"}}, used), "ja")
        self.assertEqual(animepi_subs.subtitle_lang({"id": 2, "properties": {"track_name": "English Signs"}}, used), "en")
        self.assertEqual(animepi_subs.subtitle_lang({"id": 3, "properties": {"track_name": "Signs"}}, used), "und")
        self.assertEqual(animepi_subs.subtitle_lang({"id": 4, "properties": {"track_name": "Japanese-styled English"}}, used), "ja2")

    def test_direct_subtitle_wins_over_stale_web_stem_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp)
            video = lib / "Show - S01E01.mkv"
            video.touch()
            video.with_suffix(".ja.srt").write_text("direct", encoding="utf-8")
            (lib / "Show - S01E01.web.ja.vtt").write_text("WEBVTT\n\nstale", encoding="utf-8")
            subs = animepi_web.sidecar_subs(lib, video.name)
            self.assertEqual(subs, {"ja": "Show - S01E01.ja.srt"})

    def test_japanese_content_cannot_be_advertised_as_english(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp)
            video = lib / "Show - S01E01.mkv"
            video.touch()
            video.with_suffix(".ja.srt").write_text(
                "1\n00:00:01,000 --> 00:00:02,000\nこれは日本語の字幕です。日本語として表示します。\n",
                encoding="utf-8",
            )
            video.with_suffix(".en.srt").write_text(
                "1\n00:00:01,000 --> 00:00:02,000\n英語ではなく日本語の字幕として扱われる必要があります。\n",
                encoding="utf-8",
            )
            subs = animepi_web.sidecar_subs(lib, video.name)
            self.assertEqual(subs, {
                "ja": "Show - S01E01.ja.srt",
                "ja2": "Show - S01E01.en.srt",
            })

    def test_english_content_keeps_english_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp)
            video = lib / "Show - S01E01.mkv"
            video.touch()
            video.with_suffix(".en.srt").write_text(
                "1\n00:00:01,000 --> 00:00:02,000\nThis is a genuine English subtitle track with enough readable content.\n",
                encoding="utf-8",
            )
            self.assertEqual(animepi_web.sidecar_subs(lib, video.name), {
                "en": "Show - S01E01.en.srt",
            })

    def test_ass_style_metadata_does_not_mask_japanese_dialogue(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "episode.en.ass"
            path.write_text(
                "[V4+ Styles]\nStyle: Default,Arial,48,white,black,bold,italic,center\n"
                "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
                "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\pos(172,497)\\fscx50\\fscy50}これは日本語の台詞です。字幕の内容だけを使って正しく言語を判定します。\n",
                encoding="utf-8",
            )
            self.assertEqual(animepi_web.subtitle_content_language(path), "ja")

    def test_srt_and_ass_are_served_as_browser_vtt(self):
        with tempfile.TemporaryDirectory() as tmp:
            srt = Path(tmp) / "episode.ja.srt"
            srt.write_text("1\n00:00:01,250 --> 00:00:02,500\n日本語\n", encoding="utf-8")
            self.assertIn("00:00:01.250 --> 00:00:02.500", animepi_web.subtitle_as_vtt(srt))
            ass = Path(tmp) / "episode.en.ass"
            ass.write_text("[Events]\nFormat: Start, End, Text\nDialogue: 0:00:03.10,0:00:04.20,{x}Hello\\Nthere\n", encoding="utf-8")
            converted = animepi_web.subtitle_as_vtt(ass)
            self.assertIn("00:00:03.100 --> 00:00:04.200", converted)
            self.assertIn("Hello\nthere", converted)

    @mock.patch("animepi_web.subprocess.run")
    def test_mp4_filename_does_not_make_hevc_browser_playable(self, run):
        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp) / "episode.web.mp4"
            media.write_bytes(b"not actually inspected")
            run.return_value.stdout = '{"streams":[{"codec_type":"video","codec_name":"hevc","pix_fmt":"yuv420p"},{"codec_type":"audio","codec_name":"aac"}]}'
            status = animepi_web.browser_media_status(media)
            self.assertFalse(status["playable"])
            self.assertEqual(status["video_codec"], "hevc")

    @mock.patch("animepi_web.subprocess.run")
    def test_unselected_media_is_not_probed(self, run):
        with tempfile.TemporaryDirectory() as tmp:
            media = Path(tmp) / "episode.mp4"
            media.touch()
            self.assertEqual(animepi_web.browser_media_status(media, probe=False)["reason"], "unchecked")
            run.assert_not_called()

    @mock.patch("animepi_web.subprocess.run")
    def test_verified_index_avoids_probe_after_restart(self, run):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp)
            media = lib / "episode.mp4"
            media.write_bytes(b"verified")
            stat = media.stat()
            (lib / ".animepi_media_index.json").write_text(json.dumps({
                "version": 1,
                "items": {media.name: {
                    "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
                    "playable": True, "reason": "ready", "video_codec": "h264",
                    "audio_codec": "aac", "pixel_format": "yuv420p",
                }},
            }), encoding="utf-8")
            animepi_web.MEDIA_INDEX_CACHE.update({"path": None, "mtime_ns": None, "value": {}})
            status = animepi_web.browser_media_status(media, probe=False, cfg={"library_dir": str(lib)})
            self.assertTrue(status["playable"])
            run.assert_not_called()

    def test_conversion_queue_is_idempotent_and_prioritizes_latest_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            lib = Path(tmp)
            first = lib / "one.mkv"
            second = lib / "two.mkv"
            first.touch()
            second.touch()
            cfg = {"library_dir": str(lib)}
            animepi_web.queue_media_conversion(cfg, first.name)
            animepi_web.queue_media_conversion(cfg, second.name)
            animepi_web.queue_media_conversion(cfg, first.name)
            queued = animepi_web.load_json(lib / ".animepi_media_queue.json", [])
            self.assertEqual([item["video"] for item in queued], [first.name, second.name])

    def test_anilist_id_query_uses_valid_graphql(self):
        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return {"data": {"Media": {"id": 11061, "title": {}, "coverImage": {}}}}

        original = animepi_web.requests.post
        captured = {}
        try:
            def post(*args, **kwargs):
                captured.update(kwargs["json"])
                return Response()
            animepi_web.requests.post = post
            self.assertEqual(animepi_web.anilist_lookup("Hunter x Hunter", 11061)["id"], 11061)
        finally:
            animepi_web.requests.post = original
        self.assertNotIn("{'", captured["query"])

    def test_jimaku_season_inference_handles_sequels_and_final_season(self):
        self.assertEqual(animepi.infer_jimaku_season({"english_name": "JUJUTSU KAISEN Season 3: The Culling Game Part 1"}), 3)
        self.assertEqual(animepi.infer_jimaku_season({"name": "Shingeki no Kyojin 3 Part 2"}), 3)
        self.assertEqual(animepi.infer_jimaku_season({"english_name": "Attack on Titan Final Season Part 2"}), 4)

    def test_selects_configured_adaptation_and_rejects_movies(self):
        entries = [
            {"id": 1, "name": "HUNTER×HUNTER", "anilist_id": 136, "flags": {}},
            {"id": 2, "name": "HUNTER×HUNTER (2011)", "anilist_id": 11061, "flags": {}},
            {"id": 3, "name": "HUNTER×HUNTER: Phantom Rouge", "anilist_id": 13271, "flags": {"movie": True}},
        ]
        selected = animepi.select_jimaku_entries(entries, "Hunter x Hunter", {1}, {11061})
        self.assertEqual([item["id"] for item in selected], [2])

    def test_selects_only_the_local_season(self):
        entries = [
            {"id": 1, "english_name": "JUJUTSU KAISEN", "anilist_id": 113415, "flags": {}},
            {"id": 2, "english_name": "JUJUTSU KAISEN Season 2", "anilist_id": 145064, "flags": {}},
            {"id": 3, "english_name": "JUJUTSU KAISEN Season 3: The Culling Game Part 1", "anilist_id": 172463, "flags": {}},
        ]
        selected = animepi.select_jimaku_entries(entries, "Jujutsu Kaisen", {3}, {113415})
        self.assertEqual([(item["id"], item["target_season"]) for item in selected], [(3, 3)])

    def test_pairing_is_season_aware_and_supports_absolute_numbers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Series"
            stage = root / ".subs_jp" / "entry"
            (root / "Season 01").mkdir(parents=True)
            (root / "Season 02").mkdir()
            stage.mkdir(parents=True)
            (root / "Season 01" / "Series - S01E01.mkv").touch()
            second = root / "Season 02" / "Series - S02E01.mkv"
            second.touch()
            (stage / "Series S02E26.srt").write_text("correct season two")
            animepi._pair_subs(root, stage, target_season=2, episode_offset=25, overwrite=True)
            self.assertFalse((root / "Season 01" / "Series - S01E01.ja.srt").exists())
            self.assertEqual(second.with_suffix(".ja.srt").read_text(), "correct season two")


if __name__ == "__main__":
    unittest.main()
