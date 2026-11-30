"""Site photos as evidence for an activity on a day.

Each photo is stored once by its SHA-256 with a 480-px thumbnail. The camera's own time and GPS position (EXIF) are
kept when the phone recorded them, and a photo taken on another day than the one it is filed under is flagged, so
the manager can tell an old photo from today's.
"""
from __future__ import annotations

import hashlib
import io
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select

from app import db, storage
from app.config import settings
from app.db import Activity, Audit, Photo, utcnow

MAX_BYTES = 10_000_000
THUMB_SIDE = 480
FORMATS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "TIFF": ".tif", "BMP": ".bmp"}


class PhotoError(ValueError):
    """Shown to the user (422)."""


FULL_SIDE_IN_DB = 2048   # a database store keeps photos at most this size (a free database has about 1 GB)


def _gps(exif) -> tuple[Optional[float], Optional[float]]:
    try:
        gps = exif.get_ifd(0x8825)
        if not gps or 2 not in gps or 4 not in gps:
            return None, None

        def degrees(value, ref):
            d, m, s = (float(x) for x in value)
            result = d + m / 60 + s / 3600
            return round(-result if ref in ("S", "W") else result, 6)

        return degrees(gps[2], gps.get(1, "N")), degrees(gps[4], gps.get(3, "E"))
    except Exception:
        return None, None


def _taken_at(exif) -> Optional[str]:
    try:
        raw = exif.get_ifd(0x8769).get(36867) or exif.get(306)   # DateTimeOriginal, else DateTime
        return datetime.strptime(str(raw).strip(), "%Y:%m:%d %H:%M:%S").isoformat() if raw else None
    except Exception:
        return None


def store(project_id: int, data: bytes, filename: str, user, work_date: date, activity_id: Optional[str] = None,
          caption: Optional[str] = None) -> dict[str, Any]:
    from PIL import Image, ImageOps, UnidentifiedImageError

    from app import planning

    if len(data) > MAX_BYTES:
        raise PhotoError("A photo must be at most 10 MB")
    if work_date > planning.today():
        raise PhotoError("A photo cannot be filed under a future day")
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except (UnidentifiedImageError, OSError) as exc:
        raise PhotoError("This is not a photo InfraSight can read (use JPEG, PNG, WebP, TIFF or BMP; set iPhones to "
                         "'Most compatible' instead of HEIC)") from exc
    if image.format not in FORMATS:
        raise PhotoError(f"{image.format} photos are not supported; use JPEG or PNG")
    with db.session() as s:
        if activity_id:
            activity = s.get(Activity, activity_id)
            if not activity or activity.project_id != project_id:
                raise PhotoError("That activity is not in this project")
    exif = image.getexif()
    taken_at, (lat, lon) = _taken_at(exif), _gps(exif)
    sha = hashlib.sha256(data).hexdigest()
    upright = ImageOps.exif_transpose(image).convert("RGB")
    full, suffix, media = data, FORMATS[image.format], Image.MIME.get(image.format, "image/jpeg")
    if settings.file_store == "db" and (max(image.size) > FULL_SIDE_IN_DB or len(data) > 1_500_000):
        smaller = upright.copy()
        smaller.thumbnail((FULL_SIDE_IN_DB, FULL_SIDE_IN_DB))
        buffer = io.BytesIO()
        smaller.save(buffer, "JPEG", quality=85)
        full, suffix, media = buffer.getvalue(), ".jpg", "image/jpeg"
    path = storage.save(full, f"{sha}{suffix}", media, folder="photos")
    small = upright.copy()
    small.thumbnail((THUMB_SIDE, THUMB_SIDE))
    buffer = io.BytesIO()
    small.save(buffer, "JPEG", quality=82)
    thumb = storage.save(buffer.getvalue(), f"{sha}.jpg", "image/jpeg", folder="photos/thumbs")
    with db.session() as s:
        photo = Photo(project_id=project_id, activity_id=activity_id or None, work_date=work_date.isoformat(),
                      caption=(caption or "").strip()[:300] or None, filename=(filename or "photo")[:300], sha256=sha,
                      stored_path=path, thumb_path=thumb, width=image.width, height=image.height,
                      taken_at=taken_at, latitude=lat, longitude=lon, uploaded_by=user.username, created_at=utcnow())
        s.add(photo)
        s.flush()
        s.add(Audit(report_id=0, project_id=project_id, action="photo_add", actor=user.username, created_at=utcnow(),
                    details=f"{user.display_name}; photo {photo.id} for {activity_id or 'the site'} on {work_date}"
                            + (f" (taken {taken_at[:16].replace('T', ' ')})" if taken_at else "")))
        s.commit()
        return photo_dict(photo, {})


def photo_dict(p: Photo, names: dict[str, str]) -> dict[str, Any]:
    other_day = bool(p.taken_at and p.taken_at[:10] != p.work_date)
    return {"id": p.id, "project_id": p.project_id, "activity_id": p.activity_id, "activity_name": names.get(p.activity_id),
            "work_date": p.work_date, "caption": p.caption, "filename": p.filename, "width": p.width, "height": p.height,
            "taken_at": p.taken_at, "latitude": p.latitude, "longitude": p.longitude, "uploaded_by": p.uploaded_by,
            "created_at": p.created_at, "taken_other_day": other_day}


def gallery(project_id: int, activity_id: Optional[str] = None, work_date: Optional[str] = None,
            date_from: Optional[str] = None, date_to: Optional[str] = None, limit: int = 200) -> list[dict[str, Any]]:
    with db.session() as s:
        query = select(Photo).where(Photo.project_id == project_id)
        if activity_id:
            query = query.where(Photo.activity_id == activity_id)
        if work_date:
            query = query.where(Photo.work_date == work_date)
        if date_from:
            query = query.where(Photo.work_date >= date_from)
        if date_to:
            query = query.where(Photo.work_date <= date_to)
        rows = list(s.scalars(query.order_by(Photo.work_date.desc(), Photo.id.desc()).limit(limit)))
        names = dict(s.execute(select(Activity.id, Activity.name).where(Activity.project_id == project_id)).all())
    return [photo_dict(p, names) for p in rows]


def file_of(project_id: int, photo_id: int, size: str = "thumb") -> tuple[bytes, str]:
    with db.session() as s:
        p = s.get(Photo, photo_id)
        if not p or p.project_id != project_id:
            raise LookupError("Photo not found in this project")
    key = p.thumb_path if size == "thumb" else p.stored_path
    try:
        data = storage.read(key)
    except (FileNotFoundError, OSError) as exc:
        raise LookupError("The photo file is missing on the server") from exc
    suffix = Path(key).suffix.lower()
    media = "image/jpeg" if suffix in (".jpg", ".jpeg") else f"image/{suffix.lstrip('.').replace('tif', 'tiff')}"
    return data, media


def remove(project_id: int, photo_id: int, user) -> None:
    with db.session() as s:
        p = s.get(Photo, photo_id)
        if not p or p.project_id != project_id:
            raise LookupError("Photo not found in this project")
        if user.role not in ("manager", "admin") and p.uploaded_by != user.username:
            raise PermissionError("Only the person who added a photo, or a manager, can remove it")
        s.delete(p)   # the file stays: another record may use the same picture
        s.add(Audit(report_id=0, project_id=project_id, action="photo_remove", actor=user.username, created_at=utcnow(),
                    details=f"{user.display_name}; photo {photo_id} removed"))
        s.commit()
