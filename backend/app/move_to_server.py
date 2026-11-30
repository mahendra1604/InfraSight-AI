"""Copy this computer's InfraSight data into the hosted PostgreSQL database (one time, before the server's first start).

    python -m app.move_to_server --to "postgresql+psycopg://USER:PASSWORD@HOST/DBNAME?sslmode=require"

Every table is copied as it is (users and their passwords too). Uploaded documents and photos are copied into the
database (the free host's disk is wiped on restart), and the records are pointed at them. Delay-risk predictions are
not copied: the server recomputes them. The target must be empty, unless --replace is given, which first deletes
everything in it.
"""
from __future__ import annotations

import argparse
import mimetypes
from pathlib import Path

from sqlalchemy import create_engine, func, select, text

from app import db
from app.config import settings

SKIP = {"predictions"}
BATCH = 500


def _file_key(path: str, folder: str) -> str:
    return f"db:{folder}/{Path(path).name}" if folder else f"db:{Path(path).name}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--to", required=True, help="the hosted PostgreSQL URL (postgresql+psycopg://...)")
    parser.add_argument("--replace", action="store_true", help="delete everything in the target first")
    args = parser.parse_args()
    if not args.to.startswith(("postgresql", "postgres://")):
        raise SystemExit("--to must be a PostgreSQL URL, e.g. postgresql+psycopg://user:password@host/db?sslmode=require")
    for plain in ("postgres://", "postgresql://"):
        if args.to.startswith(plain):
            args.to = "postgresql+psycopg://" + args.to[len(plain):]

    print(f"Source: {settings.database_url}")
    db.configure()
    db.init()   # bring the local database up to date first (new columns, projects, ID prefixes)
    source = db.engine
    target = create_engine(args.to, pool_pre_ping=True, connect_args={"prepare_threshold": None})
    db.Base.metadata.create_all(target)

    with target.connect() as conn:
        users = conn.execute(select(func.count()).select_from(db.User.__table__)).scalar()
    if users and not args.replace:
        raise SystemExit("The target already has data. Run again with --replace to delete it and copy this computer's data.")

    tables = [t for t in db.Base.metadata.sorted_tables if t.name not in SKIP]
    with target.begin() as out:
        if args.replace:
            out.execute(text("TRUNCATE " + ", ".join(f'"{t.name}"' for t in tables) + ", predictions CASCADE"))
        stored: dict[str, str] = {}

        def moved(path: str, folder: str) -> str:   # each file is copied once, however many records use it
            if path not in stored:
                stored[path] = _upload(out, path, folder)
            return stored[path]

        with source.connect() as src:
            for table in tables:
                rows = [dict(r._mapping) for r in src.execute(select(table))]
                if table.name == "analysis_jobs":
                    for row in rows:
                        row["stored_path"] = moved(row["stored_path"], row["sha256"][:2])
                if table.name == "photos":
                    for row in rows:
                        row["stored_path"] = moved(row["stored_path"], "photos")
                        row["thumb_path"] = moved(row["thumb_path"], "photos/thumbs")
                for i in range(0, len(rows), BATCH):
                    out.execute(table.insert(), rows[i:i + BATCH])
                print(f"  {table.name:<20} {len(rows):>6} rows")
        for table in tables:   # continue numbering after the copied rows
            pk = [c for c in table.primary_key.columns]
            if len(pk) == 1 and pk[0].autoincrement in (True, "auto") and str(pk[0].type) == "INTEGER":
                out.execute(text(f"SELECT setval(pg_get_serial_sequence('{table.name}', '{pk[0].name}'), "
                                 f"COALESCE((SELECT MAX({pk[0].name}) FROM {table.name}), 1), "
                                 f"(SELECT MAX({pk[0].name}) FROM {table.name}) IS NOT NULL)"))
        size = out.execute(text("SELECT COALESCE(SUM(size), 0) FROM stored_files")).scalar()
    print(f"Files in the database: {size / 1e6:.1f} MB. Done: start the server, then sign in with your usual accounts.")
    if size > 800e6:
        print("Warning: a free database has about 1 GB. Remove old uploads or move to a bigger plan.")


def _upload(conn, path: str, folder: str) -> str:
    """Copy one local file into stored_files; returns its key (or the old path when the file no longer exists)."""
    if not path or path.startswith("db:"):
        return path
    file = Path(path)
    if not file.exists():
        print(f"  (missing file kept as a reference: {file.name})")
        return path
    key = _file_key(path, folder)
    data = file.read_bytes()
    exists = conn.execute(select(db.StoredFile.key).where(db.StoredFile.key == key)).first()
    if not exists:
        conn.execute(db.StoredFile.__table__.insert(), [{"key": key, "content": data, "size": len(data),
                                                          "content_type": mimetypes.guess_type(file.name)[0],
                                                          "created_at": db.utcnow()}])
    return key


if __name__ == "__main__":
    main()
