#!/usr/bin/env python3
"""
Decoupled Workflow Orchestrator with Dual-History Safety Filtering:
  - run_download_from_csv(csv_path): filters CSV against BOTH download_history AND
    upload_history before calling fetcher.py so pre-downloaded or pre-uploaded books
    are never downloaded again. Refreshes local history backups after every run.
  - get_push_inventory(): counts ready books in downloads/ not yet in upload_history.
  - run_push(count, fixed_price): double-checks upload_history, pushes with pricing,
    permanently logs uploads, deletes only verified-uploaded local folders, and refreshes backups.
"""

import argparse
import csv
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from dotenv import load_dotenv

from publisher import (
    DEFAULT_BACKUP_DIR,
    DEFAULT_DB,
    DEFAULT_DOWNLOADS,
    init_history_db,
    push_downloaded_books,
    scan_downloaded_books,
    sync_history_backups,
)

DB_PATH = DEFAULT_DB
DOWNLOADS_DIR = DEFAULT_DOWNLOADS
BACKUP_DIR = DEFAULT_BACKUP_DIR
CATALOG_PATH = Path("state/pg_catalog.csv.gz")


def _norm_text(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _load_catalog_title_map(catalog_path: Path = CATALOG_PATH) -> dict[str, str]:
    """Maps normalized Project Gutenberg title -> book_id when local catalog is available."""
    mapping: dict[str, str] = {}
    if not catalog_path.exists():
        return mapping
    try:
        with gzip.open(catalog_path, "rt", encoding="utf-8", errors="ignore", newline="") as f:
            for row in csv.DictReader(f):
                bid = (row.get("Text#") or "").strip()
                title = (row.get("Title") or "").strip()
                if bid.isdigit() and title:
                    norm = _norm_text(title.splitlines()[0])
                    if norm and norm not in mapping:
                        mapping[norm] = bid
    except Exception:
        pass
    return mapping


def filter_csv_against_both_histories(
    csv_path: Path,
    out_csv: Path,
    db_path: Path = DB_PATH,
    environment: str | None = None,
    catalog_path: Path = CATALOG_PATH,
) -> dict:
    """
    Pre-filters an uploaded CSV against BOTH:
      1. download_history (status='downloaded')
      2. upload_history   (status='uploaded' for active APP_ENV)
    Also deduplicates repeated rows inside the CSV itself.
    """
    load_dotenv(override=True)
    env = (environment or os.getenv("APP_ENV", "mock")).strip().lower()

    conn = init_history_db(db_path)
    dl_rows = conn.execute(
        "SELECT book_id, title FROM download_history WHERE status = 'downloaded'"
    ).fetchall()
    ul_rows = conn.execute(
        "SELECT book_id, title FROM upload_history WHERE environment = ? AND status = 'uploaded'",
        (env,),
    ).fetchall()
    conn.close()

    dl_ids = {str(r[0]).strip() for r in dl_rows if r[0]}
    dl_titles = {_norm_text(r[1]) for r in dl_rows if r[1]}

    ul_ids = {str(r[0]).strip() for r in ul_rows if r[0]}
    ul_titles = {_norm_text(r[1]) for r in ul_rows if r[1]}

    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        raw_fieldnames = list(reader.fieldnames or [])
        rows = [r for r in reader if any((v or "").strip() for v in r.values())]

    # Map lowercase header names to actual header names
    hdr = {h.strip().lower(): h for h in raw_fieldnames if h}
    id_col = hdr.get("id") or hdr.get("book_id") or hdr.get("gutenberg_id")
    title_col = hdr.get("title") or hdr.get("book_title")

    # Only load catalog map if at least one row lacks an explicit numeric ID
    needs_catalog = any(
        not ((r.get(id_col) or "").strip().isdigit() if id_col else False)
        for r in rows
    )
    catalog_map = _load_catalog_title_map(catalog_path) if needs_catalog else {}

    stats = {
        "environment": env,
        "total_rows": len(rows),
        "skipped_download_only": 0,
        "skipped_upload_only": 0,
        "skipped_both_histories": 0,
        "skipped_csv_duplicates": 0,
        "kept_rows": 0,
    }

    kept: list[dict] = []
    seen_keys: set[str] = set()

    for r in rows:
        raw_id = (r.get(id_col) or "").strip() if id_col else ""
        raw_title = (r.get(title_col) or "").strip() if title_col else ""
        norm_title = _norm_text(raw_title)

        bid = raw_id if raw_id.isdigit() else ""
        if not bid and norm_title and norm_title in catalog_map:
            bid = catalog_map[norm_title]

        dedup_key = f"id:{bid}" if bid else f"title:{norm_title}"
        if dedup_key in ("id:", "title:"):
            continue
        if dedup_key in seen_keys:
            stats["skipped_csv_duplicates"] += 1
            continue
        seen_keys.add(dedup_key)

        if bid:
            in_dl = bid in dl_ids
            in_ul = bid in ul_ids
        else:
            in_dl = bool(norm_title and norm_title in dl_titles)
            in_ul = bool(norm_title and norm_title in ul_titles)

        if in_dl and in_ul:
            stats["skipped_both_histories"] += 1
            continue
        if in_dl:
            stats["skipped_download_only"] += 1
            continue
        if in_ul:
            stats["skipped_upload_only"] += 1
            continue

        kept.append(r)

    stats["kept_rows"] = len(kept)

    out_csv.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = raw_fieldnames or ["id", "title", "author", "niche"]
    with out_csv.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(kept)

    return stats


def get_push_inventory() -> dict:
    load_dotenv(override=True)
    env = os.getenv("APP_ENV", "mock").strip().lower()
    ready, already_uploaded = scan_downloaded_books(
        db_path=DB_PATH,
        downloads_dir=DOWNLOADS_DIR,
        environment=env,
    )
    by_niche: dict[str, int] = {}
    for b in ready:
        by_niche[b["niche"]] = by_niche.get(b["niche"], 0) + 1
    return {
        "environment": env,
        "ready_count": len(ready),
        "already_uploaded_on_disk": len(already_uploaded),
        "by_niche": sorted(by_niche.items(), key=lambda x: (-x[1], x[0])),
    }


def get_system_status() -> dict:
    load_dotenv(override=True)
    env = os.getenv("APP_ENV", "mock").strip().lower()
    conn = init_history_db(DB_PATH)

    downloaded = conn.execute(
        "SELECT COUNT(*) FROM download_history WHERE status = 'downloaded'"
    ).fetchone()[0]
    dl_not_found = conn.execute(
        "SELECT COUNT(*) FROM download_history WHERE status = 'not_found'"
    ).fetchone()[0]
    uploaded = conn.execute(
        "SELECT COUNT(*) FROM upload_history WHERE environment = ? AND status = 'uploaded'",
        (env,),
    ).fetchone()[0]
    upload_failed = conn.execute(
        "SELECT COUNT(*) FROM upload_history WHERE environment = ? AND status = 'failed'",
        (env,),
    ).fetchone()[0]
    conn.close()

    inv = get_push_inventory()
    free_gb = shutil.disk_usage(Path(".")).free / (1024 ** 3)
    backup_exists = (BACKUP_DIR / "history_backup.db").exists()
    return {
        "environment": env,
        "webapp_api_url": os.getenv("WEBAPP_API_URL", "(not set)"),
        "total_downloaded": downloaded,
        "download_not_found": dl_not_found,
        "total_uploaded": uploaded,
        "upload_failed": upload_failed,
        "ready_to_push": inv["ready_count"],
        "backup_ready": backup_exists,
        "free_disk_gb": round(free_gb, 2),
    }


def run_download_from_csv(csv_path: Path, limit: int = 10_000) -> dict:
    """Checks CSV against BOTH download_history and upload_history, then downloads only new books."""
    if not csv_path.exists():
        raise FileNotFoundError(f"CSV file not found: {csv_path}")

    load_dotenv(override=True)
    env = os.getenv("APP_ENV", "mock").strip().lower()
    fetch_mode = os.getenv("FETCH_MODE", "rsync").strip().lower()
    web_enrich = os.getenv("WEB_ENRICH", "true").strip().lower() == "true"

    with tempfile.TemporaryDirectory(prefix="filtered_csv_") as tmp:
        filtered_csv = Path(tmp) / f"filtered_{csv_path.name}"
        fstats = filter_csv_against_both_histories(
            csv_path=csv_path,
            out_csv=filtered_csv,
            db_path=DB_PATH,
            environment=env,
        )

        # If every row in the CSV was already downloaded or uploaded, stop immediately
        if fstats["kept_rows"] == 0:
            sync_history_backups(db_path=DB_PATH, backup_dir=BACKUP_DIR)
            inv = get_push_inventory()
            return {
                "csv_name": csv_path.name,
                "environment": env,
                "csv_rows": fstats["total_rows"],
                "skipped_download_only": fstats["skipped_download_only"],
                "skipped_upload_only": fstats["skipped_upload_only"],
                "skipped_both_histories": fstats["skipped_both_histories"],
                "skipped_csv_duplicates": fstats["skipped_csv_duplicates"],
                "newly_downloaded": 0,
                "unavailable": 0,
                "unmatched": 0,
                "ready_to_push": inv["ready_count"],
                "fetcher_exit_code": 0,
                "fetcher_error": "",
                "free_disk_gb": round(shutil.disk_usage(Path(".")).free / (1024 ** 3), 2),
            }

        conn = init_history_db(DB_PATH)
        dl_before = conn.execute(
            "SELECT COUNT(*) FROM download_history WHERE status = 'downloaded'"
        ).fetchone()[0]
        conn.close()

        cmd = [
            sys.executable,
            "fetcher.py",
            "--csv", str(filtered_csv),
            "--limit", str(max(1, min(limit, 10_000))),
            "--mode", fetch_mode,
            "--keep-csv",
        ]
        if not web_enrich:
            cmd.append("--no-web-enrich")

        proc = subprocess.run(cmd, capture_output=True, text=True)
        stdout = proc.stdout or ""
        stderr = (proc.stderr or "").strip()

    conn = init_history_db(DB_PATH)
    dl_after = conn.execute(
        "SELECT COUNT(*) FROM download_history WHERE status = 'downloaded'"
    ).fetchone()[0]
    conn.close()

    # Refresh permanent backup mirrors right after downloading
    sync_history_backups(db_path=DB_PATH, backup_dir=BACKUP_DIR)

    newly_downloaded = max(0, dl_after - dl_before)

    def _extract(pattern: str) -> int:
        m = re.search(pattern, stdout)
        return int(m.group(1)) if m else 0

    unmatched = _extract(r"unmatched rows kept in CSV:\s*(\d+)")
    fetcher_skipped_dl = _extract(r"Already in history\s*:\s*(\d+)")
    unavailable = _extract(r"Unavailable(?:/Failed)?:\s*(\d+)")

    inv = get_push_inventory()
    free_gb = round(shutil.disk_usage(Path(".")).free / (1024 ** 3), 2)

    return {
        "csv_name": csv_path.name,
        "environment": env,
        "csv_rows": fstats["total_rows"],
        "skipped_download_only": fstats["skipped_download_only"] + fetcher_skipped_dl,
        "skipped_upload_only": fstats["skipped_upload_only"],
        "skipped_both_histories": fstats["skipped_both_histories"],
        "skipped_csv_duplicates": fstats["skipped_csv_duplicates"],
        "newly_downloaded": newly_downloaded,
        "unavailable": unavailable,
        "unmatched": unmatched,
        "ready_to_push": inv["ready_count"],
        "fetcher_exit_code": proc.returncode,
        "fetcher_error": stderr[-400:],
        "free_disk_gb": free_gb,
    }


def run_push(count: int, fixed_price: float | None = None) -> dict:
    """Pushes `count` downloaded books to the web app after double-checking upload_history."""
    if count < 1:
        raise ValueError("Push count must be at least 1.")
    res = push_downloaded_books(
        count=count,
        db_path=DB_PATH,
        downloads_dir=DOWNLOADS_DIR,
        fixed_price=fixed_price,
        backup_dir=BACKUP_DIR,
    )
    res["free_disk_gb"] = round(shutil.disk_usage(Path(".")).free / (1024 ** 3), 2)
    return res


def main():
    parser = argparse.ArgumentParser(description="Decoupled Download & Push Pipeline CLI.")
    sub = parser.add_subparsers(dest="action", required=True)

    p_dl = sub.add_parser("download", help="Download new books from a CSV file")
    p_dl.add_argument("--csv", type=Path, required=True)
    p_dl.add_argument("--limit", type=int, default=10_000)

    p_push = sub.add_parser("push", help="Push downloaded books to web app")
    p_push.add_argument("--count", type=int, required=True)
    p_push.add_argument("--price", type=float, default=None)

    sub.add_parser("status", help="Show system status")
    sub.add_parser("backup", help="Refresh local backup mirrors")

    args = parser.parse_args()
    if args.action == "download":
        print(json.dumps(run_download_from_csv(args.csv, limit=args.limit), indent=2, ensure_ascii=False))
    elif args.action == "push":
        print(json.dumps(run_push(count=args.count, fixed_price=args.price), indent=2, ensure_ascii=False))
    elif args.action == "backup":
        res = sync_history_backups(db_path=DB_PATH, backup_dir=BACKUP_DIR)
        print(json.dumps({k: str(v) for k, v in res.items()}, indent=2))
    else:
        print(json.dumps(get_system_status(), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
