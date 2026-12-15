#!/usr/bin/env python3
"""Live side-pane viewer for agy read_file / write_file / edit_file previews."""

import argparse
import os
import subprocess
import sys
from pathlib import Path

DEFAULT_LOG = Path("/tmp/agy-io-stream.log")


def main() -> None:
    parser = argparse.ArgumentParser(description="Watch live agy file reads, writes, and edits.")
    parser.add_argument("-n", "--lines", type=int, default=80, help="Initial lines to show (default: 80)")
    parser.add_argument("--clear", action="store_true", help="Clear the stream log before watching")
    parser.add_argument("--file", default=str(DEFAULT_LOG), help=f"Stream log path (default: {DEFAULT_LOG})")
    args = parser.parse_args()

    log_path = Path(os.path.expanduser(args.file))
    if args.clear or not log_path.exists():
        log_path.write_text("", encoding="utf-8")

    print(f"\033[1;36magy-watch\033[0m — streaming live reads/writes/edits from {log_path} (Ctrl-C to exit)", flush=True)
    try:
        subprocess.run(["tail", "-n", str(args.lines), "-F", str(log_path)], check=False)
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
