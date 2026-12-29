"""Static data and helpers for media."""

from __future__ import annotations

from pathlib import Path
import re
import stat
from threading import Lock

_PENDING_UPLOAD_DIR = ".pending-uploads"

_PENDING_UPLOAD_OWNER = ".wechat-media-uploads-v1"

_PENDING_UPLOAD_INIT_LOCK = Lock()

_RESTORE_STAGE_NAME_RE = re.compile(r"\.restore-[a-f0-9]{32}")

_RESTORE_STAGE_MARKER = ".owner"

_RESTORE_STAGE_MARKER_BYTES = b"wechat-media-restore-stage-v1\n"

def _owned_pending_upload_dir(root: Path) -> Path | None:
    stage = root / _PENDING_UPLOAD_DIR
    try:
        if not stat.S_ISDIR(root.lstat().st_mode) or not stat.S_ISDIR(stage.lstat().st_mode):
            return None
        owner = (stage / _PENDING_UPLOAD_OWNER).lstat()
    except FileNotFoundError:
        return None
    return stage if stat.S_ISREG(owner.st_mode) and owner.st_size == 0 else None

def _ensure_pending_upload_dir(root: Path) -> Path:
    with _PENDING_UPLOAD_INIT_LOCK:
        owned = _owned_pending_upload_dir(root)
        if owned is not None:
            return owned
        stage = root / _PENDING_UPLOAD_DIR
        stage.mkdir(mode=0o700, exist_ok=True)
        if not stat.S_ISDIR(stage.lstat().st_mode) or next(stage.iterdir(), None) is not None:
            raise FileExistsError("invalid_pending_upload_directory")
        stage.chmod(0o700)
        # The empty marker is created atomically, before any payload can be written.
        (stage / _PENDING_UPLOAD_OWNER).touch(mode=0o600, exist_ok=False)
        return stage
