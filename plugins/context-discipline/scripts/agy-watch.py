#!/usr/bin/env python3
"""Live side-pane viewer for agy tool I/O (lnav by default, plus --toolong and --raw)."""

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_LOG = Path("/tmp/agy-io-stream.log")
DEFAULT_JSONL_DIR = Path("/tmp/agy-io")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Watch live agy tool calls, reads, writes, diffs, and outputs."
    )
    parser.add_argument("-n", "--lines", type=int, default=80, help="Initial lines for --raw (default: 80)")
    parser.add_argument("--clear", action="store_true", help="Clear stream log(s) before watching")
    parser.add_argument("--session", default="", help="Watch a specific 8-char session JSONL file")
    parser.add_argument("--raw", action="store_true", help="Use plain colorized ANSI tail -F instead of lnav")
    parser.add_argument("--toolong", action="store_true", help="Open JSONL stream in Textualize toolong via uvx")
    parser.add_argument("--file", default=str(DEFAULT_LOG), help=f"ANSI stream log path (default: {DEFAULT_LOG})")
    args = parser.parse_args()

    DEFAULT_JSONL_DIR.mkdir(parents=True, exist_ok=True)
    jsonl_path = DEFAULT_JSONL_DIR / (f"{args.session[:8]}.jsonl" if args.session else "all.jsonl")

    if args.clear:
        jsonl_path.write_text("", encoding="utf-8")
        Path(os.path.expanduser(args.file)).write_text("", encoding="utf-8")

    if args.toolong:
        jsonl_path.touch(exist_ok=True)
        os.execvp("uvx", ["uvx", "toolong", str(jsonl_path)])

    if not args.raw and shutil.which("lnav"):
        jsonl_path.touch(exist_ok=True)
        os.execvp("lnav", ["lnav", str(jsonl_path)])

    log_path = Path(os.path.expanduser(args.file))
    if not log_path.exists():
        log_path.write_text("", encoding="utf-8")

    print(f"\033[1;36magy-watch\033[0m — streaming live tool I/O from {log_path} (Ctrl-C to exit)", flush=True)
    try:
        subprocess.run(["tail", "-n", str(args.lines), "-F", str(log_path)], check=False)
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
