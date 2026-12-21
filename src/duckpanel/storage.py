import os
import sys
import tempfile
from pathlib import Path


def default_directory() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/duckpanel"
    if sys.platform == "win32":
        return (
            Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData/Local")
            / "duckpanel"
        )
    return (
        Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local/share") / "duckpanel"
    )


def save(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        temp = Path(directory) / "state.json"
        temp.write_bytes(data)
        os.replace(temp, path)
