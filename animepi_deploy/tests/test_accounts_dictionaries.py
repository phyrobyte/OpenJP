import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import animepi_web


class SourceQueueTests(unittest.TestCase):
    def test_app_routes_are_explicit_and_do_not_shadow_api_or_media(self):
        for path in (
            "/library", "/watch/attack-on-titan", "/watch/attack-on-titan/s01e01",
            "/learn/report", "/sources/queue", "/settings/player", "/onboarding",
        ):
            self.assertTrue(animepi_web.is_app_route(path), path)
        for path in ("/api/state", "/media/episode.mp4", "/static/app.js", "/watching"):
            self.assertFalse(animepi_web.is_app_route(path), path)

    def test_remove_tracked_source_requires_matching_title(self):
        cfg = {"series": [{"title": "First"}, {"title": "Second"}]}
        with self.assertRaises(ValueError):
            animepi_web.remove_tracked_source(cfg, 0, "Second")
        self.assertEqual([item["title"] for item in cfg["series"]], ["First", "Second"])
        removed = animepi_web.remove_tracked_source(cfg, 1, "Second")
        self.assertEqual(removed["title"], "Second")
        self.assertEqual([item["title"] for item in cfg["series"]], ["First"])

    def test_prune_source_candidates_only_removes_selected_series(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "acquisition.json"
            path.write_text(json.dumps({
                "seen": {"keep": True},
                "candidates": [
                    {"series": "Remove Me", "id": "one"},
                    {"series": "Keep Me", "id": "two"},
                ],
            }), encoding="utf-8")
            removed = animepi_web.prune_source_candidates({"state_file": str(path)}, "Remove Me")
            saved = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(removed, 1)
            self.assertEqual(saved["candidates"], [{"series": "Keep Me", "id": "two"}])
            self.assertEqual(saved["seen"], {"keep": True})

    @patch("animepi_web.acquisition.existing_episode_keys", return_value=set())
    @patch("animepi_web.acquisition.transmission_items", return_value=[])
    @patch("animepi_web.acquisition.nyaa_search")
    def test_on_demand_preview_hides_magnet_and_preserves_it_server_side(
        self, search, _transmission, _existing,
    ):
        search.return_value = [{
            "name": "[SubsPlease] Jujutsu Kaisen S01E01 (1080p).mkv",
            "id": "torrent-1", "magnet": "magnet:?xt=urn:btih:secret",
            "seeders": 42, "size": "1.4 GiB", "_subcategory_verified": True,
        }]
        with tempfile.TemporaryDirectory() as td:
            cfg = {
                "library_dir": td,
                "acquisition": {"trusted_groups": ["SubsPlease"], "max_pending_global": 8},
            }
            result = animepi_web.preview_on_demand(cfg, {
                "title": "Jujutsu Kaisen", "query": "Jujutsu Kaisen",
                "expected_season": 1, "quality": "1080p", "allow_batches": True,
            })
            self.assertEqual(result["counts"]["accepted"], 1)
            self.assertNotIn("magnet", result["candidates"][0])
            saved = json.loads((Path(td) / ".animepi_on_demand.json").read_text())
            candidate = saved["previews"][result["preview_id"]]["candidates"][0]
            self.assertEqual(candidate["magnet"], "magnet:?xt=urn:btih:secret")

    @patch("animepi_web.acquisition.existing_episode_keys", return_value=set())
    @patch("animepi_web.acquisition.transmission_items", return_value=[])
    @patch("animepi_web.acquisition.torrent_client")
    @patch("animepi_web.acquisition.nyaa_search")
    def test_on_demand_confirmation_queues_without_idle_daily_budget(
        self, search, torrent_client, _transmission, _existing,
    ):
        search.return_value = [{
            "name": "[SubsPlease] Jujutsu Kaisen 2nd Season - 03 (1080p).mkv",
            "id": "torrent-2", "magnet": "magnet:?xt=urn:btih:queue-me",
            "_subcategory_verified": True,
        }]
        client = Mock()
        torrent_client.return_value = client
        with tempfile.TemporaryDirectory() as td:
            cfg = {
                "library_dir": td,
                "acquisition": {"trusted_groups": ["SubsPlease"], "max_pending_global": 1},
            }
            preview = animepi_web.preview_on_demand(cfg, {
                "title": "Jujutsu Kaisen Season 2", "query": "Jujutsu Kaisen 2nd Season",
                "aliases": ["Jujutsu Kaisen"], "expected_season": 2,
                "quality": "1080p", "allow_batches": True,
            })
            candidate = preview["candidates"][0]
            queued = animepi_web.queue_on_demand(cfg, preview["preview_id"], candidate["id"])
            self.assertEqual(queued["action"], "queued")
            client.add_magnet.assert_called_once_with("magnet:?xt=urn:btih:queue-me")


class AccountSecurityTests(unittest.TestCase):
    def test_registration_is_closed_after_initial_setup_by_default(self):
        self.assertFalse(animepi_web.default_state()["settings"]["open_registration"])

    def test_nested_config_secrets_are_redacted(self):
        public = animepi_web.public_config({
            "transmission": {"username": "pi", "password": "secret"},
            "provider": {"api_token": "token", "endpoint": "local"},
        })
        self.assertNotIn("password", public["transmission"])
        self.assertTrue(public["transmission"]["has_password"])
        self.assertNotIn("api_token", public["provider"])
        self.assertTrue(public["provider"]["has_api_token"])

    def test_oldest_legacy_account_is_migrated_to_admin(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = {"library_dir": td}
            state = animepi_web.default_state()
            state["accounts"] = {
                "later": {"created": 20, "profile_id": "default"},
                "first": {"created": 10, "profile_id": "default"},
            }
            animepi_web.save_state(cfg, state)
            migrated = animepi_web.load_state(cfg)
            self.assertEqual(migrated["accounts"]["first"]["role"], "admin")
            self.assertEqual(migrated["accounts"]["later"]["role"], "learner")

    def test_password_hash_round_trip_and_wrong_password(self):
        record = animepi_web.password_record("correct horse battery staple")
        self.assertNotIn("correct", json.dumps(record))
        self.assertTrue(animepi_web.verify_password("correct horse battery staple", record))
        self.assertFalse(animepi_web.verify_password("wrong password", record))

    def test_short_password_is_rejected(self):
        with self.assertRaises(ValueError):
            animepi_web.password_record("short")

    def test_public_state_does_not_expose_accounts_or_sessions(self):
        state = animepi_web.default_state()
        state["accounts"]["alice"] = {"password": {"hash": "secret"}}
        state["auth_sessions"]["token"] = {"user_id": "alice"}
        public = animepi_web.public_state(state, "default")
        self.assertNotIn("accounts", public)
        self.assertNotIn("auth_sessions", public)
        self.assertEqual(list(public["profiles"]), ["default"])

    def test_public_state_strips_bridge_secrets_and_review_history(self):
        state = animepi_web.default_state()
        profile = state["profiles"]["default"]
        animepi_web.ensure_learning_profile(profile)
        profile["anki_reviews"] = {"1:2": {"rating": 4}}
        profile["anki_review_order"] = ["1:2"]
        profile["anki_pairings"] = {"hash": {"expires": 1}}
        profile["word_stats"] = {"large": {"lemma": "evidence"}}
        profile["anki_devices"] = {"d": {"id": "d", "token_hash": "secret"}}
        public_profile = animepi_web.public_state(state, "default")["profiles"]["default"]
        self.assertNotIn("anki_reviews", public_profile)
        self.assertNotIn("anki_review_order", public_profile)
        self.assertNotIn("anki_pairings", public_profile)
        self.assertNotIn("word_stats", public_profile)
        self.assertNotIn("token_hash", public_profile["anki_devices"]["d"])


class AniListSearchTests(unittest.TestCase):
    @patch("animepi_web.requests.post")
    def test_search_returns_selectable_title_variants(self, post):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"data": {"Page": {"media": [{
            "id": 123,
            "title": {"english": "Test Show", "romaji": "Test no Show", "native": "テスト"},
            "coverImage": {"medium": "https://img.test/cover.jpg", "color": "#123456"},
            "averageScore": 81,
            "seasonYear": 2026,
            "episodes": 12,
            "format": "TV",
            "status": "FINISHED",
        }]}}}
        post.return_value = response

        result = animepi_web.anilist_search("test")

        self.assertEqual(result[0]["title"], "Test Show")
        self.assertEqual(result[0]["romaji"], "Test no Show")
        self.assertEqual(result[0]["id"], 123)
        self.assertEqual(post.call_args.kwargs["timeout"], 15)

    @patch("animepi_web.requests.post")
    def test_search_rejects_too_short_queries_without_network(self, post):
        with self.assertRaises(ValueError):
            animepi_web.anilist_search("a")
        post.assert_not_called()


class DictionaryImportTests(unittest.TestCase):
    def test_json_dictionary_normalizes_common_fields(self):
        payload = json.dumps([
            {"term": "食べる", "reading": "たべる", "definitions": ["to eat", "to consume"]}
        ])
        entries = animepi_web.normalize_dictionary_entries(payload)
        self.assertEqual(entries[0]["kanji"], ["食べる"])
        self.assertEqual(entries[0]["kana"], ["たべる"])
        self.assertEqual(entries[0]["senses"][0]["gloss"], ["to eat", "to consume"])

    def test_csv_dictionary_supports_semicolon_glosses(self):
        entries = animepi_web.normalize_dictionary_entries(
            "term,reading,definition\n見る,みる,to see;to watch\n", "csv"
        )
        self.assertEqual(entries[0]["senses"][0]["gloss"], ["to see", "to watch"])

    def test_empty_dictionary_is_rejected(self):
        with self.assertRaises(ValueError):
            animepi_web.normalize_dictionary_entries("[]")


class StoragePlannerTests(unittest.TestCase):
    def test_generated_copy_and_cold_watched_series_are_previewed(self):
        with tempfile.TemporaryDirectory() as td:
            lib = Path(td) / "library"
            episode_dir = lib / "Test Show" / "Season 01"
            episode_dir.mkdir(parents=True)
            video = episode_dir / "Test Show - S01E01.mkv"
            web = episode_dir / "Test Show - S01E01.web.mp4"
            video.write_bytes(b"original")
            web.write_bytes(b"generated")
            rel = str(video.relative_to(lib))
            (lib / "manifest.json").write_text(json.dumps({"series": [{
                "title": "Test Show", "seasons": [{"season": 1, "episodes": [{"episode": 1, "video": rel}]}]
            }]}))
            state = animepi_web.default_state()
            state["profiles"]["default"]["progress"][rel] = {
                "time": 95, "duration": 100, "updated": int(time.time()) - 40 * 86400
            }
            state["settings"]["storage"]["archive_dir"] = str(Path(td) / "archive")
            animepi_web.MANIFEST_CACHE.update({"path": None, "mtime_ns": None, "value": None})
            plan = animepi_web.storage_plan({"library_dir": str(lib)}, state, "default")
            ids = {item["id"] for item in plan["candidates"]}
            self.assertIn(f"web:{web.relative_to(lib)}", ids)
            self.assertIn("series:Test Show", ids)


class MediaRangeTests(unittest.TestCase):
    def test_http_range_parser_supports_common_video_requests(self):
        parse = animepi_web.AnimePiHandler.parse_range
        self.assertEqual(parse(None, "bytes=0-99", 1000), (0, 99))
        self.assertEqual(parse(None, "bytes=900-", 1000), (900, 999))
        self.assertEqual(parse(None, "bytes=-100", 1000), (900, 999))
        self.assertEqual(parse(None, "bytes=900-2000", 1000), (900, 999))

    def test_http_range_parser_rejects_unsatisfiable_ranges(self):
        parse = animepi_web.AnimePiHandler.parse_range
        self.assertIsNone(parse(None, "bytes=1000-", 1000))
        self.assertIsNone(parse(None, "bytes=20-10", 1000))
        self.assertIsNone(parse(None, "items=0-1", 1000))


class TransmissionListTests(unittest.TestCase):
    def test_variable_width_columns_and_starred_ids_are_parsed(self):
        output = """    ID    Done       Have  ETA            Up    Down  Ratio  Status       Name
    21*   42.5%    5.17 GB  2 hrs         0.0     3.2   0.00  Downloading  [SubsPlease] Test Show - 01.mkv
     8    100%   16.20 GB  Done          0.0     0.0   0.00  Idle         Another.Show.S01E01.mkv
Sum:              21.37 GB                0.0     3.2
"""
        rows = animepi_web.parse_transmission_list(output)
        self.assertEqual(rows[0]["id"], 21)
        self.assertEqual(rows[0]["done"], "42.5%")
        self.assertEqual(rows[0]["have"], "5.17 GB")
        self.assertEqual(rows[0]["eta"], "2 hrs")
        self.assertEqual(rows[0]["status"], "Downloading")
        self.assertEqual(rows[0]["name"], "[SubsPlease] Test Show - 01.mkv")
        self.assertEqual(rows[1]["name"], "Another.Show.S01E01.mkv")


if __name__ == "__main__":
    unittest.main()
