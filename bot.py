#!/usr/bin/env python3
"""
Interactive Two-Step Telegram Controller for GUTEN_WORKFLOW.

Commands:
  /run               (or: run)    -> asks for CSV, checks BOTH download_history & upload_history, downloads new books
  /push              (or: push)   -> shows available range (1 to N), double-checks upload_history, uploads & cleans folders
  /download_history  [export|search <q>|count] -> permanent download history (never deleted)
  /upload_history    [export [all]|search <q>|count] -> permanent upload history (never deleted)
  /backup                         -> sends both history CSVs + history_backup.db to Telegram for cloud safekeeping
  /restore_history                -> upload a backup .csv or .db file to safely merge missing history rows
  /status                         -> overview of both histories, ready books, backup state & disk space
  /cancel                         -> cancel current prompt
"""

import asyncio
import logging
import os
import re
import tempfile
from pathlib import Path

from dotenv import load_dotenv
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from pipeline import (
    get_push_inventory,
    get_system_status,
    run_download_from_csv,
    run_push,
)
from publisher import (
    export_history_table_csv,
    get_download_history_report,
    get_upload_history_report,
    restore_history_from_file,
    search_history,
    sync_history_backups,
)

load_dotenv()

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

JOB_LOCK = asyncio.Lock()


def allowed_user_ids() -> set[int]:
    raw = os.getenv("TELEGRAM_ALLOWED_USERS", "")
    return {int(x.strip()) for x in raw.split(",") if x.strip().isdigit()}


async def check_auth(update: Update) -> bool:
    uid = update.effective_user.id if update.effective_user else None
    allowed = allowed_user_ids()
    if not allowed:
        await update.message.reply_text(
            f"⚠️ TELEGRAM_ALLOWED_USERS is empty in .env.\n"
            f"Your Telegram User ID is: {uid}\n"
            f"Add TELEGRAM_ALLOWED_USERS={uid} to .env and restart bot.py."
        )
        return False
    if uid not in allowed:
        logger.warning("Unauthorized access attempt from user_id=%s", uid)
        await update.message.reply_text("⛔ Unauthorized.")
        return False
    return True


def format_download_report(res: dict) -> str:
    header = "✅ Download Complete" if res["fetcher_exit_code"] == 0 else "⚠️ Download Finished with Error"
    total_skipped = (
        res["skipped_download_only"]
        + res["skipped_upload_only"]
        + res["skipped_both_histories"]
        + res["skipped_csv_duplicates"]
    )
    lines = [
        header,
        f"• CSV File: {res['csv_name']} ({res['csv_rows']} row(s))",
        f"• Skipped (already in download history): {res['skipped_download_only']}",
        f"• Skipped (already in upload history [{res['environment']}]): {res['skipped_upload_only']}",
        f"• Skipped (in BOTH histories): {res['skipped_both_histories']}",
    ]
    if res.get("skipped_csv_duplicates"):
        lines.append(f"• Skipped (duplicate rows inside CSV): {res['skipped_csv_duplicates']}")
    lines.extend([
        f"• Total Blocked Duplicates: {total_skipped}",
        f"• Newly Downloaded: {res['newly_downloaded']}",
        f"• Unavailable / Not Found: {res['unavailable']}",
    ])
    if res.get("unmatched"):
        lines.append(f"• Unmatched CSV rows: {res['unmatched']}")
    lines.extend([
        f"• Ready in downloads/ to push: {res['ready_to_push']}",
        f"• Local History Backups: auto-synced",
        f"• Free Disk: {res['free_disk_gb']} GB",
    ])

    if res.get("fetcher_exit_code", 0) != 0 and res.get("fetcher_error"):
        lines.append(f"\n⚠️ Fetcher error:\n{res['fetcher_error']}")

    if res["ready_to_push"] > 0:
        lines.append("\nSend /push whenever you are ready to upload them to your website.")
    return "\n".join(lines)


