# io-viewer

Live tool and file I/O streaming viewer for Google Antigravity CLI (`agy`).

## Included

- **`io-preview.py`** (`SessionStart`, `PreInvocation`, `PostToolUse`, `PostInvocation`, `Stop`): logs structured tool/file I/O to `/tmp/agy-io/` and drives the companion viewer.
- **`agy_viewer.py`**, **`agy-watch.py`**, **`rich_stream.py`**, **`transcript_sync.py`**, **`lnav-agy-io.json`**: live WezTerm pane and CLI watchers.
