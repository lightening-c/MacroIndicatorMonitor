"""Small atomic JSON cache shared by the public news and research feeds."""
import json
import os
from pathlib import Path
import tempfile

_DATA_DIR = Path(__file__).resolve().parent / "data"


def load_feed_cache(filename, defaults):
    try:
        with (_DATA_DIR / filename).open(encoding="utf-8") as stream:
            stored = json.load(stream)
        if not isinstance(stored, dict) or not isinstance(stored.get("items"), list):
            return dict(defaults)
        return {**defaults, **{key: stored.get(key, value) for key, value in defaults.items()}}
    except (OSError, ValueError, TypeError):
        return dict(defaults)


def save_feed_cache(filename, snapshot):
    """Persist a complete snapshot atomically; cache I/O must not fail a feed."""
    temporary = None
    try:
        _DATA_DIR.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=_DATA_DIR)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(snapshot, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, _DATA_DIR / filename)
    except OSError as exc:
        print(f"[WARN] feed cache write failed ({filename}): {type(exc).__name__}: {exc}", flush=True)
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass
