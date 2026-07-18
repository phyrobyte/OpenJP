import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import animepi_learning as learning
from animepi_app.jobs import JobRepository
from animepi_app.media import MediaRepository, PROFILES, direct_playable, rendition_mode, source_fingerprint
from animepi_app.storage import Database, DocumentRepository
from animepi_app.subtitles import Anchor, fit_transform, parse_subtitle, render_vtt


class StorageTests(unittest.TestCase):
    def test_json_migration_is_idempotent_and_preserves_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "state.json"
            source.write_text(json.dumps({"profiles": {"default": {"progress": {"ep": 12}}}}))
            database = Database(Path(tmp) / "animepi.db")
            repository = DocumentRepository(database)
            result = repository.import_json("web_state", source)
            self.assertEqual(result["status"], "imported")
            self.assertEqual(repository.load("web_state")["profiles"]["default"]["progress"]["ep"], 12)
            self.assertTrue(Path(result["backup"]).is_file())
            self.assertEqual(repository.import_json("web_state", source)["status"], "already_imported")
            self.assertTrue(database.health()["ok"])

            exported = repository.export_all(Path(tmp) / "export")
            self.assertEqual(json.loads(Path(exported[0]).read_text())["profiles"]["default"]["progress"]["ep"], 12)

            backup = database.backup(Path(tmp) / "backup.db")
            repository.save("web_state", {"changed": True})
            database.restore(backup)
            self.assertIn("profiles", repository.load("web_state"))

    def test_job_deduplication_claim_and_expired_lease_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = JobRepository(Database(Path(tmp) / "animepi.db"))
            first = jobs.enqueue("media-rendition", {"id": 1}, dedupe_key="same")
            second = jobs.enqueue("media-rendition", {"id": 2}, dedupe_key="same")
            self.assertEqual(first["id"], second["id"])
            claimed = jobs.claim("worker", ("media-rendition",), lease_seconds=-1)
            self.assertEqual(claimed["status"], "running")
            reclaimed = jobs.claim("worker-2", ("media-rendition",))
            self.assertEqual(reclaimed["id"], first["id"])
            self.assertEqual(jobs.complete(first["id"])["status"], "completed")

    def test_worker_startup_recovers_only_its_running_job_kinds(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = JobRepository(Database(Path(tmp) / "animepi.db"))
            subtitle = jobs.enqueue("subtitle-sync")
            media = jobs.enqueue("media-rendition")
            jobs.claim("subtitle-worker", ("subtitle-sync",), lease_seconds=3600)
            jobs.claim("media-worker", ("media-rendition",), lease_seconds=3600)

            self.assertEqual(jobs.recover_interrupted(("subtitle-sync",)), 1)
            self.assertEqual(jobs.get(subtitle["id"])["status"], "queued")
            self.assertEqual(jobs.get(media["id"])["status"], "running")


class MediaPolicyTests(unittest.TestCase):
    def test_media_policy_prefers_direct_then_remux_then_transcode(self):
        direct = {"container": "mp4", "video_codec": "h264", "pixel_format": "yuv420p", "audio_codec": "aac"}
        self.assertTrue(direct_playable(direct))
        self.assertEqual(rendition_mode(direct), "direct")
        self.assertEqual(rendition_mode({**direct, "container": "mkv"}), "remux")
        hevc = {**direct, "video_codec": "hevc", "pixel_format": "yuv420p10le"}
        self.assertEqual(rendition_mode(hevc, allow_hevc=False), "transcode")
        self.assertEqual(rendition_mode(hevc, allow_hevc=True), "hevc-remux")
        self.assertEqual(
            [item["name"] for item in PROFILES],
            ["720p-superfast", "540p-veryfast", "480p-veryfast", "480p-ultrafast"],
        )

    def test_fingerprinting_never_changes_source_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "episode.mkv"
            source.write_bytes(b"source media" * 1000)
            before = hashlib.sha256(source.read_bytes()).hexdigest()
            first = source_fingerprint(source)
            second = source_fingerprint(source)
            self.assertEqual(first, second)
            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), before)

    def test_status_does_not_create_a_rendition_job_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "episode.mkv"
            source.write_bytes(b"media")
            database = Database(Path(tmp) / "animepi.db")
            repository = MediaRepository(database, tmp, Path(tmp) / "cache")
            summary = {
                "container": "mkv", "video_codec": "hevc", "pixel_format": "yuv420p10le",
                "audio_codec": "aac", "audio_index": 1, "start_time": 0, "duration": 120,
            }
            with mock.patch("animepi_app.media.probe", return_value=summary):
                status = repository.status("episode.mkv", allow_hevc=True)
            self.assertEqual(status["state"], "idle")
            with database.connect() as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM renditions").fetchone()[0], 0)


