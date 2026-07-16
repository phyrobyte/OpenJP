#!/usr/bin/env python3
"""Subtitle maintenance helpers for AnimePi."""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import animepi

VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".m4v", ".mov"}
SUB_EXTS = {".srt", ".ass", ".ssa", ".vtt"}
SUBTITLE_INDEX_VERSION = 1


def load_config(path):
    return animepi.load_config(path)


def run_json(args):
    out = subprocess.check_output(args, text=True)
    return json.loads(out)


def subtitle_ext(track):
    codec_id = track.get("properties", {}).get("codec_id", "")
    codec = track.get("codec", "").lower()
    if "utf8" in codec_id.lower() or "subrip" in codec:
        return ".srt"
    if "ass" in codec_id.lower() or "substation" in codec:
        return ".ass"
    if "ssa" in codec_id.lower():
        return ".ssa"
    return None


def subtitle_lang(track, used):
    props = track.get("properties", {})
    lang = str(props.get("language_ietf") or props.get("language") or "").casefold()
    primary = re.split(r"[-_]", lang, maxsplit=1)[0]
    name_words = set(re.findall(r"[a-z]+", str(props.get("track_name") or "").casefold()))
    if primary in {"ja", "jpn"} or name_words.intersection({"japanese", "nihongo"}):
        base = "ja"
    elif primary in {"en", "eng"} or "english" in name_words:
        base = "en"
    else:
        base = "und"
    lang_key = base
    n = 2
    while lang_key in used:
        lang_key = f"{base}{n}"
        n += 1
    used.add(lang_key)
    return lang_key


def strip_ass_text(text):
    text = re.sub(r"\{[^}]*\}", "", text)
    text = text.replace(r"\N", "\n").replace(r"\n", "\n").replace(r"\h", " ")
    return text.strip()


def ass_time_to_vtt(value):
    value = value.strip()
    parts = value.split(":")
    if len(parts) != 3:
        return "00:00:00.000"
    h, m, rest = parts
    if "." in rest:
        s, cs = rest.split(".", 1)
    else:
        s, cs = rest, "0"
    ms = (cs + "00")[:3]
    return f"{int(h):02d}:{int(m):02d}:{int(s):02d}.{ms}"


def srt_to_vtt(src, dest):
    text = Path(src).read_text(encoding="utf-8-sig", errors="replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(
        r"(\d{2}:\d{2}:\d{2}),(\d{3})\s+-->\s+(\d{2}:\d{2}:\d{2}),(\d{3})",
        r"\1.\2 --> \3.\4",
        text,
    )
    Path(dest).write_text("WEBVTT\n\n" + text.lstrip(), encoding="utf-8")


def ass_to_vtt(src, dest):
    lines = Path(src).read_text(encoding="utf-8-sig", errors="replace").splitlines()
    events = False
    fmt = []
    cues = []
    for line in lines:
        raw = line.strip()
        if raw.lower() == "[events]":
            events = True
            continue
        if not events:
            continue
        if raw.lower().startswith("format:"):
            fmt = [p.strip().lower() for p in raw.split(":", 1)[1].split(",")]
            continue
        if not raw.lower().startswith("dialogue:") or not fmt:
            continue
        data = raw.split(":", 1)[1].lstrip()
        fields = data.split(",", len(fmt) - 1)
        if len(fields) < len(fmt):
            continue
        item = dict(zip(fmt, fields))
        text = strip_ass_text(item.get("text", ""))
        if not text:
            continue
        cues.append((ass_time_to_vtt(item.get("start", "")), ass_time_to_vtt(item.get("end", "")), text))
    body = ["WEBVTT", ""]
    for start, end, text in cues:
        body.append(f"{start} --> {end}")
        body.append(text)
        body.append("")
    Path(dest).write_text("\n".join(body), encoding="utf-8")


def convert_to_vtt(path):
    src = Path(path)
    if src.suffix.lower() == ".vtt":
        return src
    dest = src.with_suffix(".vtt")
    if dest.exists() and dest.stat().st_mtime >= src.stat().st_mtime:
        return dest
    if src.suffix.lower() == ".srt":
        srt_to_vtt(src, dest)
    elif src.suffix.lower() in (".ass", ".ssa"):
        ass_to_vtt(src, dest)
    return dest


def scoped_files(lib, roots, suffixes):
    bases = [Path(root) for root in roots] if roots else [lib]
    found = set()
    for base in bases:
        if not base.exists():
            continue
        for path in base.rglob("*"):
            try:
                if any(part.startswith(".") for part in path.relative_to(lib).parts):
                    continue
            except ValueError:
                continue
            if path.suffix.lower() in suffixes:
                found.add(path)
    return sorted(found)


def subtitle_index_path(lib):
    return Path(lib) / ".animepi_subtitle_index.json"


def load_subtitle_index(lib):
    try:
        data = json.loads(subtitle_index_path(lib).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    if data.get("version") != SUBTITLE_INDEX_VERSION or not isinstance(data.get("items"), dict):
        return {"version": SUBTITLE_INDEX_VERSION, "items": {}}
    return data


def save_subtitle_index(lib, index):
    path = subtitle_index_path(lib)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(index, separators=(",", ":")), encoding="utf-8")
    tmp.replace(path)


