"""Where uploaded documents and photos are kept.

disk (default): files under UPLOAD_DIR, named by their SHA-256. db: inside the database (table stored_files), for
free hosts whose disk is wiped on every restart. A stored file is referred to by a key: a file path for disk, or
"db:<name>" for the database, so records from either store keep working.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from app import db
from app.config import settings
from app.db import StoredFile, utcnow


def save(data: bytes, name: str, content_type: Optional[str] = None, folder: str = "") -> str:
    """Store `data` as `name` (unique, e.g. a SHA-256 with a suffix) and return its key. Saving twice keeps one copy."""
    if settings.file_store == "db":
        key = f"db:{folder + '/' if folder else ''}{name}"
        with db.session() as s:
            if s.get(StoredFile, key) is None:
                s.add(StoredFile(key=key, content=data, content_type=content_type, size=len(data), created_at=utcnow()))
                s.commit()
        return key
    target = settings.upload_dir / folder / name if folder else settings.upload_dir / name
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        target.write_bytes(data)
    return str(target)


def read(key: str) -> bytes:
    if key.startswith("db:"):
        with db.session() as s:
            found = s.get(StoredFile, key)
        if found is None:
            raise FileNotFoundError(f"{key} is not in the database")
        return found.content
    return Path(key).read_bytes()


def exists(key: str) -> bool:
    if key.startswith("db:"):
        with db.session() as s:
            return s.get(StoredFile, key) is not None
    return Path(key).exists()
