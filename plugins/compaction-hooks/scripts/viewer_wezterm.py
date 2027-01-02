#!/usr/bin/env python3
"""WezTerm pane management, config/side toggles, and live `ov` navigation for agy_viewer."""

from __future__ import annotations

import contextlib
import ctypes
import fcntl
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from viewer_render import (  # noqa: E402
    IO_DIR,
    STATE_DIR,
    _build_ov_cmd,
    _find_cli,
    _hook,
    _safe_conv,
    active_stream_path_for_list,
    atomic_write_text,
    extract_image_path,
    sync_stream_file,
)

WIDE_COLS_THRESHOLD = 150
DEFAULT_VIEWER_TARGET = "window"
VALID_VIEWER_TARGETS = {"window", "tab", "pane", "auto"}
DEFAULT_VIEWER_SIDE = "right"
VALID_VIEWER_SIDES = {"left", "right"}


def _wezterm_bin() -> str | None:
    found = shutil.which("wezterm")
    if found:
        return found
    mac_bin = Path("/Applications/WezTerm.app/Contents/MacOS/wezterm")
    return str(mac_bin) if mac_bin.is_file() else None


def _wezterm_list(wez_bin: str) -> list[dict] | None:
    try:
        proc = subprocess.run(
            [wez_bin, "cli", "list", "--format", "json"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout)
        return data if isinstance(data, list) else None
    except Exception:
        return None


def _display_count() -> int | None:
    if sys.platform != "darwin":
        return None
    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        count = ctypes.c_uint32(0)
        if cg.CGGetActiveDisplayList(0, None, ctypes.byref(count)) == 0 and count.value > 0:
            return int(count.value)
    except Exception:
        pass
    return None


def _guard_config_path() -> Path:
    return Path(
        os.environ.get("AGY_GUARD_CONFIG")
        or Path.home() / ".gemini" / "config" / "agy-guard.json"
    )


def _viewer_config() -> dict[str, Any]:
    cfg_path = _guard_config_path()
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            viewer_cfg = raw.get("viewer")
            if isinstance(viewer_cfg, dict):
                return viewer_cfg
    except Exception:
        pass
    return {}


def _resolve_viewer_target(target: str | None = None) -> str:
    raw = (
        target.strip().lower()
        if isinstance(target, str) and target.strip().lower() in VALID_VIEWER_TARGETS
        else _viewer_target()
    )
    if raw == "auto":
        displays = _hook("_display_count", _display_count)()
        return "window" if displays is not None and displays >= 2 else "pane"
    return raw


def _viewer_target() -> str:
    env_val = (os.environ.get("AGY_VIEWER_TARGET") or "").strip().lower()
    if env_val in VALID_VIEWER_TARGETS:
        return env_val
    val = str(_viewer_config().get("target", "")).strip().lower()
    return val if val in VALID_VIEWER_TARGETS else DEFAULT_VIEWER_TARGET


def _viewer_side() -> str:
    env_val = (os.environ.get("AGY_VIEWER_SIDE") or "").strip().lower()
    if env_val in VALID_VIEWER_SIDES:
        return env_val
    val = str(_viewer_config().get("side", "")).strip().lower()
    return val if val in VALID_VIEWER_SIDES else DEFAULT_VIEWER_SIDE


def _update_viewer_cfg(key: str, compute_next: Callable[[str], str], default: str) -> str:
    cfg_path = _guard_config_path()
    data: dict[str, Any] = {}
    with contextlib.suppress(OSError, json.JSONDecodeError):
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            data = raw
    viewer_cfg = data.get("viewer")
    if not isinstance(viewer_cfg, dict):
        viewer_cfg = {}
        data["viewer"] = viewer_cfg
    current = str(viewer_cfg.get(key, default)).strip().lower()
    updated = compute_next(current)
    viewer_cfg[key] = updated
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cfg_path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, cfg_path)
    return updated


def flip_viewer_side() -> str:
    """Flip `viewer.side` (`left` <-> `right`) in agy-guard.json and return the new side."""
    return _update_viewer_cfg("side", lambda cur: "left" if cur != "left" else "right", DEFAULT_VIEWER_SIDE)


def flip_viewer_target() -> str:
    """Flip `viewer.target` (`pane` <-> `window`) in agy-guard.json and return the new target."""
    return _update_viewer_cfg(
        "target",
        lambda cur: "pane" if _resolve_viewer_target(cur) == "window" else "window",
        DEFAULT_VIEWER_TARGET,
    )


