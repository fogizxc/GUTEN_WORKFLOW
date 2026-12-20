#!/usr/bin/env python3
"""
Web App Publisher, Permanent Dual-History Ledger & Backup/Restore Manager.

Safety guarantees:
  1. SQLite BEFORE DELETE triggers permanently block deletion of recorded
     download_history (status='downloaded') and upload_history (status='uploaded') rows.
  2. Double duplicate check before every website upload + Idempotency-Key header.
  3. Local book folders in downloads/ are deleted ONLY AFTER re-verifying
     status='uploaded' in upload_history.
  4. Automatic local safety mirrors (CSV + crash-safe SQLite backup) in state/backups/
     plus search, export, Telegram cloud backup, and additive merge-restore.
"""

import argparse
import csv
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

DEFAULT_DB = Path("state/history.db")
DEFAULT_DOWNLOADS = Path("downloads")
DEFAULT_BACKUP_DIR = Path("state/backups")

PG_TRADEMARK_RE = re.compile(
    r"(sourced from\s+)?project\s+gutenberg(?:\s+public\s+domain\s+collection)?",
    re.IGNORECASE,
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_history_db(db_path: Path = DEFAULT_DB) -> sqlite3.Connection:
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
    conn.execute("CREATE INDEX IF NOT EXISTS idx_dl_status ON download_history(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_upload_env_status ON upload_history(environment, status)")

    # Database-level protection: permanently block deletion of recorded history rows
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS prevent_download_history_delete
        BEFORE DELETE ON download_history
        WHEN OLD.status = 'downloaded'
        BEGIN
            SELECT RAISE(ABORT, 'Permanent download_history records cannot be deleted');
        END;
    """)
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS prevent_upload_history_delete
        BEFORE DELETE ON upload_history
        WHEN OLD.status = 'uploaded'
        BEGIN
            SELECT RAISE(ABORT, 'Permanent upload_history records cannot be deleted');
        END;
    """)
    conn.commit()
    return conn


init_upload_db = init_history_db


