#!/usr/bin/env python3
"""
End-to-End Orchestrator:
  1. Ensures books.csv has enough pending books (auto-tops up via make_csv.py).
  2. Runs fetcher.py to download & package books (EPUB + cover + metadata + bio).
  3. Runs publisher.py to attach pricing and push books to your web app API.
  4. Tracks both download and upload history in state/history.db.
"""

import argparse
import csv
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv

from make_csv import append_books_to_csv
from publisher import init_upload_db, upload_pending_books

BOOKS_CSV = Path("books.csv")
DB_PATH = Path("state/history.db")


def count_csv_rows(csv_path: Path = BOOKS_CSV, niche: str | None = None) -> int:
    if not csv_path.exists():
        return 0
    total = 0
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            if not (r.get("id") or r.get("title")):
                continue
            if niche and (r.get("niche") or "").strip().lower() != niche.lower():
                continue
            total += 1
    return total


def get_system_status() -> dict:
    load_dotenv(override=True)
    env = os.getenv("APP_ENV", "mock").strip().lower()
    conn = init_upload_db(DB_PATH)

    downloaded = conn.execute(
        "SELECT COUNT(*) FROM download_history WHERE status = 'downloaded'"
    ).fetchone()[0]
    uploaded = conn.execute(
        "SELECT COUNT(*) FROM upload_history WHERE environment = ? AND status = 'uploaded'",
        (env,),
    ).fetchone()[0]
    upload_failed = conn.execute(
        "SELECT COUNT(*) FROM upload_history WHERE environment = ? AND status = 'failed'",
        (env,),
    ).fetchone()[0]
    pending_upload = conn.execute(
        """
        SELECT COUNT(*)
        FROM download_history d
        LEFT JOIN upload_history u
            ON u.book_id = d.book_id AND u.environment = ?
        WHERE d.status = 'downloaded' AND (u.status IS NULL OR u.status != 'uploaded')
        """,
        (env,),
    ).fetchone()[0]
    conn.close()

    free_gb = shutil.disk_usage(Path(".")).free / (1024 ** 3)
    return {
        "environment": env,
        "webapp_api_url": os.getenv("WEBAPP_API_URL", "(not set)"),
        "queued_in_csv": count_csv_rows(BOOKS_CSV),
        "total_downloaded": downloaded,
        "total_uploaded": uploaded,
        "pending_upload": pending_upload,
        "upload_failed": upload_failed,
        "free_disk_gb": round(free_gb, 2),
    }


def run_end_to_end(
    count: int,
    niche: str | None = None,
    fixed_price: float | None = None,
    auto_topup: bool = True,
) -> dict:
    if not (1 <= count <= 10_000):
        raise ValueError("Book count must be between 1 and 10,000.")

    load_dotenv(override=True)
    fetch_mode = os.getenv("FETCH_MODE", "rsync").strip().lower()
    web_enrich = os.getenv("WEB_ENRICH", "true").strip().lower() == "true"

    # Step 1: Ensure books.csv has enough queued books
    queued_before = count_csv_rows(BOOKS_CSV, niche=niche)
    topped_up = 0
    if auto_topup and queued_before < count:
        needed = count - queued_before
        topped_up = append_books_to_csv(total=needed, out_csv=BOOKS_CSV, niche=niche)

    # Snapshot downloaded count before fetch
    conn = init_upload_db(DB_PATH)
    dl_before = conn.execute(
        "SELECT COUNT(*) FROM download_history WHERE status = 'downloaded'"
    ).fetchone()[0]
    conn.close()

    # Step 2: Run fetcher.py for exact requested count
    cmd = [
        sys.executable,
        "fetcher.py",
        "--csv", str(BOOKS_CSV),
        "--limit", str(count),
        "--mode", fetch_mode,
    ]
    if not web_enrich:
        cmd.append("--no-web-enrich")

    proc = subprocess.run(cmd, capture_output=True, text=True)

    conn = init_upload_db(DB_PATH)
    dl_after = conn.execute(
        "SELECT COUNT(*) FROM download_history WHERE status = 'downloaded'"
    ).fetchone()[0]
    conn.close()
    newly_downloaded = max(0, dl_after - dl_before)

    # Step 3: Price & upload newly downloaded (plus any pending) books to web app
    upload_result = upload_pending_books(
        db_path=DB_PATH,
        fixed_price=fixed_price,
        limit=count,
    )

    free_gb = round(shutil.disk_usage(Path(".")).free / (1024 ** 3), 2)
    return {
        "requested": count,
        "niche": niche or "mixed",
        "auto_topped_up_csv": topped_up,
        "fetcher_exit_code": proc.returncode,
        "newly_downloaded": newly_downloaded,
        "upload": upload_result,
        "remaining_in_csv": count_csv_rows(BOOKS_CSV),
        "free_disk_gb": free_gb,
        "fetcher_tail": "\n".join(proc.stdout.splitlines()[-8:]),
    }


def main():
    parser = argparse.ArgumentParser(description="Run the full download -> price -> upload pipeline.")
    parser.add_argument("--count", type=int, required=True, help="Number of books (1-10000)")
    parser.add_argument("--niche", default=None, help="Optional single niche (e.g. horror_gothic)")
    parser.add_argument("--price", type=float, default=None, help="Optional fixed price override")
    args = parser.parse_args()

    result = run_end_to_end(count=args.count, niche=args.niche, fixed_price=args.price)
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