def choose_split_args(cols: int | None, side: str = DEFAULT_VIEWER_SIDE) -> list[str]:
    side_flag = "--left" if side == "left" else "--right"
    if cols is not None and cols >= WIDE_COLS_THRESHOLD:
        return [side_flag, "--percent", "42"]
    if cols is not None and cols >= 100:
        return [side_flag, "--percent", "48"]
    return ["--bottom", "--percent", "40"]


def build_spawn_cmd(
    wez_bin: str,
    origin_id: int,
    origin_cols: int | None,
    command: list[str],
    *,
    target: str | None = None,
    side: str | None = None,
) -> list[str]:
    """Build a WezTerm CLI spawn/split command honoring viewer.target (`pane`/`tab`/`window`/`auto`)."""
    resolved = _resolve_viewer_target(target)
    if resolved == "pane":
        return [
            wez_bin,
            "cli",
            "split-pane",
            "--pane-id",
            str(origin_id),
            *choose_split_args(origin_cols, side or _viewer_side()),
            "--",
            *command,
        ]
    if resolved == "tab":
        return [wez_bin, "cli", "spawn", "--pane-id", str(origin_id), "--", *command]
    return [wez_bin, "cli", "spawn", "--new-window", "--", *command]


def _build_viewer_cmd(
    wez_bin: str,
    origin_id: int,
    origin_cols: int | None,
    script_path: str,
    list_path: Path,
    target: str,
    side: str | None = None,
    stream_path: Path | None = None,
) -> list[str]:
    ov_bin = None if os.environ.get("AGY_VIEWER_NO_OV") else _hook("_find_cli", _find_cli)("ov")
    if ov_bin and stream_path is not None:
        viewer_argv = _build_ov_cmd(ov_bin, stream_path)
    else:
        viewer_argv = [
            sys.executable or "python3",
            script_path,
            "--watch",
            str(list_path),
            "--origin-pane",
            str(origin_id),
        ]
    return build_spawn_cmd(wez_bin, origin_id, origin_cols, viewer_argv, target=target, side=side)


def _read_live_pane_id(state_path: Path, live_ids: set[int]) -> int | None:
    if not state_path.exists():
        return None
    try:
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        pane_id = int(saved.get("pane_id", -1))
        return pane_id if pane_id in live_ids else None
    except Exception:
        return None


def _origin_pane_cols(panes: list[dict], origin_id: int) -> int | None:
    for p in panes:
        if p.get("pane_id") == origin_id:
            size = p.get("size") or {}
            if isinstance(size.get("cols"), int):
                return size["cols"]
            break
    return None


def _kill_pane(wez_bin: str, pane_id: int) -> None:
    with contextlib.suppress(Exception):
        subprocess.run(
            [wez_bin, "cli", "kill-pane", "--pane-id", str(pane_id)],
            capture_output=True,
            timeout=1.5,
            check=False,
        )


def is_subagent_payload(payload: dict[str, Any] | None) -> bool:
    """Return True when a hook payload belongs to a child subagent conversation."""
    if not payload:
        return False
    conv_id = str(payload.get("conversationId") or "").strip()
    root_id = str(payload.get("rootConversationId") or "").strip()
    return bool(root_id and conv_id and root_id != conv_id)


@contextlib.contextmanager
def _origin_lock(state_dir: Path, origin_id: int):
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / f"origin-{origin_id}.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)


def _read_origin_viewer(state_path: Path, live_ids: set[int]) -> tuple[int, str] | None:
    if not state_path.exists():
        return None
    try:
        saved = json.loads(state_path.read_text(encoding="utf-8"))
        pane_id = int(saved.get("pane_id", -1))
        conv_key = str(saved.get("conv_key") or "").strip()
        return (pane_id, conv_key) if pane_id in live_ids else None
    except Exception:
        return None


def _close_stale_origin_viewer(
    wez_bin: str,
    origin_viewer_path: Path,
    live_ids: set[int],
    origin_id: int,
    *,
    state_dir: Path | None = None,
) -> bool:
    origin_info = _read_origin_viewer(origin_viewer_path, live_ids)
    if origin_info is None:
        return False
    old_id, old_conv_key = origin_info
    if old_id == origin_id:
        return False
    _kill_pane(wez_bin, old_id)
    live_ids.discard(old_id)
    with contextlib.suppress(OSError):
        origin_viewer_path.unlink()
    if state_dir is not None and old_conv_key:
        with contextlib.suppress(OSError):
            (state_dir / f"{old_conv_key}.pane").unlink()
    return True