class SubtitleAlignmentTests(unittest.TestCase):
    def test_parser_and_vtt_renderer_use_canonical_milliseconds(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "episode.ja.srt"
            source.write_text("1\n00:00:01,250 --> 00:00:02,500\n日本語です\n", encoding="utf-8")
            cues = parse_subtitle(source)
            self.assertEqual((cues[0].start_ms, cues[0].end_ms), (1250, 2500))
            self.assertIn("00:00:01.250 --> 00:00:02.500", render_vtt(cues))

    def test_robust_fit_recovers_offset_and_drift_with_outlier(self):
        anchors = []
        for index in range(20):
            subtitle_ms = index * 60_000
            anchors.append(Anchor(subtitle_ms, subtitle_ms * 1.001 + 1250, 1.0))
        anchors.append(Anchor(300_000, 900_000, 0.2))
        transform = fit_transform(anchors, 20 * 60_000)
        self.assertAlmostEqual(transform.offset_ms, 1250, delta=5)
        self.assertAlmostEqual(transform.drift_ppm, 1000, delta=20)
        self.assertTrue(transform.auto_apply)
        self.assertLess(transform.median_residual_ms, 10)

    def test_piecewise_fit_reduces_proven_non_linear_residuals(self):
        anchors = []
        for index in range(36):
            subtitle_ms = index * 30_000
            local = 500 if 8 <= index < 18 else -450 if 24 <= index < 34 else 0
            anchors.append(Anchor(subtitle_ms, subtitle_ms + 900 + local, 1.0))
        transform = fit_transform(anchors, 36 * 30_000)
        self.assertTrue(transform.segments)
        self.assertLess(transform.median_residual_ms, 150)
        self.assertAlmostEqual(transform.apply(300_000), 301_400, delta=180)


class AnkiContractTests(unittest.TestCase):
    def test_capability_contract_accepts_managed_schema_and_existing_mapping(self):
        profile = {"anki_devices": {"dev": {"id": "dev", "revoked": False}}}
        learning.ensure_profile(profile)
        learning.record_capabilities(profile, "dev", {
            "protocol_version": 2,
            "models": [
                {"name": "AnimePi Immersion", "fields": ["Sentence", "Expression", "Meaning", "AnimePiID"]},
                {"name": "Snow", "fields": ["Front", "Back"]},
            ],
            "decks": [{"name": "AnimePi Immersion"}, {"name": "Snow"}],
        })
        self.assertTrue(learning.anki_target_status(
            profile, "AnimePi Immersion", "AnimePi Immersion", {"Sentence": "x"}
        )["valid"])
        self.assertTrue(learning.anki_target_status(profile, "Snow", "Snow", {"Front": "x"})["valid"])
        self.assertFalse(learning.anki_target_status(profile, "Missing", "Snow", {"Front": "x"})["valid"])

    def test_outbox_leases_and_blocks_permanent_schema_errors(self):
        profile = {}
        item = learning.queue_note(profile, {"lemma": "見る", "fields": {"Front": "見る"}}, now=100)
        leased = learning.pending_notes(profile, 3, device_id="dev", now=101)
        self.assertEqual(leased[0]["status"], "leased")
        result = learning.record_export_result(profile, item["id"], {
            "ok": False, "error": "None of the configured AnimePi fields exist in this note type.",
        })
        self.assertEqual(result["status"], "blocked")


class WebVisualContractTests(unittest.TestCase):
    def test_reformed_surfaces_keep_the_original_component_language(self):
        web_root = Path(__file__).resolve().parents[1] / "web"
        index = (web_root / "index.html").read_text(encoding="utf-8")
        styles = (web_root / "styles.css").read_text(encoding="utf-8")

        self.assertIn('class="panel study-controls player-tools"', index)
        self.assertIn('class="learning-dialog sync-dialog"', index)
        self.assertIn('class="episode-menu-popover"', index)
        self.assertIn('id="onboardingView"', index)
        self.assertIn('id="startOnboardingBtn"', index)
        self.assertEqual(index.count('data-onboarding-step="'), 6)
        learning_view = index.split('<section id="learningView"', 1)[1].split('<section id="settingsView"', 1)[0]
        self.assertEqual(learning_view.count('class="panel page-panel'), 4)
        self.assertNotIn('class="learning-band', learning_view)
        self.assertIn(".subtitle-track-row.selected { border-color: var(--pink); }", styles)
        self.assertIn("overflow: visible;", styles.split(".player-tools {", 1)[1].split("}", 1)[0])
        self.assertIn("bottom: calc(100% + 8px)", styles)

        app = (web_root / "app.js").read_text(encoding="utf-8")
        self.assertIn("RECENT_PROGRESS_CACHE_PREFIX + profileId", app)
        self.assertIn(".slice(0, 10)", app)
        self.assertIn("cacheRecentProgress();", app)
        self.assertIn("async function advanceOnboarding", app)
        self.assertIn("/api/onboarding/", app)
        self.assertIn("document.querySelector('.transcript').hidden = false;", app)
        self.assertNotIn('#playerView[data-subtitle-mode="overlay"] .player-shell', styles)


if __name__ == "__main__":
    unittest.main()
