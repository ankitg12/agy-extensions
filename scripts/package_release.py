#!/usr/bin/env python3
"""Package agy-extensions plugins into deterministic .zip bundles and generate marketplace.json.

Usage:
    python3 scripts/package_release.py --tag v0.1.0 --repo ankitg12/agy-extensions
"""

from __future__ import annotations

import argparse
import hashlib
import json
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = ROOT / "plugins"
DIST_DIR = ROOT / "dist"


def _zip_plugin(plugin_dir: Path, out_zip: Path) -> str:
    """Create a deterministic zip preserving POSIX permissions (0755 on scripts/)."""
    files = sorted(
        p for p in plugin_dir.rglob("*") if p.is_file() and "__pycache__" not in p.parts
    )
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in files:
            rel = file_path.relative_to(plugin_dir).as_posix()
            info = zipfile.ZipInfo(rel, date_time=(2026, 1, 1, 0, 0, 0))
            mode = file_path.stat().st_mode & 0o777
            if rel.startswith("scripts/") and rel.endswith(".py"):
                mode |= 0o755
            info.external_attr = (0o100000 | mode) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, file_path.read_bytes())
    return hashlib.sha256(out_zip.read_bytes()).hexdigest()


def build_release(tag: str, repo: str, out_dir: Path = DIST_DIR) -> dict:
    expected_version = tag.lstrip("v")
    if out_dir.is_dir():
        for stale in out_dir.glob("*.zip"):
            stale.unlink()
    entries: list[dict] = []
    for plugin_dir in sorted(PLUGINS_DIR.iterdir()):
        manifest_path = plugin_dir / "plugin.json"
        if not manifest_path.is_file():
            continue
        meta = json.loads(manifest_path.read_text(encoding="utf-8"))
        name = meta["name"]
        version = meta.get("version", expected_version)
        if version != expected_version:
            raise SystemExit(
                f"{manifest_path}: version {version!r} does not match --tag {tag!r} (expected {expected_version!r})"
            )
        zip_name = f"{name}-{version}.zip"
        sha256 = _zip_plugin(plugin_dir, out_dir / zip_name)
        entries.append(
            {
                "name": name,
                "description": meta.get("description", ""),
                "version": version,
                "source": {
                    "url": f"https://github.com/{repo}/releases/download/{tag}/{zip_name}",
                    "sha256": sha256,
                },
            }
        )
    catalog = {
        "name": "agy-extensions",
        "owner": {"name": "Ankit Gaur", "url": "https://github.com/ankitg12"},
        "plugins": entries,
    }
    (ROOT / "marketplace.json").write_text(
        json.dumps(catalog, indent=2) + "\n", encoding="utf-8"
    )
    return catalog


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True, help="Release tag, e.g. v0.1.0")
    parser.add_argument(
        "--repo", default="ankitg12/agy-extensions", help="GitHub owner/repo"
    )
    args = parser.parse_args()
    catalog = build_release(args.tag, args.repo)
    print(f"Packaged {len(catalog['plugins'])} plugins into {DIST_DIR}/ and wrote marketplace.json")
    for p in catalog["plugins"]:
        print(f"  - {p['name']} ({p['source']['sha256'][:12]}...)")


if __name__ == "__main__":
    main()
