"""Resolve private state without loading the browser stack for idle timer ticks."""
import os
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
