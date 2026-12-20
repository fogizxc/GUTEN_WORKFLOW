#!/usr/bin/env python3
"""
Web App Publisher & Upload History Manager.

Reads downloaded book packages, attaches calculated pricing, strips optional
Project Gutenberg trademark boilerplate from store metadata, sends multipart
POST (metadata JSON + cover image + book.epub) to WEBAPP_API_URL, and records
every upload in state/history.db (upload_history table).
"""

import argparse
import json
import mimetypes
import os
import re
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import httpx
from dotenv import load_dotenv

from pricing import calculate_pricing

load_dotenv()

PG_TRADEMARK_RE = re.compile(
    r"(sourced from\s+)?project\s+gutenberg(?:\s+public\s+domain\s+collection)?",
    re.IGNORECASE,
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_upload_db(db_path: Path = Path("state/history.db")) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS download_history (
            book_id TEXT PRIMARY KEY,
            title TEXT,
            author TEXT,
            niche TEXT,
            filename TEXT,
            file_path TEXT,
            folder_path TEXT DEFAULT '',
            size_bytes INTEGER DEFAULT 0,
            word_count INTEGER DEFAULT 0,
            has_cover INTEGER DEFAULT 0,
            has_description INTEGER DEFAULT 0,
            has_author_bio INTEGER DEFAULT 0,
            status TEXT NOT NULL,
            source_csv TEXT,
            updated_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS upload_history (
            book_id TEXT NOT NULL,
            environment TEXT NOT NULL DEFAULT 'production',
            title TEXT,
            niche TEXT,
            price REAL,
            compare_at_price REAL,
            currency TEXT,
            remote_book_id TEXT DEFAULT '',
            endpoint TEXT,
            http_status INTEGER DEFAULT 0,
            status TEXT NOT NULL,
            error_message TEXT DEFAULT '',
            uploaded_at TEXT NOT NULL,
            PRIMARY KEY (book_id, environment)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_upload_env_status ON upload_history(environment, status)")
    conn.commit()
    return conn


def sanitize_metadata_for_store(meta: dict) -> dict:
    """Remove Project Gutenberg trademark mentions from commercial listing text."""
    clean = json.loads(json.dumps(meta))
    for field in ("description", "short_description", "license_note"):
        if isinstance(clean.get(field), str):
            val = PG_TRADEMARK_RE.sub("classic public domain archives", clean[field])
            clean[field] = re.sub(r"\s+", " ", val).strip()
    if isinstance(clean.get("authors"), list):
        for a in clean["authors"]:
            if isinstance(a.get("bio"), str):
                a["bio"] = re.sub(
                    r"\s+", " ",
                    PG_TRADEMARK_RE.sub("classic public domain archives", a["bio"]),
                ).strip()
    if isinstance(clean.get("seo"), dict) and isinstance(clean["seo"].get("meta_title"), str):
        clean["seo"]["meta_title"] = clean["seo"]["meta_title"].replace("— Free EPUB", "— Digital EPUB Edition")
    return clean


def get_pending_upload_rows(
    conn: sqlite3.Connection,
    environment: str,
    limit: int | None = None,
) -> list[dict]:
    sql = """
        SELECT d.book_id, d.title, d.niche, d.folder_path
        FROM download_history d
        LEFT JOIN upload_history u
            ON u.book_id = d.book_id AND u.environment = ?
        WHERE d.status = 'downloaded'
          AND (u.status IS NULL OR u.status != 'uploaded')
        ORDER BY d.updated_at ASC
    """
    params: list = [environment]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    rows = conn.execute(sql, params).fetchall()
    return [
        {"book_id": r[0], "title": r[1], "niche": r[2], "folder_path": r[3]}
        for r in rows
    ]


def record_upload(
    conn: sqlite3.Connection,
    book_id: str,
    environment: str,
    title: str,
    niche: str,
    pricing: dict,
    endpoint: str,
    status: str,
    http_status: int = 0,
    remote_book_id: str = "",
    error_message: str = "",
) -> None:
    conn.execute(
        """
        INSERT INTO upload_history (
            book_id, environment, title, niche, price, compare_at_price, currency,
            remote_book_id, endpoint, http_status, status, error_message, uploaded_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(book_id, environment) DO UPDATE SET
            title = excluded.title,
            niche = excluded.niche,
            price = excluded.price,
            compare_at_price = excluded.compare_at_price,
            currency = excluded.currency,
            remote_book_id = excluded.remote_book_id,
            endpoint = excluded.endpoint,
            http_status = excluded.http_status,
            status = excluded.status,
            error_message = excluded.error_message,
            uploaded_at = excluded.uploaded_at
        """,
        (
            book_id,
            environment,
            title,
            niche,
            pricing.get("price", 0),
            pricing.get("compare_at_price", 0),
            pricing.get("currency", "INR"),
            remote_book_id,
            endpoint,
            http_status,
            status,
            error_message[:500],
            utc_now(),
        ),
    )
    conn.commit()


def upload_pending_books(
    db_path: Path = Path("state/history.db"),
    api_url: str | None = None,
    api_key: str | None = None,
    environment: str | None = None,
    fixed_price: float | None = None,
    strip_trademark: bool | None = None,
    auto_delete_local: bool | None = None,
    limit: int | None = None,
) -> dict:
    load_dotenv(override=True)
    endpoint = (api_url or os.getenv("WEBAPP_API_URL", "")).strip()
    token = (api_key or os.getenv("WEBAPP_API_KEY", "")).strip()
    env = (environment or os.getenv("APP_ENV", "mock")).strip().lower()

    if strip_trademark is None:
        strip_trademark = os.getenv("STRIP_PG_TRADEMARK", "true").lower() == "true"
    if auto_delete_local is None:
        auto_delete_local = os.getenv("AUTO_DELETE_AFTER_UPLOAD", "false").lower() == "true"

    if not endpoint:
        raise ValueError("WEBAPP_API_URL is not configured in .env")

    conn = init_upload_db(db_path)
    pending = get_pending_upload_rows(conn, environment=env, limit=limit)

    summary = {
        "environment": env,
        "endpoint": endpoint,
        "queued": len(pending),
        "uploaded": 0,
        "failed": 0,
        "missing_local_files": 0,
        "cleaned_folders": 0,
        "items": [],
        "errors": [],
    }

    if not pending:
        conn.close()
        return summary

    headers = {"Authorization": f"Bearer {token}"} if token else {}

    with httpx.Client(timeout=httpx.Timeout(120.0, connect=15.0)) as client:
        for row in pending:
            book_id = row["book_id"]
            folder = Path(row["folder_path"]) if row["folder_path"] else None
            meta_file = folder / "metadata.json" if folder else None
            epub_file = folder / "book.epub" if folder else None

            if not folder or not meta_file.exists() or not epub_file.exists():
                summary["missing_local_files"] += 1
                summary["errors"].append(f"ID {book_id}: local folder/files missing on disk")
                continue

            raw_meta = json.loads(meta_file.read_text(encoding="utf-8"))
            pricing = calculate_pricing(raw_meta, fixed_price=fixed_price)
            raw_meta["pricing"] = pricing

            # Persist pricing inside local metadata.json as well
            meta_file.write_text(json.dumps(raw_meta, indent=2, ensure_ascii=False), encoding="utf-8")

            outbound_meta = sanitize_metadata_for_store(raw_meta) if strip_trademark else raw_meta

            cover_name = raw_meta.get("files", {}).get("cover")
            cover_file = (folder / cover_name) if cover_name else None
            if cover_file and not cover_file.exists():
                cover_file = None

            req_headers = dict(headers)
            req_headers["Idempotency-Key"] = f"gutenberg-{book_id}"

            file_handles = []
            try:
                epub_fh = epub_file.open("rb")
                file_handles.append(epub_fh)
                files = {
                    "epub": (epub_file.name, epub_fh, "application/epub+zip"),
                }
                if cover_file:
                    cover_fh = cover_file.open("rb")
                    file_handles.append(cover_fh)
                    mime = mimetypes.guess_type(cover_file.name)[0] or "image/jpeg"
                    files["cover"] = (cover_file.name, cover_fh, mime)

                resp = client.post(
                    endpoint,
                    headers=req_headers,
                    data={"metadata": json.dumps(outbound_meta, ensure_ascii=False)},
                    files=files,
                )

                if 200 <= resp.status_code < 300:
                    remote_id = ""
                    try:
                        body = resp.json()
                        remote_id = str(
                            body.get("remote_book_id")
                            or body.get("book_id")
                            or body.get("id")
                            or ""
                        )
                    except Exception:
                        pass

                    record_upload(
                        conn=conn,
                        book_id=book_id,
                        environment=env,
                        title=raw_meta.get("title", row["title"]),
                        niche=raw_meta.get("niche", row["niche"]),
                        pricing=pricing,
                        endpoint=endpoint,
                        status="uploaded",
                        http_status=resp.status_code,
                        remote_book_id=remote_id,
                    )
                    summary["uploaded"] += 1
                    summary["items"].append({
                        "book_id": book_id,
                        "title": raw_meta.get("title", row["title"]),
                        "niche": raw_meta.get("niche", row["niche"]),
                        "price": pricing["formatted_price"],
                        "remote_book_id": remote_id,
                    })

                    if auto_delete_local and folder.exists():
                        shutil.rmtree(folder, ignore_errors=True)
                        # Remove empty parent niche folder if no books remain inside it
                        if folder.parent.exists() and not any(folder.parent.iterdir()):
                            folder.parent.rmdir()
                        summary["cleaned_folders"] += 1
                else:
                    err_msg = f"HTTP {resp.status_code}: {resp.text[:200]}"
                    record_upload(
                        conn=conn,
                        book_id=book_id,
                        environment=env,
                        title=raw_meta.get("title", row["title"]),
                        niche=raw_meta.get("niche", row["niche"]),
                        pricing=pricing,
                        endpoint=endpoint,
                        status="failed",
                        http_status=resp.status_code,
                        error_message=err_msg,
                    )
                    summary["failed"] += 1
                    summary["errors"].append(f"ID {book_id}: {err_msg}")
            except Exception as e:
                err_msg = str(e)
                record_upload(
                    conn=conn,
                    book_id=book_id,
                    environment=env,
                    title=raw_meta.get("title", row["title"]),
                    niche=raw_meta.get("niche", row["niche"]),
                    pricing=pricing,
                    endpoint=endpoint,
                    status="failed",
                    http_status=0,
                    error_message=err_msg,
                )
                summary["failed"] += 1
                summary["errors"].append(f"ID {book_id}: {err_msg}")
            finally:
                for fh in file_handles:
                    try:
                        fh.close()
                    except Exception:
                        pass

    conn.close()
    return summary


def cleanup_uploaded_local_files(
    db_path: Path = Path("state/history.db"),
    environment: str | None = None,
) -> int:
    load_dotenv(override=True)
    env = (environment or os.getenv("APP_ENV", "mock")).strip().lower()
    conn = init_upload_db(db_path)
    rows = conn.execute(
        """
        SELECT d.folder_path
        FROM download_history d
        JOIN upload_history u
            ON u.book_id = d.book_id AND u.environment = ?
        WHERE u.status = 'uploaded' AND d.folder_path != ''
        """,
        (env,),
    ).fetchall()
    conn.close()

    removed = 0
    for (folder_str,) in rows:
        folder = Path(folder_str)
        if folder.exists() and folder.is_dir():
            shutil.rmtree(folder, ignore_errors=True)
            removed += 1
            if folder.parent.exists() and not any(folder.parent.iterdir()):
                folder.parent.rmdir()
    return removed


def main():
    parser = argparse.ArgumentParser(description="Upload pending downloaded books to configured web app.")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--price", type=float, default=None, help="Optional fixed price override")
    parser.add_argument("--cleanup", action="store_true", help="Delete local folders already uploaded")
    args = parser.parse_args()

    if args.cleanup:
        removed = cleanup_uploaded_local_files()
        print(f"Removed {removed} already-uploaded local book folder(s).")
        return

    res = upload_pending_books(limit=args.limit, fixed_price=args.price)
    print(json.dumps(res, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
