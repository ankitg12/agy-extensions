#!/usr/bin/env python3
"""Live side-pane viewer for agy GUI/CLI sessions: prompts, thoughts, commands, diffs, and outputs."""

from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

HOOK_DIR = str(Path(__file__).resolve().parent)
if HOOK_DIR not in sys.path:
    sys.path.insert(0, HOOK_DIR)

import transcript_sync as tsync  # noqa: E402

DEFAULT_LOG = Path("/tmp/agy-io-stream.log")
DEFAULT_JSONL_DIR = Path("/tmp/agy-io")


def _fmt_age(mtime: float) -> str:
    sec = max(0, int(datetime.datetime.now().timestamp() - mtime))
    if sec < 60:
        return f"{sec}s ago"
    if sec < 3600:
        return f"{sec // 60}m ago"
    if sec < 86400:
        return f"{sec // 3600}h ago"
    return f"{sec // 86400}d ago"


def _last_user_prompt(tx_path: Path) -> str:
    try:
        lines = tx_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        if '"USER_INPUT"' not in line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("type") == "USER_INPUT":
            txt = tsync.extract_user_text(str(obj.get("content") or ""))
            if txt:
                return " ".join(txt.splitlines()[0].split())[:70]
    return ""


def print_sessions(limit: int = 12) -> None:
    sessions = tsync.discover_sessions(limit=limit)
    if not sessions:
        print("No GUI or CLI Antigravity transcripts found under ~/.gemini/antigravity{,-cli}/brain/")
        return
    print(f"{'SID':<10} {'ORIGIN':<5} {'UPDATED':<10} {'SIZE':>8}  LAST PROMPT")
    print("-" * 92)
    for s in sessions:
        kb = f"{s['size'] / 1024:.1f}K"
        prompt = _last_user_prompt(s["transcript"])
        print(f"{s['sid']:<10} {s['origin']:<5} {_fmt_age(s['mtime']):<10} {kb:>8}  {prompt}")


def _parse_fold_spec(spec: str, base: dict[str, int]) -> dict[str, int]:
    out = dict(base)
    for part in (spec or "").split(","):
        item = part.strip()
        if not item or "=" not in item:
            continue
        k, v = item.split("=", 1)
        with contextlib.suppress(ValueError):
            out[k.strip().lower()] = int(v.strip())
    return out


class LatestMirror:
    """Dynamically tracks the newest active GUI/CLI session into latest.jsonl + latest.ansi.log."""

    def __init__(
        self,
        jsonl_dir: Path,
        stream_log: Path,
        *,
        include_thoughts: bool = True,
        wrap_width: int | None = None,
        wrap_kinds: list[str] | None = None,
        roots: list[tuple[str, Path]] | None = None,
    ) -> None:
        self.jsonl_dir = jsonl_dir
        self.stream_log = stream_log
        self.include_thoughts = include_thoughts
        self.wrap_width = wrap_width
        self.wrap_kinds = wrap_kinds
        self.roots = roots
        self.latest_jsonl = jsonl_dir / "latest.jsonl"
        self.latest_ansi = jsonl_dir / "latest.ansi.log"
        self.active_id = ""
        self.active_sid = ""
        self._jsonl_offsets: dict[str, int] = {}
        self._ansi_offsets: dict[str, int] = {}
        self._initialized = False

    def _append_switch_banner(self, sid: str, origin: str) -> None:
        ts = datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")
        rec = {
            "ts": ts,
            "level": "notice",
            "session": sid,
            "step": 0,
            "tool": "SESSION",
            "kind": "session",
            "target": f"Switched to {sid} ({origin})",
            "summary": origin,
            "body": "",
        }
        with self.latest_jsonl.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        banner = f"\n\033[1;36m{'═' * 16} Switched to session {sid} ({origin}) {'═' * 16}\033[0m\n"
        with self.latest_ansi.open("a", encoding="utf-8") as f:
            f.write(banner)

    def _mirror_file(self, src: Path, dst: Path, offsets: dict[str, int], sid: str) -> int:
        if not src.exists():
            return 0
        size = src.stat().st_size
        off = offsets.get(sid, 0)
        if off > size:
            off = 0
        if off == size:
            return 0
        with src.open("rb") as f:
            f.seek(off)
            raw = f.read()
        nl = raw.rfind(b"\n")
        if nl < 0:
            return 0
        chunk = raw[: nl + 1]
        with dst.open("ab") as f:
            f.write(chunk)
        offsets[sid] = off + len(chunk)
        return len(chunk)

    def step(self) -> str:
        """Sync newest session and mirror new lines into latest.{jsonl,ansi.log}. Returns active sid."""
        latest = tsync.resolve_latest_session(roots=self.roots)
        if not latest:
            return self.active_sid
        sid = latest["sid"]
        switched = latest["id"] != self.active_id
        tsync.sync_session_transcript(
            latest["id"],
            jsonl_dir=self.jsonl_dir,
            stream_log=self.stream_log,
            transcript_path=latest["transcript"],
            include_thoughts=self.include_thoughts,
            wrap_width=self.wrap_width,
            wrap_kinds=self.wrap_kinds,
        )
        if not self._initialized:
            self.latest_jsonl.write_text("", encoding="utf-8")
            self.latest_ansi.write_text("", encoding="utf-8")
            self._initialized = True
        elif switched:
            self._append_switch_banner(sid, latest["origin"])
        self.active_id = latest["id"]
        self.active_sid = sid
        self._mirror_file(self.jsonl_dir / f"{sid}.jsonl", self.latest_jsonl, self._jsonl_offsets, sid)
        self._mirror_file(self.jsonl_dir / f"{sid}.ansi.log", self.latest_ansi, self._ansi_offsets, sid)
        return sid


