import json
import tempfile
import time
import unittest
import signal
from pathlib import Path
from unittest import mock

from animepi_app.storage import Database
from animepi_app.subtitle_engine import (
    _cleanup_temporary_files,
    _merge_segments,
    _run_with_thermal_control,
    _run_whisper,
    _stabilize_segments_with_vad,
    lexical_correspondence,
)
from animepi_app.subtitles import (
    Anchor,
    Cue,
    SubtitleRepository,
    anchors_from_asr,
    apply_profile_correction,
    classify_cue,
    fit_transform,
    parse_subtitle,
    preflight_track,
    render_vtt,
    subtitle_profile,
)


class ParserClassificationTests(unittest.TestCase):
    def test_ass_filters_drawings_duplicates_and_alignment_noise(self):
        content = """[Script Info]
ScriptType: v4.00+
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,24,&H00FFFFFF,&H0,&H0,&H0,0,0,0,0,100,100,0,0,1,1,0,2,10,10,10,1
Style: Sign,Arial,24,&H00FFFFFF,&H0,&H0,&H0,0,0,0,0,100,100,0,0,1,1,0,2,10,10,10,1
Style: Karaoke,Arial,24,&H00FFFFFF,&H0,&H0,&H0,0,0,0,0,100,100,0,0,1,1,0,2,10,10,10,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:02.00,Default,A,0,0,0,,本当に行くの？
Dialogue: 1,0:00:01.00,0:00:02.00,Default,A,0,0,0,,本当に行くの？
Dialogue: 0,0:00:02.00,0:00:03.00,Karaoke,,0,0,0,,{\\k20}la {\\k20}la
Dialogue: 0,0:00:03.00,0:00:04.00,Sign,,0,0,0,,駅前
Dialogue: 0,0:00:04.00,0:00:05.00,Default,,0,0,0,,{\\p1}m 0 0 l 10 10
Dialogue: 0,0:00:05.00,0:00:06.00,Default,,0,0,0,,[door closes]
"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.ass"
            path.write_text(content, encoding="utf-8")
            cues = parse_subtitle(path)
        profile = subtitle_profile(cues)
        self.assertEqual(profile["dialogue"], 1)
        self.assertEqual(profile["kinds"]["song"], 1)
        self.assertEqual(profile["kinds"]["sign"], 1)
        self.assertEqual(profile["kinds"]["sdh"], 1)
        self.assertEqual(len(cues), 4)

    def test_cue_classifier_handles_vector_karaoke_sign_and_sdh(self):
        self.assertEqual(classify_cue("{\\p1}m 0 0 l 4 4", "m 0 0 l 4 4")[0], "drawing")
        self.assertEqual(classify_cue("{\\k30}hello", "hello")[0], "song")
        self.assertEqual(classify_cue("Station", "Station", "Sign")[0], "sign")
        self.assertEqual(classify_cue("[music]", "[music]")[0], "sdh")


class AlignmentV2Tests(unittest.TestCase):
    WORDS = [
        "amber", "bridge", "candle", "driven", "ember", "forest", "garden", "harbor",
        "island", "jacket", "kernel", "lantern", "meadow", "needle", "orbit", "paper",
        "quartz", "river", "silver", "temple", "umber", "velvet", "window", "yellow",
    ]

    def test_english_alignment_is_independent_and_supports_split_asr(self):
        cues = []
        segments = []
        for index, word in enumerate(self.WORDS):
            start = index * 4000
            cues.append(Cue(str(index), start, start + 2200, f"{word} signal confirmed"))
            segments.extend([
                {"start_ms": start + 1200, "end_ms": start + 1900, "text": word},
                {"start_ms": start + 1900, "end_ms": start + 3400, "text": "signal confirmed"},
            ])
        anchors = anchors_from_asr(cues, segments, "en")
        transform = fit_transform(anchors, cues[-1].end_ms)
        self.assertGreaterEqual(len(anchors), 20)
        self.assertAlmostEqual(transform.offset_ms, 1200, delta=250)
        self.assertTrue(transform.auto_apply)

    def test_many_subtitle_cues_can_share_one_asr_segment(self):
        cues = [
            Cue("a", 1000, 1800, "we have to leave"),
            Cue("b", 1800, 2600, "there is no time"),
            Cue("c", 5000, 6000, "close the gate"),
        ]
        segments = [
            {"start_ms": 2100, "end_ms": 3800, "text": "we have to leave there is no time"},
            {"start_ms": 6100, "end_ms": 7200, "text": "close the gate"},
        ]
        anchors = anchors_from_asr(cues, segments, "en")
        self.assertEqual(len(anchors), 3)
        self.assertLess(anchors[0].video_ms, anchors[1].video_ms)

    def test_wrong_episode_is_rejected_before_analysis(self):
        cues = [Cue(str(index), index * 60_000, index * 60_000 + 2000, "dialogue") for index in range(82)]
        reason = preflight_track(cues, 24 * 60_000, "en")
        self.assertIn("different media", reason)

    def test_lexical_mismatch_evidence_is_near_zero(self):
        cues = [Cue("1", 0, 1000, "the northern gate is open")]
        segments = [{"start_ms": 0, "end_ms": 1000, "text": "purple bicycle astronomy"}]
        self.assertLess(lexical_correspondence(cues, segments, "en"), 0.01)

    def test_chunk_overlap_deduplicates_identical_segments(self):
        chunks = [
            [{"start_ms": 294_000, "end_ms": 296_000, "text": "same", "words": []}],
            [{"start_ms": 294_500, "end_ms": 296_500, "text": "same", "words": []},
             {"start_ms": 297_000, "end_ms": 299_000, "text": "next", "words": []}],
        ]
        self.assertEqual([item["text"] for item in _merge_segments(chunks)], ["same", "next"])

    def test_whisper_json_extension_is_appended_to_uuid_basename(self):
        with tempfile.TemporaryDirectory() as tmp:
            output_base = Path(tmp) / "whisper_ja_0000.randomuuid"

            class CompleteProcess:
                returncode = 0

                def poll(self):
                    return 0

            def write_whisper_output(*_args, **_kwargs):
                Path(f"{output_base}.json").write_text('{"transcription":[]}', encoding="utf-8")
                return CompleteProcess()

            with mock.patch("animepi_app.subtitle_engine.subprocess.Popen", side_effect=write_whisper_output):
                payload = _run_whisper("whisper", "model", "vad", "audio.wav", output_base)

        self.assertEqual(payload, {"transcription": []})

    def test_active_whisper_chunk_pauses_and_resumes_at_thermal_limit(self):
        class Process:
            returncode = 0

            def __init__(self):
                self.polls = iter((None, None, None, None, None, 0))
                self.signals = []

            def poll(self):
                return next(self.polls, 0)

            def send_signal(self, value):
                self.signals.append(value)

        process = Process()
        temperatures = iter((79, 75, 69, 65))
        with mock.patch("animepi_app.subtitle_engine.subprocess.Popen", return_value=process), \
                mock.patch("animepi_app.subtitle_engine.cpu_temperature_c",
                           side_effect=lambda: next(temperatures, 65)), \
                mock.patch("animepi_app.subtitle_engine.time.sleep"):
            _run_with_thermal_control(["whisper"], 78, 70, 60)

        self.assertEqual(process.signals, [signal.SIGSTOP, signal.SIGCONT])

    def test_vad_stabilizes_long_silence_and_filtered_word_clock(self):
        segments = [{
            "start_ms": 44_730, "end_ms": 258_430, "text": "dialogue",
            "words": [
                {"text": "[_BEG_]", "start_ms": 8400, "end_ms": 8400},
                {"text": "dia", "start_ms": 8400, "end_ms": 9000},
                {"text": "logue", "start_ms": 9000, "end_ms": 10_000},
            ],
        }]
        vad = [{"start_ms": 44_190, "end_ms": 44_730}, {"start_ms": 256_550, "end_ms": 258_430}]

        stabilized = _stabilize_segments_with_vad(segments, vad)[0]

        self.assertEqual((stabilized["start_ms"], stabilized["end_ms"]), (256_550, 258_430))
        self.assertEqual([word["text"] for word in stabilized["words"]], ["dia", "logue"])
        self.assertEqual(stabilized["words"][0]["start_ms"], 256_550)
        self.assertEqual(stabilized["words"][-1]["end_ms"], 258_430)

    def test_vad_corrects_normal_segment_start_inherited_from_prior_speech(self):
        segments = [{"start_ms": 28_990, "end_ms": 37_890, "text": "dialogue", "words": []}]
        vad = [
            {"start_ms": 27_490, "end_ms": 28_990},
            {"start_ms": 35_270, "end_ms": 37_890},
        ]

        stabilized = _stabilize_segments_with_vad(segments, vad)[0]

        self.assertEqual((stabilized["start_ms"], stabilized["end_ms"]), (35_270, 37_890))

    def test_vad_keeps_short_speech_groups_from_one_asr_segment_together(self):
        segments = [{"start_ms": 25_630, "end_ms": 28_990, "text": "dialogue", "words": []}]
        vad = [
            {"start_ms": 25_630, "end_ms": 26_370},
            {"start_ms": 27_490, "end_ms": 28_990},
        ]

        stabilized = _stabilize_segments_with_vad(segments, vad)[0]

        self.assertEqual((stabilized["start_ms"], stabilized["end_ms"]), (25_630, 28_990))

    def test_interrupted_analysis_cleanup_preserves_completed_chunks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("audio_0000.uuid.wav", "whisper_ja_0000.uuid.json", "ja_0000.json", "vad.json"):
                (root / name).write_text("data", encoding="utf-8")

            _cleanup_temporary_files(root)

            self.assertFalse((root / "audio_0000.uuid.wav").exists())
            self.assertFalse((root / "whisper_ja_0000.uuid.json").exists())
            self.assertTrue((root / "ja_0000.json").exists())
            self.assertTrue((root / "vad.json").exists())


class PersistenceAndCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.database = Database(Path(self.tmp.name) / "animepi.db")
        now = int(time.time())
        with self.database.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT INTO media_sources(id,relative_path,fingerprint,probe,timeline_origin_ms,updated_at) VALUES(?,?,?,?,?,?)",
                ("source", "episode.mkv", "fingerprint", "{}", 0, now),
            )

    def tearDown(self):
        self.tmp.cleanup()

    def test_adjustments_are_revisioned_and_undoable(self):
        repo = SubtitleRepository(self.database)
        first = repo.save_adjustment("profile", "source", "track", 100, [])
        second = repo.save_adjustment("profile", "source", "track", 200, [])
        restored = repo.undo_adjustment("profile", "source", "track")
        self.assertEqual((first["revision"], second["revision"]), (1, 2))
        self.assertEqual(restored["delta_ms"], 100)
        self.assertEqual(restored["revision"], 3)

    def test_two_manual_anchors_fit_offset_and_drift(self):
        correction = {"delta_ms": 0, "anchors": [
            {"subtitle_ms": 10_000, "video_ms": 10_200},
            {"subtitle_ms": 110_000, "video_ms": 110_700},
        ]}
        self.assertAlmostEqual(apply_profile_correction(60_000, correction), 60_450, delta=1)

    def test_rendering_uses_refined_timing_then_profile_correction(self):
        cues = [Cue("cue", 1000, 2000, "hello")]
        rendered = render_vtt(
            cues, cue_timings={"cue": {"start_ms": 1500, "end_ms": 2500}},
            profile_adjustment={"delta_ms": 100, "anchors": []}, timeline_origin_ms=50,
        )
        self.assertIn("00:00:01.550 --> 00:00:02.550", rendered)


if __name__ == "__main__":
    unittest.main()
