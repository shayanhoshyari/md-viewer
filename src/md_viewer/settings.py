"""Settings shared by every server, such as the theme, in `settings.json` in the state folder."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Literal

from md_viewer.registry import state_dir

type Theme = Literal["auto", "light", "dark"]


def settings_path() -> Path:
    return state_dir() / "settings.json"


def read_settings() -> dict[str, Any]:
    """The saved settings; a missing or unreadable file is no settings."""
    try:
        data = json.loads(settings_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read_theme() -> Theme:
    """The saved theme choice, `auto` unless a valid one is saved."""
    match read_settings().get("theme"):
        case "light":
            return "light"
        case "dark":
            return "dark"
        case _:
            return "auto"


def save_settings(changes: dict[str, Any]) -> None:
    """Merge `changes` into the saved settings, written to a temp name and renamed into place."""
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {**read_settings(), **changes}
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".settings.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
