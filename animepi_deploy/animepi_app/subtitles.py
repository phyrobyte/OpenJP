"""Canonical subtitle parsing, synchronization, and VTT rendering."""

from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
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


ENGINE_VERSION = "animepi-sync-2"


@dataclass(frozen=True)
class Cue:
    id: str
    start_ms: int
    end_ms: int
    text: str
    style: str = ""
    layer: int = 0
    effect: str = ""
    speaker: str = ""
    kind: str = "dialogue"
    alignable: bool = True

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
    p95_residual_ms: float = math.inf
    mismatch_reason: str = ""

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


def normalize_for_language(value, language=""):
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = re.sub(r"^[（(][^）)]{1,30}[）)]\s*", "", text)
    if str(language).lower().startswith("ja"):
        try:
            import jaconv
            from animepi_app.japanese import tokenizer

            engine, mode = tokenizer()
            values = []
            for token in engine.tokenize(text, mode):
                reading = token.reading_form() or token.surface()
                values.append(jaconv.kata2hira(reading))
            return normalize_text("".join(values))
        except Exception:
            pass
    return normalize_text(text)


def classify_cue(raw_text, clean_text, style="", effect=""):
    raw = str(raw_text or "")
    clean = str(clean_text or "").strip()
    metadata = f"{style} {effect}".lower()
    if re.search(r"\\p[1-9]", raw, re.I) or re.match(r"^\s*[mnlbspc]\s+-?\d+(?:\s+-?\d+){3,}", clean, re.I):
        return "drawing", False
    if not clean or not re.search(r"[A-Za-z0-9\u3040-\u30ff\u3400-\u9fff]", clean):
        return "decorative", False
    if re.search(r"\\k[fo]?\d+", raw, re.I) or any(value in metadata for value in ("karaoke", "romaji", "lyrics")):
        return "song", False
    if re.search(r"[♪♫♬]|^[#～~]+$", clean) or "song" in metadata:
        return "song", False
    if any(value in metadata for value in ("sign", "title", "screen", "typeset")):
        return "sign", False
    stripped = re.sub(r"^\s*[\[(（].{1,50}[\])）]\s*$", "", clean)
    if not stripped and re.search(r"[\[(（].+[\])）]", clean):
        return "sdh", False
    return "dialogue", True


def subtitle_profile(cues):
    counts = {}
    for cue in cues:
        counts[cue.kind] = counts.get(cue.kind, 0) + 1
    dialogue = sum(1 for cue in cues if cue.alignable)
    return {
        "total": len(cues),
        "dialogue": dialogue,
        "excluded": len(cues) - dialogue,
        "kinds": counts,
        "start_ms": min((cue.start_ms for cue in cues), default=0),
        "end_ms": max((cue.end_ms for cue in cues), default=0),
    }


# Latin-script stopwords that separate the languages an anime release is
# likely to ship. Frequency-ranked function words are enough here: we only
# need to tell English from Spanish/Portuguese/French, not identify prose.
_STOPWORDS = {
    "en": (" the ", " and ", " you ", " that ", " is ", " it ", " to ", " of ", " what ", " this "),
    "es": (" que ", " de ", " la ", " el ", " los ", " una ", " por ", " para ", " con ", " esto "),
    "pt": (" que ", " nao ", " uma ", " para ", " com ", " isso ", " voce ", " mas ", " como "),
    "fr": (" que ", " les ", " des ", " est ", " une ", " pour ", " pas ", " vous ", " dans "),
    "de": (" der ", " die ", " und ", " ist ", " nicht ", " das ", " ein ", " zu ", " sie "),
}


def detect_language(cues, declared=""):
    """Infer a track's language from its text.

    Container metadata lies constantly: releases ship Spanish dialogue tagged
    `und`, and English signs tracks tagged `en`. Picking a track to read from
    by its label alone is why a viewer ends up staring at Spanish or at 340
    sign captions, so trust the content instead.
    """
    sample = " ".join(cue.text for cue in cues if cue.alignable)[:12000].lower()
    if not sample.strip():
        return declared or "und"
    japanese = len(re.findall(r"[\u3040-\u30ff\u3400-\u9fff]", sample))
    latin = len(re.findall(r"[a-z]", sample))
    if japanese > max(40, latin):
        return "ja"
    if latin < 40:
        return declared or "und"
    padded = f" {re.sub(r'[^a-z]+', ' ', sample)} "
    scores = {
        code: sum(padded.count(word) for word in words)
        for code, words in _STOPWORDS.items()
    }
    best = max(scores, key=scores.get)
    runner_up = sorted(scores.values())[-2]
    # Require a clear win; Spanish and Portuguese share many function words.
    if scores[best] >= 5 and scores[best] >= runner_up * 1.5:
        return best
    return declared or "und"