def _resolve_origin_pane(origin_pane: str | None) -> int | None:
    if os.environ.get("AGY_NO_WEZTERM_POPUP"):
        return None
    pane_str = origin_pane if origin_pane is not None else os.environ.get("WEZTERM_PANE")
    if not pane_str:
        return None
    try:
        return int(pane_str)
    except ValueError:
        return None


def find_live_viewer_pane(origin_id: int, key: str, state_dir: Path) -> tuple[str, int] | None:
    """Return `(wez_bin, viewer_pane_id)` if a viewer pane is currently open for this session."""
    wez_bin = _hook("_wezterm_bin", _wezterm_bin)()
    if not wez_bin:
        return None
    panes = _wezterm_list(wez_bin)
    if panes is None:
        return None
    live_ids = {int(p["pane_id"]) for p in panes if "pane_id" in p}
    pane_id = _read_live_pane_id(state_dir / f"{key}.pane", live_ids)
    if pane_id is None:
        origin_info = _read_origin_viewer(state_dir / f"origin-{origin_id}.pane", live_ids)
        if origin_info is not None and origin_info[1] == key:
            pane_id = origin_info[0]
    if pane_id is None or pane_id == origin_id:
        return None
    return wez_bin, pane_id


def jump_viewer_to_line(pane_id: int, line_num: int, *, wez_bin: str | None = None) -> bool:
    """Send `Esc g <line> Enter` to a live `ov` viewer pane so it jumps to that section in place."""
    if line_num < 1:
        return False
    wbin = wez_bin or _hook("_wezterm_bin", _wezterm_bin)()
    if not wbin:
        return False
    try:
        proc = subprocess.run(
            [wbin, "cli", "send-text", "--pane-id", str(pane_id), "--no-paste"],
            input=f"\x1bg{line_num}\r",
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _resolve_existing_viewer(
    pane_state_path: Path,
    origin_viewer_path: Path,
    key: str,
    origin_id: int,
    live_ids: set[int],
) -> tuple[int | None, int | None]:
    existing_id = _read_live_pane_id(pane_state_path, live_ids)
    origin_info = _read_origin_viewer(origin_viewer_path, live_ids)
    origin_pane_id = (
        origin_info[0] if origin_info is not None and origin_info[0] != origin_id else None
    )
    if existing_id is None and origin_info is not None and origin_info[1] == key:
        existing_id = origin_info[0]
    if existing_id == origin_id:
        existing_id = None
    return existing_id, origin_pane_id


def _close_panes_before_spawn(
    wez_bin: str,
    *,
    existing_id: int | None,
    refresh: bool,
    resolved_target: str,
    pane_state_path: Path,
    origin_viewer_path: Path,
    live_ids: set[int],
    origin_id: int,
    state_dir: Path,
    panes: list[dict],
) -> list[dict]:
    closed_any = False
    if existing_id is not None and refresh:
        _kill_pane(wez_bin, existing_id)
        live_ids.discard(existing_id)
        closed_any = True
        with contextlib.suppress(OSError):
            pane_state_path.unlink()

    if _close_stale_origin_viewer(
        wez_bin, origin_viewer_path, live_ids, origin_id, state_dir=state_dir
    ):
        closed_any = True

    if closed_any:
        refreshed_panes = _wezterm_list(wez_bin)
        if refreshed_panes is not None:
            return refreshed_panes
    return panes


def _pane_uses_active_stream(pane_state_path: Path) -> bool:
    if not pane_state_path.is_file():
        return False
    with contextlib.suppress(OSError, json.JSONDecodeError, ValueError, TypeError):
        return bool(json.loads(pane_state_path.read_text(encoding="utf-8")).get("active_stream"))
    return False


def _pane_window_id(panes: list[dict], pane_id: int | None) -> int | None:
    if pane_id is None:
        return None
    for p in panes:
        if p.get("pane_id") == pane_id and "window_id" in p:
            return int(p["window_id"])
    return None


def _can_refresh_in_place(
    panes: list[dict],
    existing_id: int | None,
    origin_id: int,
    resolved_target: str,
    pane_state_path: Path,
    *,
    refresh: bool,
    side: str | None,
) -> bool:
    if existing_id is None or not refresh or side is not None or not _pane_uses_active_stream(pane_state_path):
        return False
    orig_win = _pane_window_id(panes, origin_id)
    ex_win = _pane_window_id(panes, existing_id)
    if orig_win is not None and ex_win is not None:
        if resolved_target == "window" and ex_win == orig_win:
            return False
        if resolved_target == "pane" and ex_win != orig_win:
            return False
    return True


def _ensure_viewer_pane(
    wez_bin: str,
    origin_id: int,
    key: str,
    state_dir: Path,
    target: str | None,
    *,
    refresh: bool = False,
    only_if_open: bool = False,
    side: str | None = None,
    script_path: str | None = None,
) -> int | None:
    panes = _wezterm_list(wez_bin)
    if panes is None:
        return None

    live_ids = {int(p["pane_id"]) for p in panes if "pane_id" in p}
    if origin_id not in live_ids:
        return None

    pane_state_path = state_dir / f"{key}.pane"
    origin_viewer_path = state_dir / f"origin-{origin_id}.pane"
    existing_id, origin_pane_id = _resolve_existing_viewer(
        pane_state_path, origin_viewer_path, key, origin_id, live_ids
    )
    if only_if_open and existing_id is None and origin_pane_id is None:
        return None
    if existing_id is not None and not refresh:
        return existing_id

    resolved_target = _resolve_viewer_target(target)
    list_path = state_dir / f"{key}.list"
    if _can_refresh_in_place(
        panes,
        existing_id,
        origin_id,
        resolved_target,
        pane_state_path,
        refresh=refresh,
        side=side,
    ):
        # Swap `.active.stream.ansi` atomically in place so `ov --follow-name` reloads with zero pane flicker.
        sync_stream_file(list_path)
        return existing_id

    panes = _close_panes_before_spawn(
        wez_bin,
        existing_id=existing_id,
        refresh=refresh,
        resolved_target=resolved_target,
        pane_state_path=pane_state_path,
        origin_viewer_path=origin_viewer_path,
        live_ids=live_ids,
        origin_id=origin_id,
        state_dir=state_dir,
        panes=panes,
    )

    sync_stream_file(list_path)
    stream_path = active_stream_path_for_list(list_path)
    cmd = _build_viewer_cmd(
        wez_bin=wez_bin,
        origin_id=origin_id,
        origin_cols=_origin_pane_cols(panes, origin_id),
        script_path=script_path or str(Path(__file__).resolve().with_name("agy_viewer.py")),
        list_path=list_path,
        target=resolved_target,
        side=side,
        stream_path=stream_path,
    )
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=2.0, check=False)
    if proc.returncode != 0:
        return None
    try:
        new_pane_id = int(proc.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return None

    pane_state_path.write_text(
        json.dumps({"pane_id": new_pane_id, "origin_pane_id": origin_id, "active_stream": True}),
        encoding="utf-8",
    )
    origin_viewer_path.write_text(
        json.dumps({"pane_id": new_pane_id, "conv_key": key}),
        encoding="utf-8",
    )
    subprocess.run(
        [wez_bin, "cli", "activate-pane", "--pane-id", str(origin_id)],
        capture_output=True,
        timeout=1.5,
        check=False,
    )
    return new_pane_id


def _close_image_pane(
    wez_bin: str,
    conv_key: str,
    live_ids: set[int],
    origin_id: int,
    state_dir: Path,
) -> bool:
    if not conv_key:
        return False
    img_pane_file = state_dir / f"{conv_key}.image.pane"
    img_pane_id = _read_live_pane_id(img_pane_file, live_ids)
    closed = False
    if img_pane_id is not None and img_pane_id != origin_id:
        _kill_pane(wez_bin, img_pane_id)
        closed = True
    with contextlib.suppress(OSError):
        img_pane_file.unlink()
    return closed


def _write_image_pointer(image_state_path: Path, image_path: Path) -> None:
    atomic_write_text(image_state_path, f"{image_path}\n")


def maybe_open_image_sidecar(
    text: str,
    conv_id: str,
    *,
    origin_pane: str | None = None,
    anchor_pane_id: int | None = None,
    state_dir: Path = STATE_DIR,
) -> int | None:
    """Open/update the native `wezterm imgcat` sidecar if *text* references a local image."""
    cur_pane = os.environ.get("WEZTERM_PANE")
    if not cur_pane or os.environ.get("AGY_NO_WEZTERM_POPUP"):
        return None
    img = extract_image_path(text)
    if img is None:
        return None
    anchor = anchor_pane_id if anchor_pane_id is not None else (int(cur_pane) if cur_pane.isdigit() else None)
    return ensure_image_pane(
        img,
        conv_id,
        origin_pane=origin_pane or cur_pane,
        anchor_pane_id=anchor,
        state_dir=state_dir,
    )


def ensure_image_pane(
    image_path: Path,
    conv_id: str,
    *,
    origin_pane: str | None = None,
    state_dir: Path = STATE_DIR,
    script_path: str | None = None,
    anchor_pane_id: int | None = None,
) -> int | None:
    """Open (or update in place) a native WezTerm `imgcat` pane below the IO viewer."""
    origin_id = _resolve_origin_pane(origin_pane)
    wez_bin = _hook("_wezterm_bin", _wezterm_bin)() if origin_id is not None else None
    if origin_id is None or not wez_bin or not image_path.is_file():
        return None
    panes = _wezterm_list(wez_bin)
    if panes is None:
        return None
    live_ids = {int(p["pane_id"]) for p in panes if "pane_id" in p}
    if origin_id not in live_ids:
        return None

    key = _safe_conv(conv_id)
    image_state_path = state_dir / f"{key}.image.path"
    img_pane_file = state_dir / f"{key}.image.pane"
    _write_image_pointer(image_state_path, image_path)

    existing_img_id = _read_live_pane_id(img_pane_file, live_ids)
    if existing_img_id is not None and existing_img_id != origin_id:
        return existing_img_id

    viewer_pane_id = (
        anchor_pane_id
        if anchor_pane_id is not None and anchor_pane_id in live_ids
        else _read_live_pane_id(state_dir / f"{key}.pane", live_ids)
    )
    anchor_id = viewer_pane_id if (viewer_pane_id is not None and viewer_pane_id != origin_id) else origin_id
    split_flags = ["--bottom", "--percent", "35"] if anchor_id != origin_id else ["--right", "--percent", "45"]
    watch_script = script_path or str(Path(__file__).resolve().with_name("agy_viewer.py"))
    cmd = [
        wez_bin,
        "cli",
        "split-pane",
        "--pane-id",
        str(anchor_id),
        *split_flags,
        "--",
        sys.executable,
        watch_script,
        "--watch-image",
        str(image_state_path),
        "--origin-pane",
        str(origin_id),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=2.0, check=False)
    if proc.returncode != 0:
        return None
    try:
        new_pane_id = int(proc.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return None

    img_pane_file.write_text(
        json.dumps({"pane_id": new_pane_id, "origin_pane_id": origin_id}),
        encoding="utf-8",
    )
    subprocess.run([wez_bin, "cli", "activate-pane", "--pane-id", str(origin_id)], timeout=1.5, check=False)
    return new_pane_id


def _close_viewer_unlocked(
    origin_id: int,
    origin_viewer_path: Path,
    *,
    keep_conv_key: str | None,
    state_dir: Path,
) -> bool:
    if not origin_viewer_path.exists():
        return False
    try:
        saved = json.loads(origin_viewer_path.read_text(encoding="utf-8"))
        saved_pane_id = int(saved.get("pane_id", -1))
        saved_conv_key = str(saved.get("conv_key") or "").strip()
    except Exception:
        with contextlib.suppress(OSError):
            origin_viewer_path.unlink()
        return False

    if keep_conv_key and saved_conv_key == keep_conv_key:
        return False

    wez_bin = _hook("_wezterm_bin", _wezterm_bin)()
    panes = _wezterm_list(wez_bin) if wez_bin else None
    if not wez_bin or panes is None:
        return False
    live_ids = {int(p["pane_id"]) for p in panes if "pane_id" in p}
    closed = False
    if saved_pane_id in live_ids and saved_pane_id != origin_id:
        _kill_pane(wez_bin, saved_pane_id)
        closed = True
    if _close_image_pane(wez_bin, saved_conv_key, live_ids, origin_id, state_dir):
        closed = True
    with contextlib.suppress(OSError):
        origin_viewer_path.unlink()
    if saved_conv_key:
        with contextlib.suppress(OSError):
            (state_dir / f"{saved_conv_key}.pane").unlink()
    return closed


def close_viewer(
    origin_pane: str | None = None,
    *,
    keep_conv_key: str | None = None,
    state_dir: Path = STATE_DIR,
) -> bool:
    """Close any live split-pane viewer owned by `origin_pane`.

    If `keep_conv_key` is set and the open viewer already tracks that conversation,
    keep it open and return False.
    """
    pane_str = origin_pane if origin_pane is not None else os.environ.get("WEZTERM_PANE")
    if not pane_str:
        return False
    try:
        origin_id = int(pane_str)
    except ValueError:
        return False

    origin_viewer_path = state_dir / f"origin-{origin_id}.pane"
    if not origin_viewer_path.exists():
        return False
    with _origin_lock(state_dir, origin_id):
        return _close_viewer_unlocked(
            origin_id, origin_viewer_path, keep_conv_key=keep_conv_key, state_dir=state_dir
        )


def ensure_session_viewer(
    conv_id: str,
    origin_pane: str | None = None,
    *,
    state_dir: Path = STATE_DIR,
    target: str | None = None,
    script_path: str | None = None,
) -> int | None:
    """Open (or switch to) the split-pane viewer for a top-level `conv_id`."""
    origin_id = _resolve_origin_pane(origin_pane)
    wez_bin = _hook("_wezterm_bin", _wezterm_bin)() if origin_id is not None else None
    if origin_id is None or not wez_bin:
        return None
    with _origin_lock(state_dir, origin_id):
        return _ensure_viewer_pane(
            wez_bin, origin_id, _safe_conv(conv_id), state_dir, target, script_path=script_path
        )


def _resolve_reopen_key(
    origin_id: int,
    state_dir: Path,
    io_dir: Path = IO_DIR,
) -> str | None:
    conv_ptr = io_dir / f"pane-{origin_id}.conv"
    with contextlib.suppress(Exception):
        raw = conv_ptr.read_text(encoding="utf-8").strip()
        ck = _safe_conv(raw) if raw else ""
        if ck and (state_dir / f"{ck}.list").exists():
            return ck
    origin_file = state_dir / f"origin-{origin_id}.pane"
    with contextlib.suppress(Exception):
        data = json.loads(origin_file.read_text(encoding="utf-8"))
        ck = str(data.get("conv_key") or "").strip()
        if ck and (state_dir / f"{ck}.list").exists():
            return ck
    lists = [p for p in state_dir.glob("*.list") if p.is_file() and p.stat().st_size > 0]
    if not lists:
        return None
    return max(lists, key=lambda p: p.stat().st_mtime).stem


def reopen_viewer(
    origin_pane: str | None = None,
    *,
    state_dir: Path = STATE_DIR,
    target: str | None = None,
    io_dir: Path = IO_DIR,
    refresh: bool = False,
    only_if_open: bool = False,
    flip_side: bool = False,
    flip_target: bool = False,
) -> int | None:
    origin_id = _resolve_origin_pane(origin_pane)
    if origin_id is None:
        return None
    wez_bin = _hook("_wezterm_bin", _wezterm_bin)()
    if not wez_bin:
        return None
    new_side = flip_viewer_side() if flip_side else None
    new_target = flip_viewer_target() if flip_target else target
    if flip_side or flip_target:
        refresh = True
    key = _resolve_reopen_key(origin_id, state_dir, io_dir)
    if not key:
        return None
    with _origin_lock(state_dir, origin_id):
        return _ensure_viewer_pane(
            wez_bin,
            origin_id,
            key,
            state_dir,
            new_target,
            refresh=refresh,
            only_if_open=only_if_open,
            side=new_side,
        )


def _open_in_editor(md_path: Path) -> None:
    target = str(md_path)
    line_num: int | None = None
    if md_path.name.endswith(".io.json"):
        with contextlib.suppress(Exception):
            data = json.loads(md_path.read_text(encoding="utf-8", errors="replace"))
            if data.get("path"):
                target = str(data["path"])
            if isinstance(data.get("line"), int) and data["line"] > 0:
                line_num = data["line"]
    code_bin = shutil.which("code") or "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code"
    if Path(code_bin).is_file():
        cmd = [code_bin, "-g", f"{target}:{line_num}"] if line_num else [code_bin, target]
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif shutil.which("open"):
        subprocess.Popen(["open", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _toggle_zoom(wez_bin: str | None) -> None:
    pane_id = os.environ.get("WEZTERM_PANE", "").strip()
    if not wez_bin or not pane_id:
        return
    with contextlib.suppress(Exception):
        subprocess.run(
            [wez_bin, "cli", "zoom-pane", "--pane-id", pane_id, "--toggle"],
            capture_output=True,
            timeout=1.5,
            check=False,
        )


def _origin_pane_alive(wez_bin: str | None, origin_pane: int | None) -> bool:
    if origin_pane is None or not wez_bin:
        return True
    panes = _wezterm_list(wez_bin)
    if panes is None:
        return True
    return any(p.get("pane_id") == origin_pane for p in panes)
