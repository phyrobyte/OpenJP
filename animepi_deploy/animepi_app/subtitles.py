"""Canonical subtitle parsing, synchronization, and VTT rendering."""

from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
import subprocess
import tempfile
import time
import unicodedata
import uuid
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
from pathlib import Path

try:
    import pysubs2
except ImportError:  # pragma: no cover - production dependencies install it.
    pysubs2 = None


ENGINE_VERSION = "animepi-sync-1"


@dataclass(frozen=True)
class Cue:
    id: str
    start_ms: int
    end_ms: int
    text: str

    @property
    def midpoint_ms(self):
        return (self.start_ms + self.end_ms) / 2.0


@dataclass(frozen=True)
class Anchor:
    subtitle_ms: float
    video_ms: float
    score: float = 1.0


@dataclass(frozen=True)
class SyncTransform:
    offset_ms: float
    drift_ppm: float
    segments: tuple
    confidence: float
    anchors: int
    coverage: float
    median_residual_ms: float
    auto_apply: bool

    def apply(self, subtitle_ms):
        value = float(subtitle_ms) * (1.0 + self.drift_ppm / 1_000_000.0) + self.offset_ms
        for segment in self.segments:
            if segment["start_ms"] <= subtitle_ms <= segment["end_ms"]:
                if "delta_start_ms" in segment:
                    width = max(1.0, segment["end_ms"] - segment["start_ms"])
                    ratio = max(0.0, min(1.0, (subtitle_ms - segment["start_ms"]) / width))
                    value += segment["delta_start_ms"] + ratio * (
                        segment["delta_end_ms"] - segment["delta_start_ms"]
                    )
                else:
                    value += segment.get("delta_ms", 0)
                break
        return max(0.0, value)


def file_fingerprint(path):
    path = Path(path)
    stat = path.stat()
    digest = hashlib.sha256()
    digest.update(f"{stat.st_size}\0{stat.st_mtime_ns}".encode())
    with path.open("rb") as handle:
        digest.update(handle.read(1024 * 1024))
        if stat.st_size > 1024 * 1024:
            handle.seek(max(0, stat.st_size - 1024 * 1024))
            digest.update(handle.read(1024 * 1024))
    return digest.hexdigest()


def normalize_text(value):
    value = unicodedata.normalize("NFKC", str(value or ""))
    value = re.sub(r"\{[^}]*\}|<[^>]+>", "", value)
    value = value.replace("\\N", " ").replace("\n", " ")
    value = re.sub(r"[\s\W_]+", "", value, flags=re.UNICODE)
    return value.casefold()