# A track this dominated by signs/songs is not something you read dialogue
# from, whatever its language tag claims.
SIGNS_DIALOGUE_FLOOR = 20
SIGNS_DIALOGUE_RATIO = 0.25


def track_role(profile):
    """Classify a track as dialogue, signs, or songs."""
    total = max(1, profile["total"])
    dialogue = profile["dialogue"]
    kinds = profile.get("kinds") or {}
    if dialogue >= SIGNS_DIALOGUE_FLOOR and dialogue / total >= SIGNS_DIALOGUE_RATIO:
        return "dialogue"
    if kinds.get("song", 0) > kinds.get("sign", 0):
        return "songs"
    if kinds.get("sign", 0) or kinds.get("song", 0):
        return "signs"
    return "dialogue" if dialogue else "signs"


def preflight_track(cues, media_duration_ms, language=""):
    profile = subtitle_profile(cues)
    if profile["dialogue"] < 3:
        return "Subtitle track contains too little dialogue to synchronize."
    if media_duration_ms and profile["end_ms"] > media_duration_ms * 1.10 + 30_000:
        return "Subtitle dialogue extends well beyond the episode and appears to be from different media."
    sample = "".join(cue.text for cue in cues if cue.alignable)[:8000]
    japanese = len(re.findall(r"[\u3040-\u30ff\u3400-\u9fff]", sample))
    latin = len(re.findall(r"[A-Za-z]", sample))
    if str(language).lower().startswith("ja") and latin > max(80, japanese * 4):
        return "Track language is labeled Japanese but its dialogue is predominantly non-Japanese."
    if str(language).lower().startswith("en") and japanese > max(80, latin * 4):
        return "Track language is labeled English but its dialogue is predominantly Japanese."
    return ""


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
    seen = set()
    for source_index, event in enumerate(subs):
        if event.is_comment or not event.text.strip():
            continue
        clean = re.sub(r"\{[^}]*\}", "", event.plaintext).strip()
        kind, alignable = classify_cue(event.text, clean, event.style, event.effect)
        if kind in ("drawing", "decorative"):
            continue
        start = max(0, int(event.start))
        end = max(start + 1, int(event.end))
        duplicate = (start, end, normalize_text(clean))
        if duplicate in seen:
            continue
        seen.add(duplicate)
        cues.append(Cue(
            str(source_index), start, end, clean, str(event.style or ""), int(event.layer or 0),
            str(event.effect or ""), str(event.name or ""), kind, alignable,
        ))
    return cues


def _segment_bounds(segment):
    start = float(segment.get("start_ms", segment.get("start", 0) * 1000))
    end = float(segment.get("end_ms", segment.get("end", start / 1000) * 1000))
    return start, max(start + 1, end)


def _text_score(left, right):
    if len(left) < 2 or len(right) < 2:
        return 0.0
    score = SequenceMatcher(None, left, right, autojunk=False).ratio()
    if left in right or right in left:
        score = max(score, min(len(left), len(right)) / max(len(left), len(right)))
    return score