def is_book_uploaded(conn: sqlite3.Connection, book_id: str, environment: str) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM upload_history
        WHERE book_id = ? AND environment = ? AND status = 'uploaded'
        LIMIT 1
        """,
        (str(book_id), environment),
    ).fetchone()
    return row is not None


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


def scan_downloaded_books(
    db_path: Path = DEFAULT_DB,
    downloads_dir: Path = DEFAULT_DOWNLOADS,
    environment: str | None = None,
) -> tuple[list[dict], list[dict]]:
    """
    Scans physical book folders inside downloads/<niche>/<book_folder>/.
    Returns:
      - ready_books: folders NOT yet uploaded in upload_history for `environment`
      - already_uploaded: folders confirmed as uploaded in upload_history
    """
    load_dotenv(override=True)
    env = (environment or os.getenv("APP_ENV", "mock")).strip().lower()
    conn = init_history_db(db_path)

    uploaded_ids = {
        str(r[0])
        for r in conn.execute(
            "SELECT book_id FROM upload_history WHERE environment = ? AND status = 'uploaded'",
            (env,),
        ).fetchall()
    }
    conn.close()

    ready_books: list[dict] = []
    already_uploaded: list[dict] = []
    seen_ids: set[str] = set()

    if downloads_dir.exists():
        meta_files = sorted(
            downloads_dir.glob("*/*/metadata.json"),
            key=lambda p: p.stat().st_mtime,
        )
        for meta_file in meta_files:
            folder = meta_file.parent
            epub_file = folder / "book.epub"
            if not epub_file.exists():
                continue
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except Exception:
                continue

            book_id = str(meta.get("gutenberg_id") or "").strip()
            if not book_id or book_id in seen_ids:
                continue
            seen_ids.add(book_id)

            entry = {
                "book_id": book_id,
                "title": meta.get("title") or f"Book {book_id}",
                "niche": meta.get("niche") or folder.parent.name,
                "folder_path": folder,
            }
            if book_id in uploaded_ids:
                already_uploaded.append(entry)
            else:
                ready_books.append(entry)

    return ready_books, already_uploaded


def delete_folder_if_verified_uploaded(
    conn: sqlite3.Connection,
    book_id: str,
    environment: str,
    folder: Path,
) -> bool:
    """
    Deletes a local book folder ONLY AFTER confirming in upload_history
    that (book_id, environment) has status='uploaded'.
    NEVER touches download_history or upload_history records.
    """
    if not is_book_uploaded(conn, book_id, environment):
        return False
    if not folder.exists() or not folder.is_dir():
        return False

    parent_niche_dir = folder.parent
    shutil.rmtree(folder, ignore_errors=True)
    if parent_niche_dir.exists() and parent_niche_dir.is_dir():
        if not any(parent_niche_dir.iterdir()):
            try:
                parent_niche_dir.rmdir()
            except OSError:
                pass
    return True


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
            str(book_id),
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


def push_downloaded_books(
    count: int | None = None,
    db_path: Path = DEFAULT_DB,
    downloads_dir: Path = DEFAULT_DOWNLOADS,
    api_url: str | None = None,
    api_key: str | None = None,
    environment: str | None = None,
    fixed_price: float | None = None,
    strip_trademark: bool | None = None,
    auto_delete_local: bool | None = None,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
) -> dict:
    load_dotenv(override=True)
    endpoint = (api_url or os.getenv("WEBAPP_API_URL", "")).strip()
    token = (api_key or os.getenv("WEBAPP_API_KEY", "")).strip()
    env = (environment or os.getenv("APP_ENV", "mock")).strip().lower()

    if strip_trademark is None:
        strip_trademark = os.getenv("STRIP_PG_TRADEMARK", "true").lower() == "true"
    if auto_delete_local is None:
        auto_delete_local = os.getenv("AUTO_DELETE_AFTER_UPLOAD", "true").lower() == "true"

    if not endpoint:
        raise ValueError("WEBAPP_API_URL is not configured in .env")

    # Duplicate Check #1: Scan downloads/ and separate books already in upload_history
    ready_books, already_uploaded_on_disk = scan_downloaded_books(
        db_path=db_path,
        downloads_dir=downloads_dir,
        environment=env,
    )

    conn = init_history_db(db_path)

    # Clean up any leftover local folders that are already verified in upload_history
    pre_cleaned = 0
    if auto_delete_local:
        for dup in already_uploaded_on_disk:
            if delete_folder_if_verified_uploaded(conn, dup["book_id"], env, dup["folder_path"]):
                pre_cleaned += 1

    target_batch = ready_books if count is None else ready_books[:count]

    summary = {
        "environment": env,
        "endpoint": endpoint,
        "available_before": len(ready_books),
        "requested": len(target_batch),
        "uploaded": 0,
        "skipped_duplicates": len(already_uploaded_on_disk),
        "failed": 0,
        "cleaned_folders": pre_cleaned,
        "remaining_ready": max(0, len(ready_books) - len(target_batch)),
        "items": [],
        "errors": [],
    }

    if not target_batch:
        conn.close()
        sync_history_backups(db_path=db_path, backup_dir=backup_dir)
        return summary

    headers = {"Authorization": f"Bearer {token}"} if token else {}

    with httpx.Client(timeout=httpx.Timeout(120.0, connect=15.0)) as client:
        for entry in target_batch:
            book_id = entry["book_id"]
            folder: Path = entry["folder_path"]
            meta_file = folder / "metadata.json"
            epub_file = folder / "book.epub"

            # Duplicate Check #2: Live SQLite check right before uploading this exact book
            if is_book_uploaded(conn, book_id, env):
                summary["skipped_duplicates"] += 1
                if auto_delete_local:
                    if delete_folder_if_verified_uploaded(conn, book_id, env, folder):
                        summary["cleaned_folders"] += 1
                continue

            if not meta_file.exists() or not epub_file.exists():
                summary["failed"] += 1
                summary["errors"].append(f"ID {book_id}: local folder files missing")
                continue

            raw_meta = json.loads(meta_file.read_text(encoding="utf-8"))
            pricing = calculate_pricing(raw_meta, fixed_price=fixed_price)
            raw_meta["pricing"] = pricing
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
                files = {"epub": (epub_file.name, epub_fh, "application/epub+zip")}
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
                        title=raw_meta.get("title", entry["title"]),
                        niche=raw_meta.get("niche", entry["niche"]),
                        pricing=pricing,
                        endpoint=endpoint,
                        status="uploaded",
                        http_status=resp.status_code,
                        remote_book_id=remote_id,
                    )
                    summary["uploaded"] += 1
                    summary["items"].append({
                        "book_id": book_id,
                        "title": raw_meta.get("title", entry["title"]),
                        "niche": raw_meta.get("niche", entry["niche"]),
                        "price": pricing["formatted_price"],
                        "remote_book_id": remote_id,
                    })

                    # Delete local book folder ONLY after confirming upload_history record
                    if auto_delete_local:
                        if delete_folder_if_verified_uploaded(conn, book_id, env, folder):
                            summary["cleaned_folders"] += 1
                else:
                    err_msg = f"HTTP {resp.status_code}: {resp.text[:200]}"
                    record_upload(
                        conn=conn,
                        book_id=book_id,
                        environment=env,
                        title=raw_meta.get("title", entry["title"]),
                        niche=raw_meta.get("niche", entry["niche"]),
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
                    title=raw_meta.get("title", entry["title"]),
                    niche=raw_meta.get("niche", entry["niche"]),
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

    # Refresh local safety mirrors after every push
    sync_history_backups(db_path=db_path, backup_dir=backup_dir)

    still_ready, _ = scan_downloaded_books(db_path=db_path, downloads_dir=downloads_dir, environment=env)
    summary["remaining_ready"] = len(still_ready)
    return summary


# --- Separate Permanent History Queries, Search, Export, Backup & Restore ---

def get_download_history_report(db_path: Path = DEFAULT_DB, recent_limit: int = 10) -> dict:
    conn = init_history_db(db_path)
    totals = {}
    total_bytes = 0
    for status, cnt, bsz in conn.execute(
        "SELECT status, COUNT(*), COALESCE(SUM(size_bytes), 0) FROM download_history GROUP BY status"
    ).fetchall():
        totals[status] = cnt
        if status == "downloaded":
            total_bytes = bsz

    by_niche = conn.execute(
        """
        SELECT niche, COUNT(*)
        FROM download_history
        WHERE status = 'downloaded'
        GROUP BY niche
        ORDER BY COUNT(*) DESC
        """
    ).fetchall()

    recent = conn.execute(
        """
        SELECT book_id, title, niche, source_csv, updated_at
        FROM download_history
        WHERE status = 'downloaded'
        ORDER BY updated_at DESC
        LIMIT ?
        """,
        (recent_limit,),
    ).fetchall()
    conn.close()

    return {
        "downloaded": totals.get("downloaded", 0),
        "not_found": totals.get("not_found", 0),
        "failed": totals.get("failed", 0),
        "total_mb": round(total_bytes / (1024 ** 2), 2),
        "by_niche": by_niche,
        "recent": recent,
    }


def get_upload_history_report(
    db_path: Path = DEFAULT_DB,
    environment: str | None = None,
    recent_limit: int = 10,
) -> dict:
    load_dotenv(override=True)
    env = (environment or os.getenv("APP_ENV", "mock")).strip().lower()
    conn = init_history_db(db_path)

    totals = {}
    for status, cnt in conn.execute(
        "SELECT status, COUNT(*) FROM upload_history WHERE environment = ? GROUP BY status",
        (env,),
    ).fetchall():
        totals[status] = cnt

    all_envs_uploaded = conn.execute(
        "SELECT COUNT(*) FROM upload_history WHERE status = 'uploaded'"
    ).fetchone()[0]

    by_niche = conn.execute(
        """
        SELECT niche, COUNT(*)
        FROM upload_history
        WHERE environment = ? AND status = 'uploaded'
        GROUP BY niche
        ORDER BY COUNT(*) DESC
        """,
        (env,),
    ).fetchall()

    recent = conn.execute(
        """
        SELECT book_id, title, niche, price, currency, remote_book_id, uploaded_at
        FROM upload_history
        WHERE environment = ? AND status = 'uploaded'
        ORDER BY uploaded_at DESC
        LIMIT ?
        """,
        (env, recent_limit),
    ).fetchall()
    conn.close()

    return {
        "environment": env,
        "uploaded": totals.get("uploaded", 0),
        "all_envs_uploaded": all_envs_uploaded,
        "failed": totals.get("failed", 0),
        "by_niche": by_niche,
        "recent": recent,
    }


def search_history(
    table: str,
    query: str,
    db_path: Path = DEFAULT_DB,
    environment: str | None = None,
    limit: int = 15,
) -> list[tuple]:
    q = f"%{query.strip()}%"
    conn = init_history_db(db_path)
    if table == "download_history":
        rows = conn.execute(
            """
            SELECT book_id, title, author, niche, status, updated_at
            FROM download_history
            WHERE book_id LIKE ? OR title LIKE ? OR author LIKE ? OR niche LIKE ?
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (q, q, q, q, limit),
        ).fetchall()
    elif table == "upload_history":
        load_dotenv(override=True)
        env = (environment or os.getenv("APP_ENV", "mock")).strip().lower()
        rows = conn.execute(
            """
            SELECT book_id, title, niche, price, currency, remote_book_id, status, uploaded_at
            FROM upload_history
            WHERE environment = ?
              AND (book_id LIKE ? OR title LIKE ? OR niche LIKE ? OR remote_book_id LIKE ?)
            ORDER BY uploaded_at DESC
            LIMIT ?
            """,
            (env, q, q, q, q, limit),
        ).fetchall()
    else:
        conn.close()
        raise ValueError(f"Unknown history table: {table}")
    conn.close()
    return rows