def _sync_once(
    target_session: str,
    jsonl_dir: Path,
    stream_log: Path,
    include_thoughts: bool,
    wrap_width: int | None,
    wrap_kinds: list[str] | None,
    mirror: LatestMirror | None = None,
) -> int:
    if mirror is not None:
        mirror.step()
        return 1
    if target_session:
        return tsync.sync_session_transcript(
            target_session,
            jsonl_dir=jsonl_dir,
            stream_log=stream_log,
            include_thoughts=include_thoughts,
            wrap_width=wrap_width,
            wrap_kinds=wrap_kinds,
        )
    return tsync.sync_recent_transcripts(
        jsonl_dir=jsonl_dir,
        stream_log=stream_log,
        include_thoughts=include_thoughts,
        wrap_width=wrap_width,
        wrap_kinds=wrap_kinds,
    )


def _start_sync_thread(
    target_session: str,
    jsonl_dir: Path,
    stream_log: Path,
    include_thoughts: bool,
    wrap_width: int | None,
    wrap_kinds: list[str] | None,
    poll_s: float,
    mirror: LatestMirror | None = None,
) -> tuple[threading.Event, threading.Thread]:
    stop = threading.Event()

    def _loop() -> None:
        while not stop.wait(max(0.1, poll_s)):
            with contextlib.suppress(Exception):
                _sync_once(target_session, jsonl_dir, stream_log, include_thoughts, wrap_width, wrap_kinds, mirror)

    t = threading.Thread(target=_loop, name="agy-watch-sync", daemon=True)
    t.start()
    return stop, t


def _maybe_reexec_with_venv(raw_mode: bool, plain_mode: bool) -> None:
    if not raw_mode or plain_mode:
        return
    try:
        import rich  # noqa: F401
        return
    except ImportError:
        pass
    venv_py = Path(__file__).resolve().parent.parent / ".venv" / "bin" / "python"
    if venv_py.is_file() and Path(sys.executable).resolve() != venv_py.resolve():
        os.execv(str(venv_py), [str(venv_py), str(Path(__file__).resolve()), *sys.argv[1:]])


