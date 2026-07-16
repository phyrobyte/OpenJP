#!/usr/bin/env python3
"""Compatibility command for the packaged AnimePi Japanese layer."""

import json
import sys

from animepi_app.japanese import furigana, health, lookup, pitch_for, setup, tokenize


def main() -> None:
    command = sys.argv[1] if len(sys.argv) > 1 else "help"
    if command == "setup":
        setup()
    elif command == "tokenize" and len(sys.argv) > 2:
        print(json.dumps(tokenize(sys.argv[2]), ensure_ascii=False, indent=2))
    elif command == "lookup" and len(sys.argv) > 2:
        print(json.dumps(lookup(sys.argv[2]), ensure_ascii=False, indent=2))
    elif command == "health":
        print(json.dumps(health(), ensure_ascii=False, indent=2))
    else:
        print("usage: animepi_jp.py setup | tokenize <text> | lookup <word> | health")


if __name__ == "__main__":
    main()