def export_history_table_csv(
    table: str,
    out_path: Path,
    db_path: Path = DEFAULT_DB,
    environment: str | None = None,
    all_envs: bool = False,
) -> int:
    conn = init_history_db(db_path)
    if table == "download_history":
        headers = [
            "book_id", "title", "author", "niche", "filename", "file_path", "folder_path",
            "size_bytes", "word_count", "has_cover", "has_description", "has_author_bio",
            "status", "source_csv", "updated_at",
        ]
        rows = conn.execute(
            f"SELECT {', '.join(headers)} FROM download_history ORDER BY updated_at ASC"
        ).fetchall()
    elif table == "upload_history":
        headers = [
            "book_id", "environment", "title", "niche", "price", "compare_at_price",
            "currency", "remote_book_id", "endpoint", "http_status", "status",
            "error_message", "uploaded_at",
        ]
        if all_envs:
            rows = conn.execute(
                f"SELECT {', '.join(headers)} FROM upload_history ORDER BY uploaded_at ASC"
            ).fetchall()
        else:
            load_dotenv(override=True)
            env = (environment or os.getenv("APP_ENV", "mock")).strip().lower()
            rows = conn.execute(
                f"SELECT {', '.join(headers)} FROM upload_history WHERE environment = ? ORDER BY uploaded_at ASC",
                (env,),
            ).fetchall()
    else:
        conn.close()
        raise ValueError(f"Unknown history table: {table}")

    conn.close()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        writer.writerows(rows)
    return len(rows)


