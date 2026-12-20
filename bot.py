#!/usr/bin/env python3
"""
Interactive Two-Step Telegram Controller for GUTEN_WORKFLOW.

Commands:
  /run               (or type: run)  -> asks for a CSV file, checks download_history, downloads new books only
  /push              (or type: push) -> shows available range (1 to N) in downloads/, waits for count,
                                        double-checks upload_history, uploads with pricing, deletes uploaded folders
  /download_history  [export]        -> permanent download history (never deleted)
  /upload_history    [export]        -> permanent upload history (never deleted)
  /status                            -> dashboard of both histories, ready-to-push count, and disk space
  /cancel                            -> cancel current prompt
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
)

load_dotenv()

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO,
)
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
    lines = [
        header,
        f"• CSV File: {res['csv_name']} ({res['csv_rows']} row(s))",
        f"• Skipped (already in download history): {res['skipped_download_history']}",
        f"• Newly Downloaded: {res['newly_downloaded']}",
        f"• Unavailable / Not Found: {res['unavailable']}",
    ]
    if res.get("unmatched"):
        lines.append(f"• Unmatched CSV rows: {res['unmatched']}")
    lines.append(f"• Ready in downloads/ to push: {res['ready_to_push']}")
    lines.append(f"• Free Disk: {res['free_disk_gb']} GB")

    if res.get("fetcher_exit_code", 0) != 0 and res.get("fetcher_error"):
        lines.append(f"\n⚠️ Fetcher error:\n{res['fetcher_error']}")

    if res["ready_to_push"] > 0:
        lines.append("\nSend /push whenever you are ready to upload them to your website.")
    return "\n".join(lines)


def format_push_report(res: dict) -> str:
    lines = [
        "✅ Push Complete",
        f"• Environment: {res['environment']}",
        f"• Requested to push: {res['requested']}",
        f"• Uploaded to Web App: {res['uploaded']}",
        f"• Skipped (duplicate in upload history): {res['skipped_duplicates']}",
        f"• Failed: {res['failed']}",
        f"• Verified & Deleted Local Folders: {res['cleaned_folders']}",
        f"• Remaining Ready in downloads/: {res['remaining_ready']}",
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
        "1. /run (or send 'run') — asks for your CSV file, checks download history, and downloads only new books.\n"
        "2. /push (or send 'push') — shows how many books are ready (1 to N), asks how many to push, double-checks upload history, uploads with ₹49/₹59 pricing, and removes uploaded folders.\n\n"
        "Separate permanent history commands (never deleted):\n"
        "• /download_history — view download history (or /download_history export for CSV)\n"
        "• /upload_history — view upload history (or /upload_history export for CSV)\n"
        "• /status — overview of histories, ready books & disk space\n"
        "• /cancel — cancel current step"
    )


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return
    context.user_data.clear()
    await update.message.reply_text("❎ Cancelled. Send /run to download or /push to upload.")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return
    st = get_system_status()
    await update.message.reply_text(
        "📊 Pipeline Status\n"
        f"• Env: {st['environment']}\n"
        f"• Web App API: {st['webapp_api_url']}\n"
        f"• Download History (permanent): {st['total_downloaded']} downloaded ({st['download_not_found']} not found)\n"
        f"• Upload History ({st['environment']}, permanent): {st['total_uploaded']} uploaded ({st['upload_failed']} failed)\n"
        f"• Ready in downloads/ to push: {st['ready_to_push']}\n"
        f"• Free Disk: {st['free_disk_gb']} GB"
    )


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
        "I will check download history first and skip any pre-downloaded books.\n"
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
    args = [a.lower() for a in (context.args or [])]
    if "export" in args or "csv" in args:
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
                    caption=f"📥 Full permanent download history ({rows} record(s))",
                )
        return

    rep = await asyncio.to_thread(get_download_history_report)
    lines = [
        "📥 Download History (Permanent)",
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
    lines.append("\nTip: send /download_history export to receive the full CSV.")
    await update.message.reply_text("\n".join(lines))


async def cmd_upload_history(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return
    args = [a.lower() for a in (context.args or [])]
    if "export" in args or "csv" in args:
        with tempfile.TemporaryDirectory(prefix="up_hist_") as tmp:
            out_csv = Path(tmp) / "upload_history.csv"
            rows = await asyncio.to_thread(export_history_table_csv, "upload_history", out_csv)
            if rows == 0:
                await update.message.reply_text("📤 Upload history is empty (0 records).")
                return
            with out_csv.open("rb") as fh:
                await update.message.reply_document(
                    document=fh,
                    filename="upload_history.csv",
                    caption=f"📤 Full permanent upload history ({rows} record(s))",
                )
        return

    rep = await asyncio.to_thread(get_upload_history_report)
    lines = [
        f"📤 Upload History (Permanent — {rep['environment']})",
        f"• Uploaded: {rep['uploaded']} | Failed: {rep['failed']}",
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
    lines.append("\nTip: send /upload_history export to receive the full CSV.")
    await update.message.reply_text("\n".join(lines))


# --- Document & Text Handlers ---

async def handle_csv_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return

    state = context.user_data.get("state")
    if state != "awaiting_csv":
        await update.message.reply_text("Send /run first, then upload your .csv file to start downloading.")
        return

    doc = update.message.document
    filename = (doc.file_name or "books.csv").strip()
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
            "Checking download history and scraping only new books (not pushing yet)..."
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

    # Allow natural word triggers without slash
    if lower == "run":
        await cmd_run(update, context)
        return
    if lower == "push":
        await cmd_push(update, context)
        return
    if lower in ("cancel", "stop"):
        await cmd_cancel(update, context)
        return

    state = context.user_data.get("state")

    if state == "awaiting_csv":
        await update.message.reply_text(
            "📎 Waiting for a .csv file attachment. Upload your CSV document here, or send /cancel."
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
                "and cleaning verified-uploaded local folders."
            )
            try:
                res = await asyncio.to_thread(run_push, count=count, fixed_price=fixed_price)
                await update.message.reply_text(format_push_report(res))
            except Exception as e:
                logger.exception("Push job failed")
                await update.message.reply_text(f"❌ Push failed: {e}")
        return

    await update.message.reply_text(
        "Use /run to download books from a CSV, /push to upload downloaded books, "
        "/download_history, /upload_history, or /status."
    )


def main():
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or token == "paste_your_bot_token_here":
        raise SystemExit("Set TELEGRAM_BOT_TOKEN in .env before running bot.py.")

    app = ApplicationBuilder().token(token).build()
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("run", cmd_run))
    app.add_handler(CommandHandler("push", cmd_push))
    app.add_handler(CommandHandler(["download_history", "dlhistory"], cmd_download_history))
    app.add_handler(CommandHandler(["upload_history", "uphistory"], cmd_upload_history))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_csv_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_message))

    logger.info("Telegram bot polling started...")
    app.run_polling()


if __name__ == "__main__":
    main()