def _fallback_parse(path):
    text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    stamp = re.compile(
        r"(?P<a>\d{1,2}:\d{2}:\d{2}[,.]\d{1,3})\s*-->\s*"
        r"(?P<b>\d{1,2}:\d{2}:\d{2}[,.]\d{1,3})"
    )

    def millis(value):
        hours, minutes, tail = value.replace(",", ".").split(":")
        seconds, fraction = tail.split(".")
        return ((int(hours) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + int(fraction.ljust(3, "0")[:3])

    cues = []
    lines = text.replace("\r", "").split("\n")
    index = 0
    while index < len(lines):
        match = stamp.search(lines[index])
        if not match:
            index += 1
            continue
        body = []
        index += 1
        while index < len(lines) and lines[index].strip():
            body.append(lines[index])
            index += 1
        cues.append(Cue(str(len(cues)), millis(match.group("a")), millis(match.group("b")), "\n".join(body).strip()))
    return cues


def parse_subtitle(path):
    path = Path(path)
    if pysubs2 is None:
        return _fallback_parse(path)
    subs = pysubs2.load(str(path), encoding="utf-8-sig", errors="replace")
    cues = []
    for event in subs:
        if event.is_comment or not event.text.strip():
            continue
        clean = re.sub(r"\{[^}]*\}", "", event.plaintext).strip()
        cues.append(Cue(str(len(cues)), max(0, int(event.start)), max(int(event.start) + 1, int(event.end)), clean))
    return cues


def _candidate_matches(cues, segments, threshold=0.24):
    normalized_cues = [normalize_text(cue.text) for cue in cues]
    normalized_segments = [normalize_text(item.get("text")) for item in segments]
    candidates = []
    for cue_index, cue_text in enumerate(normalized_cues):
        if len(cue_text) < 2:
            continue
        start = max(0, cue_index - 40)
        end = min(len(segments), cue_index + 41)
        for segment_index in range(start, end):
            segment_text = normalized_segments[segment_index]
            if len(segment_text) < 2:
                continue
            score = SequenceMatcher(None, cue_text, segment_text).ratio()
            if cue_text in segment_text or segment_text in cue_text:
                score = max(score, min(len(cue_text), len(segment_text)) / max(len(cue_text), len(segment_text)))
            if score >= threshold:
                candidates.append((score, cue_index, segment_index))
    candidates.sort(reverse=True)
    chosen = []
    used_cues = set()
    used_segments = set()
    for score, cue_index, segment_index in candidates:
        if cue_index in used_cues or segment_index in used_segments:
            continue
        if chosen and any(
            (cue_index < prior[1] and segment_index > prior[2])
            or (cue_index > prior[1] and segment_index < prior[2])
            for prior in chosen
        ):
            continue
        chosen.append((score, cue_index, segment_index))
        used_cues.add(cue_index)
        used_segments.add(segment_index)
    chosen.sort(key=lambda item: item[1])
    return chosen


def anchors_from_asr(cues, segments):
    anchors = []
    for score, cue_index, segment_index in _candidate_matches(cues, segments):
        segment = segments[segment_index]
        start = float(segment.get("start_ms", segment.get("start", 0) * 1000))
        end = float(segment.get("end_ms", segment.get("end", start / 1000) * 1000))
        anchors.append(Anchor(cues[cue_index].midpoint_ms, (start + end) / 2.0, score))
    return anchors


def _linear_fit(anchors):
    xs = [a.subtitle_ms for a in anchors]
    ys = [a.video_ms for a in anchors]
    x_mean = statistics.fmean(xs)
    y_mean = statistics.fmean(ys)
    denominator = sum((x - x_mean) ** 2 for x in xs)
    slope = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys)) / denominator if denominator else 1.0
    slope = max(0.97, min(1.03, slope))
    offset = statistics.median(y - slope * x for x, y in zip(xs, ys))
    return slope, offset


