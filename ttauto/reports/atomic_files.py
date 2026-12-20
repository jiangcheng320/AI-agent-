"""Atomic replacement of individual UTF-8 report files."""
import os
import tempfile
from pathlib import Path


def atomic_write_text(path: Path, text: str) -> None:
    """Publish only complete text; preserve the previous file on write failure.

    The temporary file is on the same filesystem. A JSON/Markdown pair is
    not a single transaction; directory durability is not guaranteed.
    """
    path = Path(path)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n",
                                         dir=path.parent, prefix=".report-",
                                         suffix=".tmp", delete=False) as stream:
            temp = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
