from datetime import datetime
from pathlib import PurePath


def add_export_timestamp(filename: str, when: datetime | None = None) -> str:
    """Add the local export time to a file name before its extensions."""
    timestamp = (when or datetime.now().astimezone()).strftime("%Y%m%d_%H%M%S")
    path = PurePath(filename)
    suffix = "".join(path.suffixes)
    stem = filename[:-len(suffix)] if suffix else filename
    return f"{stem}_{timestamp}{suffix}"