def main(argv: list[str] | None = None) -> None:
    wcfg = tsync.load_watch_config()
    parser = argparse.ArgumentParser(
        description="Watch live agy GUI/CLI prompts, thoughts, commands, reads, edits, diffs, and outputs."
    )
    parser.add_argument("-n", "--lines", type=int, default=None, help="Initial events for --raw (default: 25) or lines for --plain (default: 80)")
    parser.add_argument("--clear", action="store_true", help="Clear watched stream log(s) before watching")
    parser.add_argument("--session", default="", help="Watch a specific session ID or 8-char prefix")
    parser.add_argument("--latest", action="store_true", help="Dynamically follow whichever GUI/CLI session is newest")
    parser.add_argument("--list", action="store_true", help="List recent GUI/CLI sessions and exit")
    parser.add_argument("--raw", action="store_true", help="Live Rich-formatted terminal stream (Markdown/syntax/diffs)")
    parser.add_argument("--lnav", action="store_true", help="Force interactive lnav view (overrides config default_mode)")
    parser.add_argument("--plain", action="store_true", help="Use plain ANSI tail -F instead of Rich formatting")
    parser.add_argument("--once", action="store_true", help="Render the last -n events in --raw mode and exit")
    parser.add_argument("--toolong", action="store_true", help="Open JSONL stream in Textualize toolong via uvx")
    parser.add_argument("--no-thoughts", action="store_true", help="Hide THINK thought traces")
    parser.add_argument("--thoughts", action="store_true", help="Force showing THINK traces (overrides config)")
    parser.add_argument("--wrap-width", type=int, default=None, help=f"Soft-wrap column width for lnav/plain (default: {wcfg['wrap_width']}, 0=off)")
    parser.add_argument("--wrap-kinds", default="", help="Comma-separated kinds to wrap (default from ~/.gemini/config/agy-guard.json)")
    parser.add_argument("--no-wrap", action="store_true", help="Disable word wrapping")
    parser.add_argument("--fold", default="", help="Fold/cap lines per kind in --raw, e.g. think=8,cmd=40")
    parser.add_argument("--sync-only", action="store_true", help="Sync transcript(s) once and exit")
    parser.add_argument("--poll", type=float, default=None, help=f"Live transcript poll interval in seconds (default: {wcfg['poll_seconds']})")
    parser.add_argument("--file", default=str(DEFAULT_LOG), help=f"Global ANSI stream log path (default: {DEFAULT_LOG})")
    args = parser.parse_args(argv)

    if args.list:
        print_sessions()
        return

    use_raw = args.raw or args.plain or args.once or (not args.lnav and not args.toolong and wcfg["default_mode"] == "raw")
    if argv is None:
        _maybe_reexec_with_venv(use_raw, args.plain)

    DEFAULT_JSONL_DIR.mkdir(parents=True, exist_ok=True)
    stream_log = Path(os.path.expanduser(args.file))
    include_thoughts = False if args.no_thoughts else (True if args.thoughts else wcfg["include_thoughts"])
    word_wrap = not args.no_wrap
    wrap_width = 0 if args.no_wrap else (wcfg["wrap_width"] if args.wrap_width is None else args.wrap_width)
    wrap_kinds = [k.strip().lower() for k in args.wrap_kinds.split(",") if k.strip()] if args.wrap_kinds else wcfg["wrap_kinds"]
    fold_lines = _parse_fold_spec(args.fold, wcfg["fold_lines"])
    poll_s = wcfg["poll_seconds"] if args.poll is None else args.poll

    target_session = args.session.strip()
    mirror: LatestMirror | None = None
    if args.latest and not target_session:
        mirror = LatestMirror(
            DEFAULT_JSONL_DIR,
            stream_log,
            include_thoughts=include_thoughts,
            wrap_width=wrap_width,
            wrap_kinds=wrap_kinds,
        )
        sid = mirror.step()
        if not sid:
            print("No active GUI or CLI sessions found.", file=sys.stderr)
            sys.exit(1)
        jsonl_path = mirror.latest_jsonl
        raw_path = mirror.latest_ansi
        scope = f"latest (auto-switching, now {sid})"
    else:
        sid = tsync.safe_id(target_session)[:8] if target_session else ""
        jsonl_path = DEFAULT_JSONL_DIR / (f"{sid}.jsonl" if sid else "all.jsonl")
        raw_path = DEFAULT_JSONL_DIR / f"{sid}.ansi.log" if sid else stream_log
        scope = f"session {sid}" if sid else "all sessions"

    if args.clear:
        jsonl_path.write_text("", encoding="utf-8")
        raw_path.write_text("", encoding="utf-8")

    if mirror is None:
        _sync_once(target_session, DEFAULT_JSONL_DIR, stream_log, include_thoughts, wrap_width, wrap_kinds)
    if args.sync_only:
        return

    jsonl_path.touch(exist_ok=True)
    raw_path.touch(exist_ok=True)

    stop_ev, thread = _start_sync_thread(
        target_session, DEFAULT_JSONL_DIR, stream_log, include_thoughts, wrap_width, wrap_kinds, poll_s, mirror
    )
    try:
        if args.toolong:
            subprocess.run(["uvx", "toolong", str(jsonl_path)], check=False)
            return

        if not use_raw and shutil.which("lnav"):
            cmd = ["lnav", "-c", ":goto -1"]
            if not include_thoughts:
                cmd.extend(["-c", ":set-min-log-level info"])
            cmd.append(str(jsonl_path))
            subprocess.run(cmd, check=False)
            return

        if not args.plain:
            try:
                import rich_stream

                initial = 25 if args.lines is None else args.lines
                print(f"\033[1;36magy-watch\033[0m — streaming Rich live view ({scope}) from {jsonl_path} (Ctrl-C to exit)", flush=True)
                rich_stream.follow_jsonl(
                    jsonl_path,
                    initial_events=initial,
                    include_thoughts=include_thoughts,
                    fold_lines=fold_lines,
                    word_wrap=word_wrap,
                    poll_s=min(poll_s, 0.2),
                    once=args.once,
                )
                return
            except ImportError:
                pass

        n_lines = 80 if args.lines is None else args.lines
        print(f"\033[1;36magy-watch\033[0m — streaming plain ANSI ({scope}) from {raw_path} (Ctrl-C to exit)", flush=True)
        subprocess.run(["tail", "-n", str(n_lines), "-F", str(raw_path)], check=False)
    except KeyboardInterrupt:
        pass
    finally:
        stop_ev.set()
        thread.join(timeout=0.5)


if __name__ == "__main__":
    main()
