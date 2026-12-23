#!/usr/bin/env python3
"""Sandbox entry point for the predicted-stocks-week-01 bounty.

Copies PREDICTED.json from the bot directory to the output directory.
The file is copied byte-for-byte so the output is deterministic.
"""

import json
import os
import sys
from pathlib import Path


def find_source() -> Path | None:
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    candidate = bot_dir / "PREDICTED.json"
    if candidate.is_file():
        return candidate
    script_dir = Path(__file__).resolve().parent
    fallback = script_dir / "PREDICTED.json"
    if fallback.is_file():
        return fallback
    return None


def main() -> int:
    source = find_source()
    if source is None:
        print("PREDICTED.json not found in bot dir or script dir", file=sys.stderr)
        return 1
    try:
        raw = source.read_bytes()
        json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"invalid PREDICTED.json: {exc}", file=sys.stderr)
        return 1
    output_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    destination = output_dir / "PREDICTED.json"
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        if source.resolve() != destination.resolve():
            tmp = output_dir / ".PREDICTED.json.tmp"
            tmp.write_bytes(raw)
            os.replace(tmp, destination)
    except OSError as exc:
        print(f"failed to write {destination}: {exc}", file=sys.stderr)
        return 1
    print(f"copied {source} -> {destination} ({len(raw)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