def format_push_report(res: dict) -> str:
    if res["failed"] and res["uploaded"]:
        heading = "⚠️ Push Partially Complete"
    elif res["failed"]:
        heading = "❌ Push Failed"
    else:
        heading = "✅ Push Complete"

    lines = [
        heading,
        f"• Environment: {res['environment']}",
        f"• Requested to push: {res['requested']}",
        f"• Uploaded to Web App: {res['uploaded']}",
        f"• Skipped (duplicate in upload history): {res['skipped_duplicates']}",
        f"• Failed: {res['failed']}",
        f"• Verified & Deleted Local Folders: {res['cleaned_folders']}",
        f"• Remaining Ready in downloads/: {res['remaining_ready']}",
        f"• Permanent History & Backups: saved & auto-synced",
        f"• Free Disk: {res['free_disk_gb']} GB",
    ]

    if res["items"]:
        lines.append("\n📚 Uploaded Books:")
        for item in res["items"][:10]:
            rid = f" -> ID:{item['remote_book_id']}" if item.get("remote_book_id") else ""
            lines.append(f"  - [{item['book_id']}] {item['title']} ({item['niche']}) — {item['price']}{rid}")
        if len(res["items"]) > 10:
            lines.append(f"  ...and {len(res['items']) - 10} more.")

    if res["errors"]:
        lines.append("\n⚠️ Errors (first 3):")
        for err in res["errors"][:3]:
            lines.append(f"  - {err}")

    return "\n".join(lines)


# --- Command Handlers ---

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return
    context.user_data.clear()
    await update.message.reply_text(
        "📚 GUTEN_WORKFLOW Bot Ready\n\n"
        "Two-step workflow:\n"
        "1. /run (or 'run') — asks for your CSV file, checks BOTH download history & upload history, and downloads only new books.\n"
        "2. /push (or 'push') — shows ready books (1 to N), double-checks upload history, pushes with ₹49/₹59 pricing, and removes only verified-uploaded local folders.\n\n"
        "Permanent History & Safety Options (Day 1 to last — deletion blocked):\n"
        "• /download_history — summary (options: export, search <word/id>, count)\n"
        "• /upload_history — summary (options: export, export all, search <word/id>, count)\n"
        "• /backup — sends both history CSVs + history_backup.db to Telegram\n"
        "• /restore_history — upload a backup .csv or .db to merge missing records safely\n"
        "• /push_status — confirms recent upload results from permanent history\n"
        "• /status — full status dashboard\n"
        "• /cancel — cancel current step"
    )


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return
    context.user_data.clear()
    await update.message.reply_text("❎ Cancelled. Send /run, /push, or /status.")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return
    st = get_system_status()
    backup_state = "synced (state/backups/)" if st["backup_ready"] else "run /backup to create"
    await update.message.reply_text(
        "📊 Pipeline Status\n"
        f"• Env: {st['environment']}\n"
        f"• Web App API: {st['webapp_api_url']}\n"
        f"• Download History (permanent): {st['total_downloaded']} downloaded ({st['download_not_found']} not found)\n"
        f"• Upload History ({st['environment']}, permanent): {st['total_uploaded']} uploaded ({st['upload_failed']} failed)\n"
        f"• Ready in downloads/ to push: {st['ready_to_push']}\n"
        f"• Safety Backups: {backup_state}\n"
        f"• Free Disk: {st['free_disk_gb']} GB"
    )


async def cmd_push_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return
    try:
        st = await asyncio.to_thread(get_system_status)
    except Exception:
        logger.exception("Push status lookup failed")
        await update.message.reply_text(
            "⚠️ I couldn't read the local upload history. Please try /push_status again."
        )
        return

    if st["total_uploaded"] == 0 and st["upload_failed"] == 0:
        lines = [
            f"ℹ️ No push attempts are recorded for '{st['environment']}' yet.",
            "I can't confirm a store upload without a successful entry in upload history.",
        ]
    elif st["upload_failed"] and st["total_uploaded"]:
        lines = [f"⚠️ Push status for '{st['environment']}': some uploads failed."]
    elif st["upload_failed"]:
        lines = [f"❌ Push status for '{st['environment']}': no successful uploads; failures recorded."]
    else:
        lines = [f"✅ Push status for '{st['environment']}': uploads are recorded as successful."]

    lines.extend([
        f"• Uploaded: {st['total_uploaded']}",
        f"• Failed: {st['upload_failed']}",
        f"• Still ready to push: {st['ready_to_push']}",
    ])
    if st["upload_failed"]:
        lines.append("Check /upload_history before retrying failed books.")
    if st["ready_to_push"]:
        lines.append("To upload: send /push, then reply with a number or 'all'.")
    await update.message.reply_text("\n".join(lines))


