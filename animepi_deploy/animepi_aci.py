#!/usr/bin/env python3
"""Resource-bounded shadow analysis for AnimePi learning experiments."""

import argparse
import importlib.util
import json
import os
import resource
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

from animepi_learning import causal_gate


def temperature_c():
    try:
        return int(Path("/sys/class/thermal/thermal_zone0/temp").read_text().strip()) / 1000
    except Exception:
        return None


def converter_active():
    try:
        result = subprocess.run(
            ["systemctl", "show", "animepi-convert.service", "-p", "MainPID", "--value"],
            timeout=2, check=False, capture_output=True, text=True,
        )
        main_pid = int(result.stdout.strip() or 0)
        if main_pid <= 0:
            return False
        child = subprocess.run(
            ["pgrep", "-P", str(main_pid), "-x", "ffmpeg"],
            timeout=2, check=False, capture_output=True,
        )
        return child.returncode == 0
    except Exception:
        return False


def guard_reason(max_load=1.0, max_temp=65.0):
    if converter_active():
        return "converter_active"
    try:
        if os.getloadavg()[0] >= max_load:
            return "load_high"
    except OSError:
        pass
    temp = temperature_c()
    if temp is not None and temp >= max_temp:
        return "temperature_high"
    return ""


def read_events(root):
    events = []
    for path in sorted(Path(root).glob("*/*.jsonl")):
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        except OSError:
            continue
    return events


def experiment_counts(events):
    assignments = {}
    for event in events:
        if event.get("kind") != "episode_plan" or event.get("experiment") != "primer_exposure_v1":
            continue
        for item in event.get("assignments", []):
            key = (event.get("profile_id"), event.get("video"), item.get("word_key"))
            assignments[key] = item.get("assignment")
    counts = defaultdict(lambda: {"successes": 0, "total": 0})
    episodes = []
    seen = set()
    for event in events:
        if event.get("kind") != "echo" or event.get("experiment") != "primer_exposure_v1":
            continue
        key = (event.get("profile_id"), event.get("video"), event.get("word_key"))
        identity = (key, event.get("id"))
        if identity in seen:
            continue
        seen.add(identity)
        assignment = assignments.get(key, event.get("assignment"))
        if assignment not in ("primer", "control"):
            continue
        success = event.get("answer") in ("knew", "knew_it")
        counts[assignment]["total"] += 1
        counts[assignment]["successes"] += int(success)
        episodes.append({"assignment": assignment, "success": success, "profile_id": key[0]})
    return counts, episodes


def load_concept_web(path):
    path = Path(path)
    if path.is_dir():
        path = path / "aci" / "concepts.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("animepi_aci_concepts", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.ConceptWeb()


def analyze(event_dir, aci_path=""):
    events = read_events(event_dir)
    counts, episodes = experiment_counts(events)
    treatment = counts["primer"]
    control = counts["control"]
    gate = causal_gate(
        treatment["successes"], treatment["total"],
        control["successes"], control["total"],
    )
    concepts = []
    # ACI receives episodes only after the statistical adapter validates the effect.
    if gate.get("supported") and aci_path:
        web = load_concept_web(aci_path)
        if web is not None:
            for episode in episodes:
                web.record_episode(
                    context={"experiment:primer_exposure_v1", f"assignment:{episode['assignment']}"},
                    action=episode["assignment"], outcome="delayed_scene_retrieval",
                    success=episode["success"],
                )
            concepts = [
                {"name": concept.name, "conditions": sorted(concept.activation_conditions),
                 "stability": concept.stability}
                for concept in web.induce_concepts_from_episodes(min_support=20)
            ]
    return {
        "experiment": "primer_exposure_v1", "mode": "shadow",
        "primer": dict(treatment), "control": dict(control), "gate": gate,
        "concepts": concepts, "policy_authority": False,
    }


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2), encoding="utf-8")
    tmp.replace(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--event-dir", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--aci-path", default=os.environ.get("ACI_STAGE1_PATH", ""))
    parser.add_argument("--max-load", type=float, default=1.0)
    parser.add_argument("--max-temp", type=float, default=65.0)
    args = parser.parse_args()
    started = time.monotonic()
    reason = guard_reason(args.max_load, args.max_temp)
    report = {"created": int(time.time()), "skipped": bool(reason), "skip_reason": reason}
    if not reason:
        report.update(analyze(args.event_dir, args.aci_path))
    report["duration_seconds"] = round(time.monotonic() - started, 4)
    report["peak_rss_kb"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    report["temperature_c"] = temperature_c()
    atomic_json(args.output, report)
    print(json.dumps(report, separators=(",", ":")))


if __name__ == "__main__":
    main()
