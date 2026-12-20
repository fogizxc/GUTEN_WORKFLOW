#!/usr/bin/env python3
"""
Decoupled Workflow Orchestrator:
  - run_download_from_csv(csv_path): checks download_history and downloads ONLY new books.
  - get_push_inventory(): counts ready books in downloads/ not yet in upload_history.
  - run_push(count, fixed_price): double-checks upload_history, pushes books with pricing,
    logs permanently in upload_history, and deletes only verified-uploaded local folders.
"""

import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv

from publisher import (
    DEFAULT_DB,
    DEFAULT_DOWNLOADS,
    init_history_db,
    push_downloaded_books,
    scan_downloaded_books,
)

DB_PATH = DEFAULT_DB
DOWNLOADS_DIR = DEFAULT_DOWNLOADS


def count_csv_rows(csv_path: Path) -> int:
    if not csv_path.exists():
        return 0
    total = 0
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            if any((v or "").strip() for v in r.values()):
                total += 1
    return total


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
    return {
        "environment": env,
        "webapp_api_url": os.getenv("WEBAPP_API_URL", "(not set)"),
        "total_downloaded": downloaded,
        "download_not_found": dl_not_found,
        "total_uploaded": uploaded,
        "upload_failed": upload_failed,
        "ready_to_push": inv["ready_count"],
        "free_disk_gb": round(free_gb, 2),
    }


def run_download_from_csv(csv_path: Path, limit: int = 10_000) -> dict:
    """Downloads books from a user-supplied CSV, skipping anything already in download_history."""
    if not csv_path.exists():
        raise FileNotFoundError(f"CSV file not found: {csv_path}")

    load_dotenv(override=True)
    fetch_mode = os.getenv("FETCH_MODE", "rsync").strip().lower()
    web_enrich = os.getenv("WEB_ENRICH", "true").strip().lower() == "true"

    csv_rows = count_csv_rows(csv_path)

    conn = init_history_db(DB_PATH)
    dl_before = conn.execute(
        "SELECT COUNT(*) FROM download_history WHERE status = 'downloaded'"
    ).fetchone()[0]
    conn.close()

    cmd = [
        sys.executable,
        "fetcher.py",
        "--csv", str(csv_path),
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

    newly_downloaded = max(0, dl_after - dl_before)

    # Extract summary counts reported by fetcher.py
    def _extract(pattern: str) -> int:
        m = re.search(pattern, stdout)
        return int(m.group(1)) if m else 0

    resolved_ids = _extract(r"Resolved unique IDs:\s*(\d+)")
    unmatched = _extract(r"unmatched rows kept in CSV:\s*(\d+)")
    skipped_history = _extract(r"Already in history\s*:\s*(\d+)")
    unavailable = _extract(r"Unavailable(?:/Failed)?:\s*(\d+)")

    inv = get_push_inventory()
    free_gb = round(shutil.disk_usage(Path(".")).free / (1024 ** 3), 2)

    return {
        "csv_name": csv_path.name,
        "csv_rows": csv_rows,
        "resolved_ids": resolved_ids,
        "unmatched": unmatched,
        "skipped_download_history": skipped_history,
        "newly_downloaded": newly_downloaded,
        "unavailable": unavailable,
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

    args = parser.parse_args()
    if args.action == "download":
        print(json.dumps(run_download_from_csv(args.csv, limit=args.limit), indent=2, ensure_ascii=False))
    elif args.action == "push":
        print(json.dumps(run_push(count=args.count, fixed_price=args.price), indent=2, ensure_ascii=False))
    else:
        print(json.dumps(get_system_status(), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