def _candidate_matches(cues, segments, language="", threshold=0.34, transform=None):
    dialogue = [(index, cue) for index, cue in enumerate(cues) if cue.alignable]
    normalized_cues = {index: normalize_for_language(cue.text, language) for index, cue in dialogue}
    cue_windows = []
    for position, (index, cue) in enumerate(dialogue):
        cue_windows.append((index, index, cue.midpoint_ms, normalized_cues[index]))
        if position + 1 < len(dialogue):
            next_index, next_cue = dialogue[position + 1]
            if next_index == index + 1:
                cue_windows.append((
                    index, next_index, (cue.midpoint_ms + next_cue.midpoint_ms) / 2,
                    normalized_cues[index] + normalized_cues[next_index],
                ))
    windows = []
    for index, segment in enumerate(segments):
        start, end = _segment_bounds(segment)
        windows.append((index, index, start, end, normalize_for_language(segment.get("text"), language)))
        if index + 1 < len(segments):
            next_start, next_end = _segment_bounds(segments[index + 1])
            combined = f"{segment.get('text', '')} {segments[index + 1].get('text', '')}"
            windows.append((index, index + 1, start, next_end, normalize_for_language(combined, language)))

    candidates = []
    for cue_index, cue_end_index, cue_midpoint, cue_text in cue_windows:
        ranked = []
        predicted = transform.apply(cue_midpoint) if transform else None
        for start_index, end_index, start, end, segment_text in windows:
            if predicted is not None and abs(((start + end) / 2) - predicted) > 30_000:
                continue
            score = _text_score(cue_text, segment_text)
            if score >= threshold:
                ranked.append((score, cue_index, cue_end_index, start_index, end_index, start, end))
        candidates.extend(sorted(ranked, reverse=True)[:8])

    candidates.sort(key=lambda item: (item[1], item[2], item[3], item[4]))
    if not candidates:
        return []
    best = [candidate[0] for candidate in candidates]
    previous = [-1] * len(candidates)
    for right, current in enumerate(candidates):
        for left in range(right):
            prior = candidates[left]
            if prior[2] < current[1] and prior[4] < current[3]:
                value = best[left] + current[0]
                if value > best[right]:
                    best[right] = value
                    previous[right] = left
    cursor = max(range(len(candidates)), key=lambda index: best[index])
    chosen = []
    while cursor >= 0:
        chosen.append(candidates[cursor])
        cursor = previous[cursor]
    expanded = []
    for score, cue_start, cue_end, segment_start, segment_end, start, end in reversed(chosen):
        if cue_start == cue_end:
            expanded.append((score, cue_start, segment_start, segment_end, start, end))
            continue
        weights = [max(1, len(normalized_cues.get(index, ""))) for index in range(cue_start, cue_end + 1)]
        total = sum(weights)
        cursor = start
        for index, weight in zip(range(cue_start, cue_end + 1), weights):
            allocated_end = end if index == cue_end else cursor + (end - start) * weight / total
            expanded.append((score, index, segment_start, segment_end, cursor, allocated_end))
            cursor = allocated_end
    return expanded


def alignment_matches(cues, segments, language=""):
    seeds = _candidate_matches(cues, segments, language, threshold=0.42)
    if len(seeds) >= 2:
        coarse = fit_transform(
            [Anchor(cues[item[1]].midpoint_ms, (item[4] + item[5]) / 2, item[0]) for item in seeds],
            max((cue.end_ms for cue in cues), default=0),
        )
        refined = _candidate_matches(cues, segments, language, threshold=0.24, transform=coarse)
        if len(refined) >= len(seeds):
            return refined
    return seeds


def anchors_from_asr(cues, segments, language=""):
    return [
        Anchor(cues[cue_index].start_ms, start, score)
        for score, cue_index, _segment_start, _segment_end, start, end
        in alignment_matches(cues, segments, language)
    ]


def cue_timings_from_asr(cues, segments, language="", vad_segments=None):
    timings = {}
    vad_segments = vad_segments or []
    for score, cue_index, segment_start, segment_end, start, end in alignment_matches(cues, segments, language):
        cue = cues[cue_index]
        nearby_starts = [item["start_ms"] for item in vad_segments if abs(item["start_ms"] - start) <= 250]
        nearby_ends = [item["end_ms"] for item in vad_segments if abs(item["end_ms"] - end) <= 250]
        snapped_start = min(nearby_starts, key=lambda value: abs(value - start)) if nearby_starts else start
        snapped_end = min(nearby_ends, key=lambda value: abs(value - end)) if nearby_ends else end
        timings[cue.id] = {
            "start_ms": max(0, int(round(snapped_start - 80))),
            "end_ms": int(round(snapped_end + 120)),
            "score": round(score, 4),
            "segment_start": segment_start,
            "segment_end": segment_end,
        }
    return timings


def _linear_fit(anchors):
    xs = [a.subtitle_ms for a in anchors]
    ys = [a.video_ms for a in anchors]
    x_mean = statistics.fmean(xs)
    y_mean = statistics.fmean(ys)
    denominator = sum((x - x_mean) ** 2 for x in xs)
    slope = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys)) / denominator if denominator else 1.0
    slope = max(0.95, min(1.05, slope))
    offset = statistics.median(y - slope * x for x, y in zip(xs, ys))
    return slope, offset