def sync_history_backups(
    db_path: Path = DEFAULT_DB,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
) -> dict:
    """
    Writes crash-safe local backup mirrors of BOTH histories from Day 1:
      - state/backups/download_history_backup.csv
      - state/backups/upload_history_backup.csv (all environments)
      - state/backups/history_backup.db (hot SQLite backup API)
    """
    backup_dir.mkdir(parents=True, exist_ok=True)
    dl_csv = backup_dir / "download_history_backup.csv"
    ul_csv = backup_dir / "upload_history_backup.csv"
    db_copy = backup_dir / "history_backup.db"

    dl_rows = export_history_table_csv("download_history", dl_csv, db_path=db_path)
    ul_rows = export_history_table_csv("upload_history", ul_csv, db_path=db_path, all_envs=True)

    src_conn = init_history_db(db_path)
    dst_conn = sqlite3.connect(db_copy)
    with dst_conn:
        src_conn.backup(dst_conn)
    dst_conn.close()
    src_conn.close()

    return {
        "download_csv": dl_csv,
        "upload_csv": ul_csv,
        "db_backup": db_copy,
        "download_rows": dl_rows,
        "upload_rows": ul_rows,
        "synced_at": utc_now(),
    }


def restore_history_from_file(
    file_path: Path,
    db_path: Path = DEFAULT_DB,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
) -> dict:
    """
    Additive-only restore (INSERT OR IGNORE): merges missing records from a backup
    .db or .csv file into state/history.db without deleting or overwriting existing rows.
    """
    if not file_path.exists():
        raise FileNotFoundError(f"Backup file not found: {file_path}")

    conn = init_history_db(db_path)
    dl_added = 0
    ul_added = 0
    suffix = file_path.suffix.lower()

    if suffix == ".db":
        before_dl = conn.execute("SELECT COUNT(*) FROM download_history").fetchone()[0]
        before_ul = conn.execute("SELECT COUNT(*) FROM upload_history").fetchone()[0]

        conn.execute("ATTACH DATABASE ? AS backup_src", (str(file_path),))
        src_tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM backup_src.sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "download_history" in src_tables:
            conn.execute("""
                INSERT OR IGNORE INTO download_history (
                    book_id, title, author, niche, filename, file_path, folder_path,
                    size_bytes, word_count, has_cover, has_description, has_author_bio,
                    status, source_csv, updated_at
                )
                SELECT
                    book_id, title, author, niche, filename, file_path, folder_path,
                    size_bytes, word_count, has_cover, has_description, has_author_bio,
                    status, source_csv, updated_at
                FROM backup_src.download_history
            """)
        if "upload_history" in src_tables:
            conn.execute("""
                INSERT OR IGNORE INTO upload_history (
                    book_id, environment, title, niche, price, compare_at_price,
                    currency, remote_book_id, endpoint, http_status, status,
                    error_message, uploaded_at
                )
                SELECT
                    book_id, environment, title, niche, price, compare_at_price,
                    currency, remote_book_id, endpoint, http_status, status,
                    error_message, uploaded_at
                FROM backup_src.upload_history
            """)
        conn.commit()
        conn.execute("DETACH DATABASE backup_src")

        after_dl = conn.execute("SELECT COUNT(*) FROM download_history").fetchone()[0]
        after_ul = conn.execute("SELECT COUNT(*) FROM upload_history").fetchone()[0]
        dl_added = max(0, after_dl - before_dl)
        ul_added = max(0, after_ul - before_ul)
        source_type = "sqlite_db"

    elif suffix == ".csv":
        with file_path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            fields = set(reader.fieldnames or [])
            rows = list(reader)

        if {"book_id", "environment", "uploaded_at"}.issubset(fields):
            source_type = "upload_history_csv"
            before_ul = conn.execute("SELECT COUNT(*) FROM upload_history").fetchone()[0]
            for r in rows:
                bid = (r.get("book_id") or "").strip()
                if not bid:
                    continue
                conn.execute(
                    """
                    INSERT OR IGNORE INTO upload_history (
                        book_id, environment, title, niche, price, compare_at_price,
                        currency, remote_book_id, endpoint, http_status, status,
                        error_message, uploaded_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        bid,
                        (r.get("environment") or "production").strip().lower(),
                        r.get("title") or "",
                        r.get("niche") or "",
                        float(r.get("price") or 0),
                        float(r.get("compare_at_price") or 0),
                        r.get("currency") or "INR",
                        r.get("remote_book_id") or "",
                        r.get("endpoint") or "",
                        int(float(r.get("http_status") or 0)),
                        r.get("status") or "uploaded",
                        r.get("error_message") or "",
                        r.get("uploaded_at") or utc_now(),
                    ),
                )
            conn.commit()
            after_ul = conn.execute("SELECT COUNT(*) FROM upload_history").fetchone()[0]
            ul_added = max(0, after_ul - before_ul)
        elif {"book_id", "status", "updated_at"}.issubset(fields):
            source_type = "download_history_csv"
            before_dl = conn.execute("SELECT COUNT(*) FROM download_history").fetchone()[0]
            for r in rows:
                bid = (r.get("book_id") or "").strip()
                if not bid:
                    continue
                conn.execute(
                    """
                    INSERT OR IGNORE INTO download_history (
                        book_id, title, author, niche, filename, file_path, folder_path,
                        size_bytes, word_count, has_cover, has_description, has_author_bio,
                        status, source_csv, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        bid,
                        r.get("title") or "",
                        r.get("author") or "",
                        r.get("niche") or "",
                        r.get("filename") or "",
                        r.get("file_path") or "",
                        r.get("folder_path") or "",
                        int(float(r.get("size_bytes") or 0)),
                        int(float(r.get("word_count") or 0)),
                        int(float(r.get("has_cover") or 0)),
                        int(float(r.get("has_description") or 0)),
                        int(float(r.get("has_author_bio") or 0)),
                        r.get("status") or "downloaded",
                        r.get("source_csv") or "restored",
                        r.get("updated_at") or utc_now(),
                    ),
                )
            conn.commit()
            after_dl = conn.execute("SELECT COUNT(*) FROM download_history").fetchone()[0]
            dl_added = max(0, after_dl - before_dl)
        else:
            conn.close()
            raise ValueError(
                "Unrecognized CSV format. Upload a download_history.csv, upload_history.csv, or history_backup.db file."
            )
    else:
        conn.close()
        raise ValueError("Unsupported file type. Upload a .csv or .db history backup file.")

    conn.close()
    sync_history_backups(db_path=db_path, backup_dir=backup_dir)
    return {
        "source_type": source_type,
        "download_records_added": dl_added,
        "upload_records_added": ul_added,
    }


def main():
    parser = argparse.ArgumentParser(description="Push downloaded books to web app with double duplicate check.")
    parser.add_argument("--count", type=int, default=None, help="Number of ready books to push")
    parser.add_argument("--price", type=float, default=None, help="Optional fixed price override")
    args = parser.parse_args()

    res = push_downloaded_books(count=args.count, fixed_price=args.price)
    print(json.dumps(res, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
