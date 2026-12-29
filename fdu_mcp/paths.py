"""Resolve private state without loading the browser stack for idle timer ticks."""
import os
import stat
import sys
from pathlib import Path


def state_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/fudan-course-mcp"
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        base = Path(local_app_data) if local_app_data else Path.home() / "AppData/Local"
        return base / "fudan-course-mcp"
    return Path.home() / ".local/state/fudan-course-mcp"


def private_dir(path: Path) -> None:
    """Keep idle ticks free of browser, parser and HTTP imports."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = path.lstat()
    if (not stat.S_ISDIR(metadata.st_mode) or path.is_symlink()
            or (sys.platform != "win32" and
                (metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) != 0o700))):
        from .parsers import SourceError
        raise SourceError("request_failed", "会话目录须由当前运行用户独占，权限须为 0700。")