def fit_transform(anchors, subtitle_duration_ms, cue_count=0):
    anchors = list(anchors)
    if len(anchors) < 2:
        return SyncTransform(0, 0, (), 0, len(anchors), 0, math.inf, False, math.inf)
    slope, offset = _linear_fit(anchors)
    residuals = [abs(a.video_ms - (slope * a.subtitle_ms + offset)) for a in anchors]
    median = statistics.median(residuals)
    cutoff = max(350.0, median * 3.5)
    inliers = [anchor for anchor, residual in zip(anchors, residuals) if residual <= cutoff]
    if len(inliers) >= 2 and len(inliers) != len(anchors):
        slope, offset = _linear_fit(inliers)
        residuals = [abs(a.video_ms - (slope * a.subtitle_ms + offset)) for a in inliers]
        median = statistics.median(residuals)
    p95 = statistics.quantiles(residuals, n=20)[18] if len(residuals) >= 20 else max(residuals)
    segments = ()
    if len(inliers) >= 24 and median >= 80:
        ordered = sorted(inliers, key=lambda anchor: anchor.subtitle_ms)
        bucket_size = max(6, math.ceil(len(ordered) / 8))
        buckets = [ordered[index:index + bucket_size] for index in range(0, len(ordered), bucket_size)]
        if len(buckets) > 1 and len(buckets[-1]) < 6:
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
            corrected_p95 = statistics.quantiles(corrected, n=20)[18] if len(corrected) >= 20 else max(corrected)
            if p95 - corrected_p95 >= max(50.0, p95 * 0.20):
                median = corrected_median
                p95 = corrected_p95
                segments = tuple(candidate)
        signed = [anchor.video_ms - (slope * anchor.subtitle_ms + offset) for anchor in ordered]
        threshold = max(180.0, p95 * 0.35)
        boundaries = []
        for index in range(6, len(ordered) - 5):
            left_level = statistics.median(signed[index - 6:index])
            right_level = statistics.median(signed[index:index + 6])
            local_jump = abs(signed[index] - signed[index - 1])
            if abs(left_level - right_level) >= threshold and local_jump >= threshold:
                boundaries.append(index)
        boundaries = boundaries[:8]
        if boundaries:
            blocks = []
            block_start = 0
            for boundary in boundaries + [len(ordered)]:
                blocks.append(ordered[block_start:boundary])
                block_start = boundary
            if all(len(block) >= 6 for block in blocks):
                deltas = []
                for block in blocks:
                    xs = [anchor.subtitle_ms for anchor in block]
                    ys = [anchor.video_ms - (slope * anchor.subtitle_ms + offset) for anchor in block]
                    x_mean, y_mean = statistics.fmean(xs), statistics.fmean(ys)
                    denominator = sum((x - x_mean) ** 2 for x in xs)
                    local_slope = (
                        sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys)) / denominator
                        if denominator else 0.0
                    )
                    local_slope = max(-0.05, min(0.05, local_slope))
                    deltas.append((
                        y_mean + local_slope * (xs[0] - x_mean),
                        y_mean + local_slope * (xs[-1] - x_mean),
                    ))
                candidate = []
                for index, block in enumerate(blocks):
                    start = 0.0 if index == 0 else block[0].subtitle_ms
                    end = float(subtitle_duration_ms) if index == len(blocks) - 1 else block[-1].subtitle_ms
                    candidate.append({
                        "start_ms": start, "end_ms": end,
                        "delta_start_ms": deltas[index][0], "delta_end_ms": deltas[index][1],
                    })
                    if index < len(blocks) - 1:
                        candidate.append({
                            "start_ms": block[-1].subtitle_ms,
                            "end_ms": blocks[index + 1][0].subtitle_ms,
                            "delta_start_ms": deltas[index][1], "delta_end_ms": deltas[index + 1][0],
                        })
                piecewise = SyncTransform(
                    offset, (slope - 1.0) * 1_000_000, tuple(candidate), 0, 0, 0, 0, False,
                )
                corrected = [abs(anchor.video_ms - piecewise.apply(anchor.subtitle_ms)) for anchor in inliers]
                corrected_median = statistics.median(corrected)
                corrected_p95 = statistics.quantiles(corrected, n=20)[18] if len(corrected) >= 20 else max(corrected)
                if p95 - corrected_p95 >= max(50.0, p95 * 0.20):
                    median, p95, segments = corrected_median, corrected_p95, tuple(candidate)
    coverage = 0.0
    if subtitle_duration_ms > 0 and inliers:
        coverage = min(1.0, (max(a.subtitle_ms for a in inliers) - min(a.subtitle_ms for a in inliers)) / subtitle_duration_ms)
    text_score = statistics.fmean(a.score for a in inliers) if inliers else 0.0
    anchor_score = min(1.0, len(inliers) / 20.0)
    residual_score = max(0.0, 1.0 - median / 1000.0)
    confidence = round(0.30 * text_score + 0.25 * anchor_score + 0.25 * coverage + 0.20 * residual_score, 4)
    auto_apply = (
        len(inliers) >= 20 and coverage >= 0.60 and confidence >= 0.90
        and median <= 200 and p95 <= 600
    )
    return SyncTransform(round(offset, 3), round((slope - 1.0) * 1_000_000, 3), segments, confidence,
                         len(inliers), round(coverage, 4), round(median, 3), auto_apply, round(p95, 3))