async def cmd_run(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return
    if JOB_LOCK.locked():
        await update.message.reply_text("⏳ Another download or push job is already running. Please wait.")
        return

    context.user_data.clear()
    context.user_data["state"] = "awaiting_csv"
    await update.message.reply_text(
        "📥 Send your .csv file now containing the books you want to download.\n\n"
        "Required headers: id,title,author,niche (provide either id or title).\n"
        "Safety check: every row will be checked against BOTH download history AND upload history before downloading.\n"
        "Send /cancel to abort."
    )


async def cmd_push(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return
    if JOB_LOCK.locked():
        await update.message.reply_text("⏳ Another download or push job is already running. Please wait.")
        return

    inv = await asyncio.to_thread(get_push_inventory)
    ready_count = inv["ready_count"]

    if ready_count == 0:
        context.user_data.clear()
        extra = ""
        if inv["already_uploaded_on_disk"] > 0:
            extra = f"\n({inv['already_uploaded_on_disk']} folder(s) on disk are already in upload history.)"
        await update.message.reply_text(
            f"📭 No new downloaded books ready to push for env '{inv['environment']}'.{extra}\n"
            "Send /run and upload a CSV file first."
        )
        return

    context.user_data.clear()
    context.user_data["state"] = "awaiting_push_count"
    context.user_data["max_push"] = ready_count

    niche_lines = "\n".join(f"  • {niche}: {cnt}" for niche, cnt in inv["by_niche"][:10])
    await update.message.reply_text(
        f"📤 Ready to push ({inv['environment']})\n"
        f"You have {ready_count} book(s) in downloads/ waiting to be uploaded:\n"
        f"{niche_lines}\n\n"
        f"How many books do you want to push?\n"
        f"Reply with a number between 1 and {ready_count} (or send 'all' to push all {ready_count}).\n"
        f"Optional fixed price: reply like '5 59' to set ₹59 (otherwise auto ₹49/₹59).\n"
        "Send /cancel to abort."
    )


async def cmd_download_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return
    args = context.args or []
    sub = args[0].lower() if args else ""

    if sub in ("export", "csv", "all"):
        with tempfile.TemporaryDirectory(prefix="dl_hist_") as tmp:
            out_csv = Path(tmp) / "download_history.csv"
            rows = await asyncio.to_thread(export_history_table_csv, "download_history", out_csv)
            if rows == 0:
                await update.message.reply_text("📥 Download history is empty (0 records).")
                return
            with out_csv.open("rb") as fh:
                await update.message.reply_document(
                    document=fh,
                    filename="download_history.csv",
                    caption=f"📥 Full permanent download history from Day 1 ({rows} record(s))",
                )
        return

    if sub == "search":
        query = " ".join(args[1:]).strip()
        if not query:
            await update.message.reply_text("Usage: /download_history search <book_id or title or niche>")
            return
        hits = await asyncio.to_thread(search_history, "download_history", query)
        if not hits:
            await update.message.reply_text(f"🔍 No matches in download history for '{query}'.")
            return
        lines = [f"🔍 Download History matches for '{query}' (showing up to {len(hits)}):"]
        for bid, title, author, niche, status, ts in hits:
            lines.append(f"  - [{bid}] {title} ({niche}) — {status} [{ts[:10]}]")
        await update.message.reply_text("\n".join(lines))
        return

    rep = await asyncio.to_thread(get_download_history_report)
    if sub == "count":
        await update.message.reply_text(
            f"📥 Permanent Download Count: {rep['downloaded']} downloaded "
            f"({rep['total_mb']} MB) | {rep['not_found']} not found | {rep['failed']} failed"
        )
        return

    lines = [
        "📥 Download History (Permanent — Day 1 to Present)",
        f"• Downloaded: {rep['downloaded']} ({rep['total_mb']} MB)",
        f"• Not Found: {rep['not_found']} | Failed: {rep['failed']}",
    ]
    if rep["by_niche"]:
        lines.append("\nBy Niche:")
        for niche, cnt in rep["by_niche"][:10]:
            lines.append(f"  • {niche}: {cnt}")
    if rep["recent"]:
        lines.append("\nLatest 10 Downloaded:")
        for bid, title, niche, src_csv, ts in rep["recent"]:
            lines.append(f"  - [{bid}] {title} ({niche}) [{ts[:10]}]")
    lines.append(
        "\nOptions:\n"
        "• /download_history export — full CSV from Day 1\n"
        "• /download_history search <id or title> — check any book\n"
        "• /download_history count — quick totals"
    )
    await update.message.reply_text("\n".join(lines))


async def cmd_upload_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return
    args = context.args or []
    sub = args[0].lower() if args else ""

    if sub in ("export", "csv"):
        all_envs = len(args) > 1 and args[1].lower() == "all"
        with tempfile.TemporaryDirectory(prefix="up_hist_") as tmp:
            fname = "upload_history_all_envs.csv" if all_envs else "upload_history.csv"
            out_csv = Path(tmp) / fname
            rows = await asyncio.to_thread(
                export_history_table_csv,
                "upload_history",
                out_csv,
                all_envs=all_envs,
            )
            if rows == 0:
                await update.message.reply_text("📤 Upload history is empty (0 records).")
                return
            with out_csv.open("rb") as fh:
                await update.message.reply_document(
                    document=fh,
                    filename=fname,
                    caption=f"📤 Full permanent upload history from Day 1 ({rows} record(s))",
                )
        return

    if sub == "search":
        query = " ".join(args[1:]).strip()
        if not query:
            await update.message.reply_text("Usage: /upload_history search <book_id or title or niche>")
            return
        hits = await asyncio.to_thread(search_history, "upload_history", query)
        if not hits:
            await update.message.reply_text(f"🔍 No matches in upload history for '{query}'.")
            return
        lines = [f"🔍 Upload History matches for '{query}' (showing up to {len(hits)}):"]
        for bid, title, niche, price, currency, rid, status, ts in hits:
            p_str = f"{int(price)}" if price and float(price).is_integer() else f"{price}"
            rid_part = f" -> {rid}" if rid else ""
            lines.append(f"  - [{bid}] {title} ({niche}) — {currency} {p_str}{rid_part} ({status}) [{ts[:10]}]")
        await update.message.reply_text("\n".join(lines))
        return

    rep = await asyncio.to_thread(get_upload_history_report)
    if sub == "count":
        await update.message.reply_text(
            f"📤 Permanent Upload Count ({rep['environment']}): {rep['uploaded']} uploaded "
            f"| {rep['failed']} failed | All environments total: {rep['all_envs_uploaded']}"
        )
        return

    lines = [
        f"📤 Upload History (Permanent — Day 1 to Present | env: {rep['environment']})",
        f"• Uploaded ({rep['environment']}): {rep['uploaded']} | Failed: {rep['failed']}",
        f"• All Environments Total Uploaded: {rep['all_envs_uploaded']}",
    ]
    if rep["by_niche"]:
        lines.append("\nBy Niche:")
        for niche, cnt in rep["by_niche"][:10]:
            lines.append(f"  • {niche}: {cnt}")
    if rep["recent"]:
        lines.append("\nLatest 10 Uploaded:")
        for bid, title, niche, price, currency, rid, ts in rep["recent"]:
            p_str = f"{int(price)}" if price and float(price).is_integer() else f"{price}"
            rid_part = f" -> {rid}" if rid else ""
            lines.append(f"  - [{bid}] {title} ({niche}) — {currency} {p_str}{rid_part} [{ts[:10]}]")
    lines.append(
        "\nOptions:\n"
        "• /upload_history export — full CSV from Day 1 (or 'export all')\n"
        "• /upload_history search <id or title> — check any book\n"
        "• /upload_history count — quick totals"
    )
    await update.message.reply_text("\n".join(lines))


async def cmd_backup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return
    res = await asyncio.to_thread(sync_history_backups)
    await update.message.reply_text(
        "🛡️ Creating cloud safety backup of BOTH permanent histories...\n"
        f"• Download history rows: {res['download_rows']}\n"
        f"• Upload history rows (all envs): {res['upload_rows']}\n"
        "Sending all 3 backup files here so Telegram keeps an off-device copy:"
    )
    for path_key, label in (
        ("download_csv", f"📥 Permanent Download History ({res['download_rows']} rows)"),
        ("upload_csv", f"📤 Permanent Upload History ({res['upload_rows']} rows)"),
        ("db_backup", "🗄️ Full SQLite History Database Backup"),
    ):
        p: Path = res[path_key]
        if p.exists():
            with p.open("rb") as fh:
                await update.message.reply_document(document=fh, filename=p.name, caption=label)


async def cmd_restore_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return
    if JOB_LOCK.locked():
        await update.message.reply_text("⏳ Another job is running. Wait until it finishes before restoring.")
        return
    context.user_data.clear()
    context.user_data["state"] = "awaiting_restore"
    await update.message.reply_text(
        "♻️ Send a previously exported history backup file now:\n"
        "• history_backup.db (restores BOTH download & upload histories), OR\n"
        "• download_history.csv / download_history_backup.csv, OR\n"
        "• upload_history.csv / upload_history_backup.csv\n\n"
        "Safe merge mode: only missing records are added; existing history is NEVER overwritten or deleted.\n"
        "Send /cancel to abort."
    )


# --- Document & Text Handlers ---

async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return

    state = context.user_data.get("state")
    doc = update.message.document
    filename = (doc.file_name or "file").strip()

    if state == "awaiting_restore":
        if not filename.lower().endswith((".csv", ".db")):
            await update.message.reply_text("⚠️ Send a .csv or .db history backup file (or /cancel).")
            return
        if JOB_LOCK.locked():
            await update.message.reply_text("⏳ Another job is running. Please wait.")
            return
        context.user_data.clear()
        async with JOB_LOCK:
            try:
                with tempfile.TemporaryDirectory(prefix="tg_restore_") as tmp:
                    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename)
                    local_file = Path(tmp) / safe_name
                    tg_file = await doc.get_file()
                    await tg_file.download_to_drive(custom_path=str(local_file))
                    res = await asyncio.to_thread(restore_history_from_file, local_file)
                await update.message.reply_text(
                    "✅ History Safely Restored (Merge-Only)\n"
                    f"• Source: {res['source_type']}\n"
                    f"• Download history rows added: {res['download_records_added']}\n"
                    f"• Upload history rows added: {res['upload_records_added']}\n"
                    "• Existing records untouched & local backups refreshed."
                )
            except Exception as e:
                logger.exception("Restore failed")
                await update.message.reply_text(f"❌ Restore failed: {e}")
        return

    if state != "awaiting_csv":
        await update.message.reply_text(
            "Send /run first to upload a download CSV, or /restore_history to restore a history backup."
        )
        return

    if not filename.lower().endswith(".csv"):
        await update.message.reply_text("⚠️ Please send a valid .csv file (or send /cancel).")
        return

    if JOB_LOCK.locked():
        await update.message.reply_text("⏳ Another job is already running. Please wait and try again.")
        return

    context.user_data.clear()

    async with JOB_LOCK:
        await update.message.reply_text(
            f"🚀 Received '{filename}'.\n"
            "Checking BOTH download history AND upload history, then scraping only new books..."
        )
        try:
            with tempfile.TemporaryDirectory(prefix="tg_csv_") as tmp:
                safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename)
                local_csv = Path(tmp) / safe_name
                tg_file = await doc.get_file()
                await tg_file.download_to_drive(custom_path=str(local_csv))
                res = await asyncio.to_thread(run_download_from_csv, local_csv)
            await update.message.reply_text(format_download_report(res))
        except Exception as e:
            logger.exception("Download job failed")
            await update.message.reply_text(f"❌ Download failed: {e}")