def fit_transform(anchors, subtitle_duration_ms, cue_count=0):
    anchors = list(anchors)
    if len(anchors) < 2:
        return SyncTransform(0, 0, (), 0, len(anchors), 0, math.inf, False)
    slope, offset = _linear_fit(anchors)
    residuals = [abs(a.video_ms - (slope * a.subtitle_ms + offset)) for a in anchors]
    median = statistics.median(residuals)
    cutoff = max(350.0, median * 3.5)
    inliers = [anchor for anchor, residual in zip(anchors, residuals) if residual <= cutoff]
    if len(inliers) >= 2 and len(inliers) != len(anchors):
        slope, offset = _linear_fit(inliers)
        residuals = [abs(a.video_ms - (slope * a.subtitle_ms + offset)) for a in inliers]
        median = statistics.median(residuals)
    segments = ()
    if len(inliers) >= 24 and median >= 80:
        ordered = sorted(inliers, key=lambda anchor: anchor.subtitle_ms)
        bucket_size = max(6, len(ordered) // 4)
        buckets = [ordered[index:index + bucket_size] for index in range(0, len(ordered), bucket_size)]
        if len(buckets) > 4:
            buckets[-2].extend(buckets[-1])
            buckets.pop()
        if len(buckets) >= 3 and all(len(bucket) >= 6 for bucket in buckets):
            knots = []
            for bucket in buckets:
                knot_x = statistics.median(anchor.subtitle_ms for anchor in bucket)
                knot_delta = statistics.median(
                    anchor.video_ms - (slope * anchor.subtitle_ms + offset) for anchor in bucket
                )
                knots.append((knot_x, max(-2000.0, min(2000.0, knot_delta))))
            candidate = [{
                "start_ms": 0.0,
                "end_ms": knots[0][0],
                "delta_start_ms": knots[0][1],
                "delta_end_ms": knots[0][1],
            }]
            for left, right in zip(knots, knots[1:]):
                candidate.append({
                    "start_ms": left[0], "end_ms": right[0],
                    "delta_start_ms": left[1], "delta_end_ms": right[1],
                })
            candidate.append({
                "start_ms": knots[-1][0],
                "end_ms": float(subtitle_duration_ms),
                "delta_start_ms": knots[-1][1],
                "delta_end_ms": knots[-1][1],
            })
            piecewise = SyncTransform(offset, (slope - 1.0) * 1_000_000, tuple(candidate), 0, 0, 0, 0, False)
            corrected = [abs(anchor.video_ms - piecewise.apply(anchor.subtitle_ms)) for anchor in inliers]
            corrected_median = statistics.median(corrected)
            if median - corrected_median >= max(50.0, median * 0.20):
                median = corrected_median
                segments = tuple(candidate)
    coverage = 0.0
    if subtitle_duration_ms > 0 and inliers:
        coverage = min(1.0, (max(a.subtitle_ms for a in inliers) - min(a.subtitle_ms for a in inliers)) / subtitle_duration_ms)
    text_score = statistics.fmean(a.score for a in inliers) if inliers else 0.0
    anchor_score = min(1.0, len(inliers) / 20.0)
    residual_score = max(0.0, 1.0 - median / 1000.0)
    confidence = round(0.30 * text_score + 0.25 * anchor_score + 0.25 * coverage + 0.20 * residual_score, 4)
    auto_apply = len(inliers) >= 12 and coverage >= 0.40 and confidence >= 0.80 and median <= 350
    return SyncTransform(round(offset, 3), round((slope - 1.0) * 1_000_000, 3), segments, confidence,
                         len(inliers), round(coverage, 4), round(median, 3), auto_apply)


def anchors_from_primary(primary_cues, secondary_cues, primary_transform):
    if not primary_cues or not secondary_cues:
        return []
    count = min(len(primary_cues), len(secondary_cues), 120)
    anchors = []
    for index in range(count):
        primary_index = round(index * (len(primary_cues) - 1) / max(1, count - 1))
        secondary_index = round(index * (len(secondary_cues) - 1) / max(1, count - 1))
        anchors.append(Anchor(
            secondary_cues[secondary_index].midpoint_ms,
            primary_transform.apply(primary_cues[primary_index].midpoint_ms),
            0.75,
        ))
    return anchors


def render_vtt(cues, transform=None, delta_ms=0):
    def timestamp(value):
        value = max(0, int(round(value)))
        hours, remainder = divmod(value, 3_600_000)
        minutes, remainder = divmod(remainder, 60_000)
        seconds, millis = divmod(remainder, 1000)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"

    output = ["WEBVTT", ""]
    for cue in cues:
        start = transform.apply(cue.start_ms) if transform else cue.start_ms
        end = transform.apply(cue.end_ms) if transform else cue.end_ms
        start += delta_ms
        end += delta_ms
        output.extend([f"{timestamp(start)} --> {timestamp(max(start + 1, end))}", cue.text, ""])
    return "\n".join(output)


def transform_from_record(value):
    if not value:
        return None
    if isinstance(value, str):
        value = json.loads(value)
    return SyncTransform(
        float(value.get("offset_ms", 0)), float(value.get("drift_ppm", 0)),
        tuple(value.get("segments") or ()), float(value.get("confidence", 0)),
        int(value.get("anchors", 0)), float(value.get("coverage", 0)),
        float(value.get("median_residual_ms", math.inf)), bool(value.get("auto_apply", False)),
    )


def whisper_segments(video, binary, model, vad_model, audio_index=None):
    with tempfile.TemporaryDirectory(prefix="animepi-sync-") as tmp:
        audio = Path(tmp) / "audio.wav"
        output = Path(tmp) / "result"
        mapping = f"0:{audio_index}" if audio_index is not None else "0:a:0"
        subprocess.run([
            "ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(video), "-map", mapping,
            "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(audio),
        ], check=True, timeout=3600)
        subprocess.run([
            str(binary), "--model", str(model), "--file", str(audio), "--language", "ja",
            "--output-json", "--output-file", str(output), "--vad", "--vad-model", str(vad_model),
            "--no-prints",
        ], check=True, timeout=12 * 3600)
        payload = json.loads(output.with_suffix(".json").read_text(encoding="utf-8"))
    result = []
    for item in payload.get("transcription", payload.get("segments", [])):
        offsets = item.get("offsets") or {}
        result.append({
            "text": item.get("text", ""),
            "start_ms": int(offsets.get("from", item.get("t0", 0) * 10)),
            "end_ms": int(offsets.get("to", item.get("t1", 0) * 10)),
        })
    return result


class SubtitleRepository:
    def __init__(self, database):
        self.database = database

    def register_track(self, source_id, relative_path, language, absolute_path):
        fingerprint = file_fingerprint(absolute_path)
        track_id = hashlib.sha256(f"{source_id}\0{relative_path}\0{fingerprint}".encode()).hexdigest()[:32]
        cue_count = len(parse_subtitle(absolute_path))
        now = int(time.time())
        with self.database.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT id FROM subtitle_tracks WHERE source_id=? AND relative_path=?",
                (source_id, relative_path),
            ).fetchone()
            if existing and existing["id"] != track_id:
                conn.execute("DELETE FROM subtitle_tracks WHERE id=?", (existing["id"],))
            conn.execute(
                """INSERT INTO subtitle_tracks(id,source_id,relative_path,language,fingerprint,cue_count,updated_at)
                   VALUES(?,?,?,?,?,?,?) ON CONFLICT(source_id,relative_path) DO UPDATE SET
                   language=excluded.language,fingerprint=excluded.fingerprint,
                   cue_count=excluded.cue_count,updated_at=excluded.updated_at""",
                (track_id, source_id, relative_path, language, fingerprint, cue_count, now),
            )
        return self.track(track_id)

    def track(self, track_id):
        with self.database.connect() as conn:
            row = conn.execute("SELECT * FROM subtitle_tracks WHERE id=?", (track_id,)).fetchone()
        return dict(row) if row else None

    def enqueue_sync(self, source_id, track_id, audio_fingerprint):
        now = int(time.time())
        sync_id = uuid.uuid4().hex
        with self.database.transaction(immediate=True) as conn:
            row = conn.execute(
                "SELECT * FROM subtitle_sync WHERE source_id=? AND track_id=? AND audio_fingerprint=? AND engine_version=?",
                (source_id, track_id, audio_fingerprint, ENGINE_VERSION),
            ).fetchone()
            if row:
                if row["status"] == "failed":
                    conn.execute("UPDATE subtitle_sync SET status='queued',error=NULL,updated_at=? WHERE id=?", (now, row["id"]))
                    row = conn.execute("SELECT * FROM subtitle_sync WHERE id=?", (row["id"],)).fetchone()
                return dict(row)
            conn.execute(
                """INSERT INTO subtitle_sync(id,source_id,track_id,audio_fingerprint,engine_version,status,created_at,updated_at)
                   VALUES(?,?,?,?,?,'queued',?,?)""",
                (sync_id, source_id, track_id, audio_fingerprint, ENGINE_VERSION, now, now),
            )
            row = conn.execute("SELECT * FROM subtitle_sync WHERE id=?", (sync_id,)).fetchone()
        return dict(row)

    def result(self, source_id, track_id):
        with self.database.connect() as conn:
            row = conn.execute(
                "SELECT * FROM subtitle_sync WHERE source_id=? AND track_id=? ORDER BY updated_at DESC LIMIT 1",
                (source_id, track_id),
            ).fetchone()
        value = dict(row) if row else None
        if value:
            value["transform"] = json.loads(value["transform"] or "{}")
        return value

    def sync(self, sync_id):
        with self.database.connect() as conn:
            row = conn.execute("SELECT * FROM subtitle_sync WHERE id=?", (sync_id,)).fetchone()
        value = dict(row) if row else None
        if value:
            value["transform"] = json.loads(value["transform"] or "{}")
        return value

    def claim(self, sync_id):
        with self.database.transaction(immediate=True) as conn:
            conn.execute("UPDATE subtitle_sync SET status='running',updated_at=? WHERE id=?",
                         (int(time.time()), sync_id))

    def fail(self, sync_id, error):
        with self.database.transaction(immediate=True) as conn:
            conn.execute("UPDATE subtitle_sync SET status='failed',error=?,updated_at=? WHERE id=?",
                         (str(error)[:2000], int(time.time()), sync_id))

    def ready_language(self, source_id, language):
        with self.database.connect() as conn:
            row = conn.execute(
                """SELECT s.*,t.relative_path,t.language FROM subtitle_sync s
                   JOIN subtitle_tracks t ON t.id=s.track_id
                   WHERE s.source_id=? AND t.language=? AND s.status IN ('ready','review')
                   ORDER BY s.confidence DESC,s.updated_at DESC LIMIT 1""",
                (source_id, language),
            ).fetchone()
        value = dict(row) if row else None
        if value:
            value["transform"] = json.loads(value["transform"] or "{}")
        return value

    def adjustment(self, profile_id, source_id, track_id=None):
        track_id = track_id or ""
        with self.database.connect() as conn:
            row = conn.execute(
                "SELECT * FROM subtitle_adjustments WHERE profile_id=? AND source_id=? AND track_id=?",
                (profile_id, source_id, track_id),
            ).fetchone()
        value = dict(row) if row else {"delta_ms": 0, "anchors": "[]"}
        value["anchors"] = json.loads(value.get("anchors") or "[]")
        return value

    def save_adjustment(self, profile_id, source_id, track_id=None, delta_ms=0, anchors=None):
        track_id = track_id or ""
        now = int(time.time())
        with self.database.transaction(immediate=True) as conn:
            conn.execute(
                """INSERT INTO subtitle_adjustments(profile_id,source_id,track_id,delta_ms,anchors,updated_at)
                   VALUES(?,?,?,?,?,?) ON CONFLICT(profile_id,source_id,track_id) DO UPDATE SET
                   delta_ms=excluded.delta_ms,anchors=excluded.anchors,updated_at=excluded.updated_at""",
                (profile_id, source_id, track_id, int(delta_ms), json.dumps(anchors or []), now),
            )
        return self.adjustment(profile_id, source_id, track_id)

    def save_result(self, sync_id, transform):
        payload = asdict(transform)
        payload["segments"] = list(payload["segments"])
        now = int(time.time())
        with self.database.transaction(immediate=True) as conn:
            conn.execute(
                """UPDATE subtitle_sync SET status=?,transform=?,confidence=?,anchors=?,coverage=?,
                   median_residual_ms=?,updated_at=?,error=NULL WHERE id=?""",
                ("ready" if transform.auto_apply else "review", json.dumps(payload), transform.confidence,
                 transform.anchors, transform.coverage, transform.median_residual_ms, now, sync_id),
            )