def align_to_reference(target_cues, reference_video_ms, search_ms=90_000, tolerance_ms=400):
    """Derive anchors that place `target_cues` onto an already-aligned track.

    Used to carry a good alignment across to a track the engine could not
    align on its own. English subtitles are matched against a Whisper
    *translation* of Japanese audio, which is far weaker evidence than the
    Japanese transcript, so the English track frequently fails while the
    Japanese one succeeds on the same episode.

    Both tracks describe the same dialogue, so instead of assuming they share
    a timeline origin (they often do not -- different releases, different
    offsets) this cross-correlates cue onsets: it searches for the shift that
    lands the most target cues near a reference cue, then returns the matched
    pairs as anchors so slope and drift are captured too.
    """
    starts = sorted(float(cue.start_ms) for cue in target_cues if cue.alignable)
    reference = sorted(float(value) for value in reference_video_ms)
    if len(starts) < 4 or len(reference) < 4:
        return []

    def matches_for(shift):
        pairs, index = [], 0
        for start in starts:
            shifted = start + shift
            while index + 1 < len(reference) and reference[index + 1] < shifted - tolerance_ms:
                index += 1
            best, best_gap = None, tolerance_ms + 1
            for candidate in reference[max(0, index - 2):index + 3]:
                gap = abs(candidate - shifted)
                if gap < best_gap:
                    best, best_gap = candidate, gap
            if best is not None:
                pairs.append((start, best))
        return pairs

    # Coarse sweep, then refine around the winner.
    best_shift, best_count = 0.0, -1
    for shift in range(-search_ms, search_ms + 1, 250):
        count = len(matches_for(float(shift)))
        if count > best_count:
            best_shift, best_count = float(shift), count
    for shift in range(int(best_shift) - 250, int(best_shift) + 251, 25):
        count = len(matches_for(float(shift)))
        if count > best_count:
            best_shift, best_count = float(shift), count

    pairs = matches_for(best_shift)
    # Require a real correspondence, not a handful of coincidences.
    if len(pairs) < max(8, len(starts) * 0.25):
        return []
    # Thin to a manageable set of anchors spread across the episode.
    step = max(1, len(pairs) // 24)
    return [{"subtitle_ms": subtitle, "video_ms": video}
            for subtitle, video in pairs[::step]]


def apply_profile_correction(value, adjustment):
    adjustment = adjustment or {}
    anchors = sorted(
        (item for item in adjustment.get("anchors") or [] if "subtitle_ms" in item and "video_ms" in item),
        key=lambda item: float(item["subtitle_ms"]),
    )
    if not anchors:
        return value + float(adjustment.get("delta_ms") or 0)
    if len(anchors) == 1:
        return value + float(anchors[0]["video_ms"]) - float(anchors[0]["subtitle_ms"])
    left, right = anchors[0], anchors[-1]
    for candidate_left, candidate_right in zip(anchors, anchors[1:]):
        if float(candidate_left["subtitle_ms"]) <= value <= float(candidate_right["subtitle_ms"]):
            left, right = candidate_left, candidate_right
            break
    x1, x2 = float(left["subtitle_ms"]), float(right["subtitle_ms"])
    y1, y2 = float(left["video_ms"]), float(right["video_ms"])
    slope = max(0.95, min(1.05, (y2 - y1) / max(1.0, x2 - x1)))
    return y1 + (value - x1) * slope + float(adjustment.get("delta_ms") or 0)


def render_vtt(cues, transform=None, delta_ms=0, cue_timings=None, timeline_origin_ms=0,
               profile_adjustment=None):
    def timestamp(value):
        value = max(0, int(round(value)))
        hours, remainder = divmod(value, 3_600_000)
        minutes, remainder = divmod(remainder, 60_000)
        seconds, millis = divmod(remainder, 1000)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"

    output = ["WEBVTT", ""]
    cue_timings = cue_timings or {}
    previous_end = 0
    for cue in cues:
        refined = cue_timings.get(cue.id)
        if refined:
            start = refined["start_ms"]
            end = refined["end_ms"]
        else:
            start = transform.apply(cue.start_ms) if transform else cue.start_ms
            end = transform.apply(cue.end_ms) if transform else cue.end_ms
        start = apply_profile_correction(start, profile_adjustment)
        end = apply_profile_correction(end, profile_adjustment)
        start += delta_ms - timeline_origin_ms
        end += delta_ms - timeline_origin_ms
        start = max(0, start)
        end = max(start + 80, end)
        if start < previous_end and cue.alignable:
            overlap = previous_end - start
            if overlap <= 250:
                start = previous_end
                end = max(start + 80, end)
        previous_end = max(previous_end, end)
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
        float(value.get("p95_residual_ms", math.inf)), str(value.get("mismatch_reason") or ""),
    )


