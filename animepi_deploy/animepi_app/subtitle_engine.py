"""Resumable, audio-grounded subtitle analysis for synchronization engine v2."""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import time
import uuid
from pathlib import Path

from animepi_app.media import cpu_temperature_c
from animepi_app.subtitles import ENGINE_VERSION


CHUNK_SECONDS = 300
OVERLAP_SECONDS = 5
TIMING_VERSION = "vad-stabilized-v2"


class AudioLanguageMismatch(RuntimeError):
    pass


def _atomic_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f"{path.suffix}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    temporary.replace(path)


def _read_json(path, fallback=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return fallback


def _segments_from_whisper(payload, chunk_start_ms=0):
    result = []
    for item in payload.get("transcription", payload.get("segments", [])):
        offsets = item.get("offsets") or {}
        start = offsets.get("from")
        end = offsets.get("to")
        if start is None:
            start = float(item.get("start", item.get("t0", 0) * 0.01)) * 1000
        if end is None:
            end = float(item.get("end", item.get("t1", 0) * 0.01)) * 1000
        words = []
        for token in item.get("tokens") or item.get("words") or []:
            token_offsets = token.get("offsets") or {}
            token_start = token_offsets.get("from", token.get("start"))
            token_end = token_offsets.get("to", token.get("end"))
            if token_start is None or token_end is None:
                continue
            if isinstance(token_start, float) and token_start < 10_000:
                token_start *= 1000
                token_end *= 1000
            words.append({
                "text": str(token.get("text") or token.get("word") or "").strip(),
                "start_ms": int(round(float(token_start) + chunk_start_ms)),
                "end_ms": int(round(float(token_end) + chunk_start_ms)),
            })
        text = str(item.get("text") or "").strip()
        if text:
            result.append({
                "text": text,
                "start_ms": int(round(float(start) + chunk_start_ms)),
                "end_ms": int(round(float(end) + chunk_start_ms)),
                "words": words,
            })
    return result


def _merge_segments(chunks):
    merged = []
    for segment in sorted((item for chunk in chunks for item in chunk), key=lambda item: item["start_ms"]):
        duplicate = next((
            prior for prior in reversed(merged[-8:])
            if abs(prior["start_ms"] - segment["start_ms"]) < 1800
            and abs(prior["end_ms"] - segment["end_ms"]) < 1800
            and prior["text"].strip().casefold() == segment["text"].strip().casefold()
        ), None)
        if not duplicate:
            merged.append(segment)
    return merged


def _stabilize_segments_with_vad(segments, vad_segments):
    """Map VAD-filtered Whisper timestamps back onto the episode clock."""
    speech = sorted(vad_segments or [], key=lambda item: item["start_ms"])
    stabilized = []
    for source in segments:
        segment = dict(source)
        start = int(segment["start_ms"])
        end = max(start + 1, int(segment["end_ms"]))
        if speech:
            # With whisper.cpp VAD, a segment may start at the end of the prior
            # utterance and end at the real utterance. Reconstruct the contiguous
            # speech group touching its trailing boundary on the episode clock.
            trailing = [item for item in speech if abs(int(item["end_ms"]) - end) <= 1200]
            leading = [item for item in speech if abs(int(item["start_ms"]) - start) <= 1200]
            if trailing:
                chosen = min(trailing, key=lambda item: abs(int(item["end_ms"]) - end))
                chosen_index = speech.index(chosen)
                group_start = int(chosen["start_ms"])
                while chosen_index > 0:
                    previous = speech[chosen_index - 1]
                    if int(previous["end_ms"]) < group_start - 1500 or int(previous["start_ms"]) < start - 1200:
                        break
                    group_start = int(previous["start_ms"])
                    chosen_index -= 1
                start, end = group_start, int(chosen["end_ms"])
            elif end - start > 35_000 and leading:
                chosen = min(leading, key=lambda item: abs(int(item["start_ms"]) - start))
                start, end = int(chosen["start_ms"]), int(chosen["end_ms"])
        segment["start_ms"], segment["end_ms"] = start, max(start + 1, end)

        words = [
            dict(word) for word in segment.get("words") or []
            if word.get("text") and not re.fullmatch(r"\[_[^]]+_\]", str(word["text"]).strip())
        ]
        if words:
            raw_start = min(int(word["start_ms"]) for word in words)
            raw_end = max(int(word["end_ms"]) for word in words)
            raw_span = max(1, raw_end - raw_start)
            scale = (segment["end_ms"] - segment["start_ms"]) / raw_span
            for word in words:
                word["start_ms"] = int(round(
                    segment["start_ms"] + (int(word["start_ms"]) - raw_start) * scale
                ))
                word["end_ms"] = int(round(
                    segment["start_ms"] + (int(word["end_ms"]) - raw_start) * scale
                ))
                word["start_ms"] = max(segment["start_ms"], min(segment["end_ms"], word["start_ms"]))
                word["end_ms"] = max(word["start_ms"] + 1, min(segment["end_ms"], word["end_ms"]))
        segment["words"] = words
        stabilized.append(segment)
    return stabilized


def _cleanup_temporary_files(cache_dir):
    cache_dir = Path(cache_dir)
    for pattern in ("audio_*.wav", "whisper_*.json", "vad.*.wav", "language.*.wav"):
        for path in cache_dir.glob(pattern):
            path.unlink(missing_ok=True)


class AudioAnalysisRepository:
    def __init__(self, database, cache_root):
        self.database = database
        self.cache_root = Path(cache_root)

    def get_or_create(self, source, audio_fingerprint):
        now = int(time.time())
        analysis_id = hashlib.sha256(
            f"{source['id']}\0{audio_fingerprint}\0{ENGINE_VERSION}".encode()
        ).hexdigest()[:32]
        cache_dir = self.cache_root / analysis_id
        cache_dir.mkdir(parents=True, exist_ok=True)
        with self.database.transaction(immediate=True) as conn:
            conn.execute(
                """INSERT INTO audio_analyses(
                       id,source_id,audio_fingerprint,engine_version,audio_index,audio_language,
                       status,stage,cache_dir,duration_ms,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,'queued','queued',?,?,?,?)
                   ON CONFLICT(source_id,audio_fingerprint,engine_version) DO UPDATE SET
                   audio_index=excluded.audio_index,audio_language=excluded.audio_language,
                   cache_dir=excluded.cache_dir,duration_ms=excluded.duration_ms""",
                (analysis_id, source["id"], audio_fingerprint, ENGINE_VERSION,
                 source["probe"].get("audio_index"), source["probe"].get("audio_language") or "",
                 str(cache_dir), int(float(source["probe"].get("duration") or 0) * 1000), now, now),
            )
            row = conn.execute("SELECT * FROM audio_analyses WHERE id=?", (analysis_id,)).fetchone()
        return dict(row)

    def update(self, analysis_id, stage, progress, eta_seconds=None, **paths):
        now = int(time.time())
        fields = ["status=?", "stage=?", "progress=?", "updated_at=?"]
        values = ["ready" if stage == "ready" else stage, stage, max(0.0, min(1.0, progress)), now]
        if eta_seconds is not None:
            fields.append("eta_seconds=?")
            values.append(max(0, int(eta_seconds)))
        for name in ("vad_path", "ja_path", "en_path"):
            if name in paths:
                fields.append(f"{name}=?")
                values.append(str(paths[name]))
        values.append(analysis_id)
        with self.database.transaction(immediate=True) as conn:
            conn.execute(f"UPDATE audio_analyses SET {','.join(fields)} WHERE id=?", values)

    def fail(self, analysis_id, error):
        with self.database.transaction(immediate=True) as conn:
            conn.execute(
                "UPDATE audio_analyses SET status='failed',stage='failed',error=?,updated_at=? WHERE id=?",
                (str(error)[:2000], int(time.time()), analysis_id),
            )

    def set_language(self, analysis_id, language):
        with self.database.transaction(immediate=True) as conn:
            conn.execute(
                "UPDATE audio_analyses SET audio_language=?,updated_at=? WHERE id=?",
                (str(language)[:20], int(time.time()), analysis_id),
            )


def _wait_for_thermal_limit(max_temp, resume_temp):
    temperature = cpu_temperature_c()
    if temperature is None or temperature < max_temp:
        return
    while temperature is not None and temperature > resume_temp:
        time.sleep(5)
        temperature = cpu_temperature_c()


def _extract_chunk(video, output, audio_index, start_seconds, duration_seconds):
    mapping = f"0:{audio_index}" if audio_index is not None else "0:a:0"
    subprocess.run([
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-ss", str(max(0, start_seconds)), "-i", str(video), "-map", mapping,
        "-t", str(duration_seconds), "-vn", "-sn", "-dn", "-ac", "1", "-ar", "16000",
        "-c:a", "pcm_s16le", str(output),
    ], check=True, timeout=max(300, int(duration_seconds * 3)))


def _run_vad(video, source, analysis, repository, policy, progress=None):
    cached_path = Path(analysis["cache_dir"]) / "vad.json"
    cached = _read_json(cached_path)
    if cached and cached.get("segments") is not None:
        return cached["segments"]
    if progress:
        progress("vad", 0.01, None, analysis["id"])
    repository.update(analysis["id"], "vad", 0.01)
    wav = Path(analysis["cache_dir"]) / f"vad.{uuid.uuid4().hex}.wav"
    duration = max(1, int(float(source["probe"].get("duration") or 0)))
    try:
        _extract_chunk(video, wav, source["probe"].get("audio_index"), 0, duration)
        default = Path(policy.get("whisper_binary", "/home/pi/animepi/vendor/whisper.cpp/build/bin/whisper-cli")).with_name(
            "whisper-vad-speech-segments"
        )
        binary = Path(policy.get("vad_binary") or default)
        completed = subprocess.run([
            "/usr/bin/nice", "-n", "15", str(binary), "--file", str(wav),
            "--vad-model", str(policy.get("vad_model", "/home/pi/animepi/models/ggml-silero-v6.2.0.bin")),
            "--threads", str(max(1, int(policy.get("threads", 3)))), "--vad-max-speech-duration-s", "30",
        ], check=True, capture_output=True, text=True, timeout=max(600, duration * 2))
        segments = []
        for match in re.finditer(
            r"Speech segment \d+: start = ([\d.]+), end = ([\d.]+)",
            f"{completed.stdout}\n{completed.stderr}",
        ):
            # The standalone utility reports centiseconds.
            segments.append({
                "start_ms": int(round(float(match.group(1)) * 10)),
                "end_ms": int(round(float(match.group(2)) * 10)),
            })
        _atomic_json(cached_path, {"engine": ENGINE_VERSION, "segments": segments})
        repository.update(analysis["id"], "vad", 0.03, vad_path=cached_path)
        return segments
    finally:
        wav.unlink(missing_ok=True)


def _detect_audio_language(video, source, analysis, repository, policy):
    cache_path = Path(analysis["cache_dir"]) / "language.json"
    cached = _read_json(cache_path)
    if cached:
        return cached
    wav = Path(analysis["cache_dir"]) / f"language.{uuid.uuid4().hex}.wav"
    duration = max(1, int(float(source["probe"].get("duration") or 0)))
    start = min(max(0, duration // 5), max(0, duration - 60))
    try:
        _extract_chunk(video, wav, source["probe"].get("audio_index"), start, min(60, duration - start))
        completed = subprocess.run([
            "/usr/bin/nice", "-n", "15",
            str(policy.get("whisper_binary", "/home/pi/animepi/vendor/whisper.cpp/build/bin/whisper-cli")),
            "--model", str(policy.get("model", "/home/pi/animepi/models/ggml-small-q5_1.bin")),
            "--file", str(wav), "--language", "auto", "--detect-language",
            "--threads", str(max(1, int(policy.get("threads", 3)))),
        ], check=True, capture_output=True, text=True, timeout=900)
        match = re.search(
            r"auto-detected language:\s*([a-z-]+)\s*\(p\s*=\s*([\d.]+)\)",
            f"{completed.stdout}\n{completed.stderr}", re.I,
        )
        payload = {
            "language": match.group(1).lower() if match else "und",
            "probability": float(match.group(2)) if match else 0.0,
        }
        _atomic_json(cache_path, payload)
        repository.set_language(analysis["id"], payload["language"])
        return payload
    finally:
        wav.unlink(missing_ok=True)


def _run_with_thermal_control(command, max_temp, resume_temp, timeout):
    process = subprocess.Popen(command)
    started = time.monotonic()
    stopped = False
    try:
        while process.poll() is None:
            if time.monotonic() - started > timeout:
                raise subprocess.TimeoutExpired(command, timeout)
            temperature = cpu_temperature_c()
            if temperature is not None and temperature >= max_temp:
                process.send_signal(signal.SIGSTOP)
                stopped = True
                while process.poll() is None:
                    temperature = cpu_temperature_c()
                    if temperature is None or temperature <= resume_temp:
                        break
                    if time.monotonic() - started > timeout:
                        raise subprocess.TimeoutExpired(command, timeout)
                    time.sleep(5)
                if process.poll() is None:
                    process.send_signal(signal.SIGCONT)
                    stopped = False
            time.sleep(2)
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, command)
    except Exception:
        if stopped and process.poll() is None:
            process.send_signal(signal.SIGCONT)
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        raise


def _run_whisper(binary, model, vad_model, wav, output_base, translate=False, threads=3,
                 max_temp=78, resume_temp=70):
    command = [
        "/usr/bin/nice", "-n", "15", str(binary), "--model", str(model), "--file", str(wav),
        "--language", "ja", "--output-json-full", "--split-on-word", "--output-file", str(output_base),
        "--threads", str(max(1, int(threads))), "--vad", "--vad-model", str(vad_model), "--no-prints",
    ]
    if translate:
        command.append("--translate")
    _run_with_thermal_control(command, float(max_temp), float(resume_temp), 3 * 3600)
    # whisper.cpp appends the selected output extension; it does not replace an
    # existing suffix (our temporary basename ends in a random UUID).
    path = Path(f"{output_base}.json")
    if not path.is_file():
        raise RuntimeError("Whisper did not produce timestamped JSON output")
    return _read_json(path, {})


def analyze_audio(database, source, video, audio_fingerprint, language, policy, progress=None):
    """Return cached JA ASR or EN translated-ASR segments for a selected audio stream."""
    cache_root = policy.get("cache_dir") or (Path(video).parent / ".animepi_subtitle_analysis")
    repository = AudioAnalysisRepository(database, cache_root)
    analysis = repository.get_or_create(source, audio_fingerprint)
    cache_dir = Path(analysis["cache_dir"])
    _cleanup_temporary_files(cache_dir)
    output_path = cache_dir / ("en.json" if str(language).startswith("en") else "ja.json")
    cached = _read_json(output_path)
    if cached and cached.get("segments"):
        if cached.get("timing") != TIMING_VERSION:
            vad = _read_json(cache_dir / "vad.json", {}).get("segments") or []
            cached["segments"] = _stabilize_segments_with_vad(cached["segments"], vad)
            cached["timing"] = TIMING_VERSION
            _atomic_json(output_path, cached)
        return analysis, cached["segments"]

    detected = _detect_audio_language(video, source, analysis, repository, policy)
    if detected["language"] not in ("ja", "jpn", "und") and detected["probability"] >= 0.75:
        raise AudioLanguageMismatch(
            f"Selected audio was detected as {detected['language']} ({detected['probability']:.0%}), not Japanese."
        )
    vad_segments = _run_vad(video, source, analysis, repository, policy, progress)

    duration = max(1, int(float(source["probe"].get("duration") or 0)))
    starts = [start for start in range(0, duration, CHUNK_SECONDS - OVERLAP_SECONDS)
              if start == 0 or duration - start > OVERLAP_SECONDS]
    stage = "translating_en" if str(language).startswith("en") else "transcribing_ja"
    completed = []
    started = time.monotonic()
    for index, start in enumerate(starts):
        chunk_path = cache_dir / f"{language}_{index:04d}.json"
        payload = _read_json(chunk_path)
        if not payload:
            _wait_for_thermal_limit(
                float(policy.get("max_temp_c", 78)), float(policy.get("resume_temp_c", 70)),
            )
            wav = cache_dir / f"audio_{index:04d}.{uuid.uuid4().hex}.wav"
            temporary_base = cache_dir / f"whisper_{language}_{index:04d}.{uuid.uuid4().hex}"
            try:
                chunk_duration = min(CHUNK_SECONDS, duration - start)
                _extract_chunk(video, wav, source["probe"].get("audio_index"), start, chunk_duration)
                raw = _run_whisper(
                    policy.get("whisper_binary", "/home/pi/animepi/vendor/whisper.cpp/build/bin/whisper-cli"),
                    policy.get("model", "/home/pi/animepi/models/ggml-small-q5_1.bin"),
                    policy.get("vad_model", "/home/pi/animepi/models/ggml-silero-v6.2.0.bin"),
                    wav, temporary_base, translate=str(language).startswith("en"),
                    threads=int(policy.get("threads", 3)),
                    max_temp=float(policy.get("max_temp_c", 78)),
                    resume_temp=float(policy.get("resume_temp_c", 70)),
                )
                payload = {"start_ms": start * 1000, "segments": _segments_from_whisper(raw, start * 1000)}
                _atomic_json(chunk_path, payload)
            finally:
                wav.unlink(missing_ok=True)
                Path(f"{temporary_base}.json").unlink(missing_ok=True)
        completed.append(payload.get("segments") or [])
        fraction = (index + 1) / len(starts)
        elapsed = time.monotonic() - started
        eta = int(elapsed * (1 - fraction) / fraction) if fraction else None
        repository.update(analysis["id"], stage, fraction, eta)
        if progress:
            progress(stage, fraction, eta, analysis["id"])

    merged = _stabilize_segments_with_vad(_merge_segments(completed), vad_segments)
    _atomic_json(output_path, {
        "engine": ENGINE_VERSION, "timing": TIMING_VERSION,
        "language": language, "segments": merged,
    })
    path_name = "en_path" if str(language).startswith("en") else "ja_path"
    repository.update(analysis["id"], "ready", 1.0, 0, **{path_name: output_path})
    return analysis, merged


def lexical_correspondence(cues, segments, language):
    """Cheap mismatch evidence used after ASR, before any timeline warping."""
    from animepi_app.subtitles import normalize_for_language

    cue_tokens = set()
    audio_tokens = set()
    for cue in cues:
        if cue.alignable:
            value = normalize_for_language(cue.text, language)
            cue_tokens.update(value[index:index + 3] for index in range(max(0, len(value) - 2)))
    for segment in segments:
        value = normalize_for_language(segment.get("text"), language)
        audio_tokens.update(value[index:index + 3] for index in range(max(0, len(value) - 2)))
    if not cue_tokens:
        return 0.0
    return len(cue_tokens & audio_tokens) / len(cue_tokens)