async def handle_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return

    text = (update.message.text or "").strip()
    lower = text.lower()

    if lower == "run":
        await cmd_run(update, context)
        return
    if lower == "push":
        await cmd_push(update, context)
        return
    if lower == "backup":
        await cmd_backup(update, context)
        return
    if lower in ("cancel", "stop"):
        await cmd_cancel(update, context)
        return

    words = set(re.findall(r"[a-z0-9]+", lower))
    if words.intersection({"push", "pushed", "pushing", "upload", "uploaded", "uploading"}) and words.intersection(
        {"status", "work", "working", "success", "successful", "done", "result", "results", "store", "website"}
    ):
        await cmd_push_status(update, context)
        return

    state = context.user_data.get("state")

    if state == "awaiting_csv":
        await update.message.reply_text(
            "📎 Waiting for your .csv file attachment. Upload your CSV document here, or send /cancel."
        )
        return

    if state == "awaiting_restore":
        await update.message.reply_text(
            "📎 Waiting for a .csv or .db backup file to merge-restore. Upload it here, or send /cancel."
        )
        return

    if state == "awaiting_push_count":
        max_push = int(context.user_data.get("max_push", 0))
        parts = lower.split()
        if not parts:
            await update.message.reply_text(f"Reply with a number between 1 and {max_push} (or 'all').")
            return

        fixed_price = None
        if parts[0] == "all":
            count = max_push
        elif parts[0].isdigit():
            count = int(parts[0])
        else:
            await update.message.reply_text(
                f"⚠️ Please reply with a number between 1 and {max_push}, 'all', or /cancel."
            )
            return

        if len(parts) >= 2 and re.fullmatch(r"\d+(\.\d+)?", parts[1]):
            fixed_price = float(parts[1])

        if not (1 <= count <= max_push):
            await update.message.reply_text(
                f"⚠️ Out of range. You have {max_push} ready book(s). Enter a number from 1 to {max_push}."
            )
            return

        if JOB_LOCK.locked():
            await update.message.reply_text("⏳ Another job is already running. Please wait.")
            return

        context.user_data.clear()

        async with JOB_LOCK:
            price_note = f" at ₹{fixed_price:g}" if fixed_price else " with auto ₹49/₹59 pricing"
            await update.message.reply_text(
                f"🚀 Pushing {count} book(s){price_note}...\n"
                "Double-checking upload history for duplicates, uploading to web app, "
                "cleaning verified-uploaded local folders, and syncing backups."
            )
            try:
                res = await asyncio.to_thread(run_push, count=count, fixed_price=fixed_price)
                await update.message.reply_text(format_push_report(res))
            except Exception as e:
                logger.exception("Push job failed")
                await update.message.reply_text(f"❌ Push failed: {e}")
        return

    await update.message.reply_text(
        "I didn't recognize that message. Use /run to download, /push to upload, or /push_status "
        "to check recorded uploads. Other options: /download_history, /upload_history, /backup, /restore_history, /status."
    )


def main():
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or token == "paste_your_bot_token_here":
        raise SystemExit("Set TELEGRAM_BOT_TOKEN in .env before running bot.py.")

    app = ApplicationBuilder().token(token).build()
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("run", cmd_run))
    app.add_handler(CommandHandler("push", cmd_push))
    app.add_handler(CommandHandler(["push_status", "upload_status"], cmd_push_status))
    app.add_handler(CommandHandler(["download_history", "dlhistory"], cmd_download_history))
    app.add_handler(CommandHandler(["upload_history", "uphistory"], cmd_upload_history))
    app.add_handler(CommandHandler("backup", cmd_backup))
    app.add_handler(CommandHandler("restore_history", cmd_restore_history))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_message))

    logger.info("Telegram bot polling started...")
    app.run_polling()


if __name__ == "__main__":
    main()