def video_signature(video):
    stat = Path(video).stat()
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def existing_sidecars_ready(video):
    video = Path(video)
    raw = [
        path for path in video.parent.glob(f"{video.stem}.*")
        if path.suffix.lower() in (SUB_EXTS - {".vtt"}) and path.stat().st_size > 0
    ]
    return bool(raw) and all(
        path.with_suffix(".vtt").is_file()
        and path.with_suffix(".vtt").stat().st_size > 0
        and path.with_suffix(".vtt").stat().st_mtime_ns >= path.stat().st_mtime_ns
        for path in raw
    )


def extract_video_subtitles(video, lib=None, rebuild=False):
    """Preserve every embedded text subtitle track beside one source video."""
    video = Path(video)
    lib = Path(lib) if lib else video.parent
    info = run_json(["mkvmerge", "-J", str(video)])
    used = set()
    result = {"extracted": 0, "converted": 0, "unsupported": []}
    for track in info.get("tracks", []):
        if track.get("type") != "subtitles":
            continue
        ext = subtitle_ext(track)
        if not ext:
            result["unsupported"].append({
                "id": track.get("id"),
                "codec": track.get("codec") or track.get("properties", {}).get("codec_id") or "unknown",
            })
            continue
        lang = subtitle_lang(track, used)
        out = video.with_suffix(f".{lang}{ext}")
        if rebuild or not out.exists() or out.stat().st_size == 0:
            subprocess.run(
                ["mkvextract", "tracks", str(video), f"{track['id']}:{out}"],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            result["extracted"] += 1
        if not out.exists() or out.stat().st_size == 0:
            raise RuntimeError(f"subtitle extraction produced no data for track {track.get('id')}")
        vtt = convert_to_vtt(out)
        if not vtt.exists() or vtt.stat().st_size == 0:
            raise RuntimeError(f"subtitle conversion produced no data for {out.name}")
        result["converted"] += 1
    return result


def extract_embedded_subs(cfg, roots=None, rebuild=False):
    lib = Path(cfg["library_dir"])
    extracted = 0
    converted = 0
    videos = [
        path for path in scoped_files(lib, roots, VIDEO_EXTS)
        if not path.name.endswith((".web.mp4", ".part.mp4")) and ".part." not in path.name
    ]
    index = load_subtitle_index(lib)
    retained = {}
    for video in videos:
        relative = str(video.relative_to(lib))
        signature = video_signature(video)
        if not rebuild and (
            index.get("items", {}).get(relative) == signature or existing_sidecars_ready(video)
        ):
            retained[relative] = signature
            continue
        try:
            result = extract_video_subtitles(video, lib=lib, rebuild=rebuild)
        except Exception as exc:
            print(f"skip {video}: {exc}")
            continue
        extracted += result["extracted"]
        converted += result["converted"]
        retained[relative] = signature
        if result["unsupported"]:
            print(f"held unsupported subtitle tracks for {video.relative_to(lib)}: {result['unsupported']}")
    for relative, signature in index.get("items", {}).items():
        if relative not in retained and (lib / relative).is_file():
            retained[relative] = signature
    save_subtitle_index(lib, {"version": SUBTITLE_INDEX_VERSION, "items": retained})
    animepi.build_manifest(cfg)
    print(f"embedded subtitle pass complete: {extracted} extracted, {converted} vtt ready")


def convert_existing_sidecars(cfg, roots=None, rebuild=False):
    lib = Path(cfg["library_dir"])
    converted = 0
    for sub in scoped_files(lib, roots, SUB_EXTS - {".vtt"}):
        if rebuild:
            sub.with_suffix(".vtt").unlink(missing_ok=True)
        vtt = convert_to_vtt(sub)
        if vtt.exists():
            converted += 1
    animepi.build_manifest(cfg)
    print(f"sidecar conversion complete: {converted} vtt ready")


def fetch_jimaku_all(cfg):
    if not cfg.get("jimaku_token"):
        raise SystemExit("No jimaku_token configured.")
    lib = Path(cfg["library_dir"])
    by_title = {animepi.sanitize(s["title"]): s for s in cfg.get("series", [])}
    for series_dir in sorted(p for p in lib.iterdir() if p.is_dir()):
        tracked = by_title.get(series_dir.name, {})
        title = tracked.get("title", series_dir.name)
        anilist = tracked.get("anilist_id")
        print(f"fetching JP subs for {title}...")
        animepi.fetch_jp_subs(title, series_dir, cfg, anilist_id=anilist)
        for sub in series_dir.rglob("*"):
            if sub.suffix.lower() in (".srt", ".ass", ".ssa"):
                convert_to_vtt(sub)
    animepi.build_manifest(cfg)


def main():
    parser = argparse.ArgumentParser(description="AnimePi subtitle helpers")
    parser.add_argument("--config", default=os.environ.get("ANIMEPI_CONFIG", "/home/pi/animepi/animepi.config.json"))
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("extract", help="extract embedded MKV text subtitle tracks and convert to VTT")
    sub.add_parser("convert", help="convert existing SRT/ASS sidecars to VTT")
    sub.add_parser("jimaku", help="fetch JP subtitles for all library series")
    args = parser.parse_args()
    cfg = load_config(args.config)
    if args.cmd == "extract":
        extract_embedded_subs(cfg)
    elif args.cmd == "convert":
        convert_existing_sidecars(cfg)
    elif args.cmd == "jimaku":
        fetch_jimaku_all(cfg)


if __name__ == "__main__":
    main()