class SubtitleRepository:
    def __init__(self, database):
        self.database = database

    def register_track(self, source_id, relative_path, language, absolute_path):
        fingerprint = file_fingerprint(absolute_path)
        track_id = hashlib.sha256(f"{source_id}\0{relative_path}\0{fingerprint}".encode()).hexdigest()[:32]
        cues = parse_subtitle(absolute_path)
        profile = subtitle_profile(cues)
        detected = detect_language(cues, language)
        role = track_role(profile)
        now = int(time.time())
        with self.database.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT id FROM subtitle_tracks WHERE source_id=? AND relative_path=?",
                (source_id, relative_path),
            ).fetchone()
            if existing and existing["id"] != track_id:
                conn.execute("DELETE FROM subtitle_tracks WHERE id=?", (existing["id"],))
            conn.execute(
                """INSERT INTO subtitle_tracks(
                       id,source_id,relative_path,language,fingerprint,cue_count,updated_at,
                       dialogue_count,excluded_count,classification,detected_language,role
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(source_id,relative_path) DO UPDATE SET
                   language=excluded.language,fingerprint=excluded.fingerprint,
                   cue_count=excluded.cue_count,updated_at=excluded.updated_at,
                   dialogue_count=excluded.dialogue_count,excluded_count=excluded.excluded_count,
                   classification=excluded.classification,
                   detected_language=excluded.detected_language,role=excluded.role""",
                (track_id, source_id, relative_path, language, fingerprint, len(cues), now,
                 profile["dialogue"], profile["excluded"], json.dumps(profile["kinds"]),
                 detected, role),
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
                if row["status"] in ("failed", "rejected"):
                    conn.execute(
                        "UPDATE subtitle_sync SET status='queued',stage='queued',progress=0,error=NULL,"
                        "mismatch_reason=NULL,updated_at=? WHERE id=?", (now, row["id"]),
                    )
                    row = conn.execute("SELECT * FROM subtitle_sync WHERE id=?", (row["id"],)).fetchone()
                return dict(row)
            conn.execute(
                """INSERT INTO subtitle_sync(
                       id,source_id,track_id,audio_fingerprint,engine_version,status,stage,created_at,updated_at
                   ) VALUES(?,?,?,?,?,'queued','queued',?,?)""",
                (sync_id, source_id, track_id, audio_fingerprint, ENGINE_VERSION, now, now),
            )
            row = conn.execute("SELECT * FROM subtitle_sync WHERE id=?", (sync_id,)).fetchone()
        return dict(row)

    def accept(self, sync_id, accepted=True):
        """Opt into (or back out of) an alignment the engine left in review.

        The engine only auto-applies when it is very confident. A sync that
        misses that bar is often still a large improvement on raw timing, so
        the viewer needs a way to say "use it" rather than being stuck with
        subtitles the system already knows how to align better.
        """
        now = int(time.time()) if accepted else None
        with self.database.transaction(immediate=True) as conn:
            row = conn.execute("SELECT * FROM subtitle_sync WHERE id=?", (sync_id,)).fetchone()
            if not row:
                raise KeyError("Subtitle synchronization record was not found")
            if accepted and row["status"] not in ("review", "ready"):
                raise ValueError(f"Cannot accept a sync in '{row['status']}' state.")
            conn.execute(
                "UPDATE subtitle_sync SET accepted_at=?,updated_at=? WHERE id=?",
                (now, int(time.time()), sync_id),
            )
        return self.sync(sync_id)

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

    def episode_status(self, source_id):
        with self.database.connect() as conn:
            rows = conn.execute(
                """SELECT t.*,s.id AS sync_id,s.status AS sync_status,s.stage,s.progress,s.eta_seconds,
                          s.confidence,s.anchors,s.coverage,s.median_residual_ms,s.p95_residual_ms,
                          s.mismatch_reason,s.error,s.revision,s.accepted_at,
                          s.updated_at AS sync_updated_at
                   FROM subtitle_tracks t LEFT JOIN subtitle_sync s ON s.id=(
                       SELECT x.id FROM subtitle_sync x WHERE x.track_id=t.id
                       ORDER BY x.updated_at DESC LIMIT 1
                   ) WHERE t.source_id=? ORDER BY t.language,t.relative_path""",
                (source_id,),
            ).fetchall()
        tracks = [dict(row) for row in rows]
        active = next((row for row in tracks if row.get("sync_status") in (
            "queued", "preflight", "vad", "transcribing_ja", "translating_en", "aligning"
        )), None)
        return {
            "source_id": source_id,
            "stage": active.get("stage") if active else "idle",
            "progress": active.get("progress") if active else 1.0,
            "eta_seconds": active.get("eta_seconds") if active else None,
            "tracks": tracks,
        }

    def sync(self, sync_id):
        with self.database.connect() as conn:
            row = conn.execute("SELECT * FROM subtitle_sync WHERE id=?", (sync_id,)).fetchone()
        value = dict(row) if row else None
        if value:
            value["transform"] = json.loads(value["transform"] or "{}")
        return value

    def claim(self, sync_id):
        now = int(time.time())
        with self.database.transaction(immediate=True) as conn:
            conn.execute(
                """UPDATE subtitle_sync SET status='preflight',stage='preflight',progress=0.01,
                       eta_seconds=NULL,error=NULL,mismatch_reason=NULL,updated_at=? WHERE id=?""",
                (now, sync_id),
            )

    def update_stage(self, sync_id, stage, progress=None, eta_seconds=None, analysis_id=None):
        now = int(time.time())
        values = [stage, stage, now]
        fields = "status=?,stage=?,updated_at=?"
        if progress is not None:
            fields += ",progress=?"
            values.append(max(0.0, min(1.0, float(progress))))
        if eta_seconds is not None:
            fields += ",eta_seconds=?"
            values.append(max(0, int(eta_seconds)))
        if analysis_id is not None:
            fields += ",analysis_id=?"
            values.append(analysis_id)
        values.append(sync_id)
        with self.database.transaction(immediate=True) as conn:
            conn.execute(f"UPDATE subtitle_sync SET {fields} WHERE id=?", values)

    def fail(self, sync_id, error):
        with self.database.transaction(immediate=True) as conn:
            conn.execute("UPDATE subtitle_sync SET status='failed',stage='failed',error=?,updated_at=? WHERE id=?",
                         (str(error)[:2000], int(time.time()), sync_id))

    def reject(self, sync_id, reason):
        with self.database.transaction(immediate=True) as conn:
            conn.execute(
                """UPDATE subtitle_sync SET status='rejected',stage='rejected',progress=1,
                   mismatch_reason=?,error=NULL,updated_at=? WHERE id=?""",
                (str(reason)[:1000], int(time.time()), sync_id),
            )
        return self.sync(sync_id)

    def recompute(self, sync_id):
        with self.database.transaction(immediate=True) as conn:
            conn.execute(
                """UPDATE subtitle_sync SET status='queued',stage='queued',progress=0,eta_seconds=NULL,
                   error=NULL,mismatch_reason=NULL,updated_at=? WHERE id=?""",
                (int(time.time()), sync_id),
            )
        return self.sync(sync_id)

    def adjustment(self, profile_id, source_id, track_id=None):
        track_id = track_id or ""
        with self.database.connect() as conn:
            row = conn.execute(
                "SELECT * FROM subtitle_adjustments WHERE profile_id=? AND source_id=? AND track_id=?",
                (profile_id, source_id, track_id),
            ).fetchone()
        value = dict(row) if row else {"delta_ms": 0, "anchors": "[]", "history": "[]", "revision": 0}
        value["anchors"] = json.loads(value.get("anchors") or "[]")
        value["history"] = json.loads(value.get("history") or "[]")
        return value

    def save_adjustment(self, profile_id, source_id, track_id=None, delta_ms=0, anchors=None):
        track_id = track_id or ""
        now = int(time.time())
        with self.database.transaction(immediate=True) as conn:
            previous = conn.execute(
                "SELECT * FROM subtitle_adjustments WHERE profile_id=? AND source_id=? AND track_id=?",
                (profile_id, source_id, track_id),
            ).fetchone()
            history = json.loads(previous["history"] or "[]") if previous else []
            if previous:
                history.append({
                    "delta_ms": previous["delta_ms"],
                    "anchors": json.loads(previous["anchors"] or "[]"),
                    "updated_at": previous["updated_at"],
                })
            history = history[-20:]
            revision = int(previous["revision"] if previous else 0) + 1
            conn.execute(
                """INSERT INTO subtitle_adjustments(
                       profile_id,source_id,track_id,delta_ms,anchors,updated_at,history,revision
                   ) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(profile_id,source_id,track_id) DO UPDATE SET
                   delta_ms=excluded.delta_ms,anchors=excluded.anchors,updated_at=excluded.updated_at,
                   history=excluded.history,revision=excluded.revision""",
                (profile_id, source_id, track_id, int(delta_ms), json.dumps(anchors or []), now,
                 json.dumps(history), revision),
            )
        return self.adjustment(profile_id, source_id, track_id)

    def undo_adjustment(self, profile_id, source_id, track_id=None):
        current = self.adjustment(profile_id, source_id, track_id)
        history = current.get("history") or []
        if not history:
            return current
        previous = history[-1]
        track_id = track_id or ""
        with self.database.transaction(immediate=True) as conn:
            conn.execute(
                """UPDATE subtitle_adjustments SET delta_ms=?,anchors=?,history=?,revision=revision+1,
                   updated_at=? WHERE profile_id=? AND source_id=? AND track_id=?""",
                (int(previous.get("delta_ms") or 0), json.dumps(previous.get("anchors") or []),
                 json.dumps(history[:-1]), int(time.time()), profile_id, source_id, track_id),
            )
        return self.adjustment(profile_id, source_id, track_id)

    def cue_timings(self, sync_id):
        with self.database.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM subtitle_cue_timings WHERE sync_id=?", (sync_id,),
            ).fetchall()
        return {row["cue_id"]: dict(row) for row in rows}

    def save_result(self, sync_id, transform, anchors=None, cue_timings=None, analysis_id=None):
        payload = asdict(transform)
        payload["segments"] = list(payload["segments"])
        now = int(time.time())
        with self.database.transaction(immediate=True) as conn:
            conn.execute(
                """UPDATE subtitle_sync SET status=?,transform=?,confidence=?,anchors=?,coverage=?,
                   median_residual_ms=?,p95_residual_ms=?,mismatch_reason=?,stage=?,progress=1,
                   eta_seconds=0,analysis_id=COALESCE(?,analysis_id),revision=revision+1,
                   updated_at=?,error=NULL WHERE id=?""",
                ("ready" if transform.auto_apply else "review", json.dumps(payload), transform.confidence,
                 transform.anchors, transform.coverage, transform.median_residual_ms,
                 transform.p95_residual_ms, transform.mismatch_reason,
                 "ready" if transform.auto_apply else "review", analysis_id, now, sync_id),
            )
            conn.execute("DELETE FROM subtitle_alignment_anchors WHERE sync_id=?", (sync_id,))
            conn.execute("DELETE FROM subtitle_cue_timings WHERE sync_id=?", (sync_id,))
            for index, anchor in enumerate(anchors or []):
                conn.execute(
                    """INSERT INTO subtitle_alignment_anchors(
                           sync_id,cue_id,subtitle_ms,audio_ms,score,kind,residual_ms
                       ) VALUES(?,?,?,?,?,'engine',?)""",
                    (sync_id, str(index), anchor.subtitle_ms, anchor.video_ms, anchor.score,
                     abs(anchor.video_ms - transform.apply(anchor.subtitle_ms))),
                )
            for cue_id, timing in (cue_timings or {}).items():
                conn.execute(
                    """INSERT INTO subtitle_cue_timings(sync_id,cue_id,start_ms,end_ms,score)
                       VALUES(?,?,?,?,?)""",
                    (sync_id, cue_id, timing["start_ms"], timing["end_ms"], timing.get("score", 0)),
                )
        return self.sync(sync_id)
