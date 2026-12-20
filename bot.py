#!/usr/bin/env python3
"""
Telegram Controller for the Project Gutenberg Ebook Pipeline.

Just send a number (e.g., `5`) or use commands:
  /run 10
  /run 10 science_fiction
  /run 5 horror_gothic 99
  /status
  /retry
  /cleanup
"""

import asyncio
import logging
import os
import re

from dotenv import load_dotenv
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from make_csv import NICHES
from pipeline import get_system_status, run_end_to_end
from publisher import cleanup_uploaded_local_files, upload_pending_books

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


def format_pipeline_report(res: dict) -> str:
    up = res["upload"]
    lines = [
        "✅ Pipeline Complete",
        f"• Environment: {up['environment']}",
        f"• Requested: {res['requested']} ({res['niche']})",
        f"• Downloaded: {res['newly_downloaded']}",
        f"• Uploaded to Web App: {up['uploaded']} (failed: {up['failed']})",
        f"• Remaining in books.csv: {res['remaining_in_csv']}",
        f"• Free Disk: {res['free_disk_gb']} GB",
    ]
    if up.get("cleaned_folders"):
        lines.append(f"• Auto-cleaned local folders: {up['cleaned_folders']}")

    if up["items"]:
        lines.append("\n📚 Uploaded Books:")
        for item in up["items"][:8]:
            rid = f" -> ID:{item['remote_book_id']}" if item.get("remote_book_id") else ""
            lines.append(f"  - [{item['book_id']}] {item['title']} ({item['niche']}) — {item['price']}{rid}")
        if len(up["items"]) > 8:
            lines.append(f"  ...and {len(up['items']) - 8} more.")

    if up["errors"]:
        lines.append("\n⚠️ Errors (first 3):")
        for err in up["errors"][:3]:
            lines.append(f"  - {err}")

    return "\n".join(lines)


async def execute_job(
    update: Update,
    count: int,
    niche: str | None = None,
    fixed_price: float | None = None,
) -> None:
    if not (1 <= count <= 10_000):
        await update.message.reply_text("Please enter a book count between 1 and 10,000.")
        return

    if niche and niche not in NICHES:
        valid = "\n".join(f"• {n}" for n in NICHES.keys())
        await update.message.reply_text(f"Unknown niche '{niche}'. Available niches:\n{valid}")
        return

    if JOB_LOCK.locked():
        await update.message.reply_text("⏳ A batch job is already running. Please wait until it finishes.")
        return

    async with JOB_LOCK:
        price_note = f" | Price: {fixed_price}" if fixed_price else " | Price: auto"
        niche_note = niche or "mixed niches"
        await update.message.reply_text(
            f"🚀 Starting batch for {count} book(s) [{niche_note}{price_note}]...\n"
            "Downloading EPUBs, covers, descriptions, author bios, pricing, and pushing to your web app."
        )
        try:
            res = await asyncio.to_thread(
                run_end_to_end,
                count=count,
                niche=niche,
                fixed_price=fixed_price,
            )
            await update.message.reply_text(format_pipeline_report(res))
        except Exception as e:
            logger.exception("Pipeline error")
            await update.message.reply_text(f"❌ Pipeline failed: {e}")


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return
    niches_str = ", ".join(NICHES.keys())
    await update.message.reply_text(
        "📚 Gutenberg -> Web App Automation Bot Ready\n\n"
        "Quick usage:\n"
        "• Send any number (e.g. `5`) to download, price & upload 5 books\n"
        "• /run 10 — download & upload 10 books across niches\n"
        "• /run 10 science_fiction — 10 books from one niche\n"
        "• /run 5 horror_gothic 99 — 5 books with fixed price 99\n"
        "• /status — view download/upload history & disk space\n"
        "• /retry — upload any downloaded books not yet uploaded\n"
        "• /cleanup — delete local folders already uploaded to web app\n\n"
        f"Niches: {niches_str}"
    )


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return
    st = get_system_status()
    await update.message.reply_text(
        "📊 Pipeline Status\n"
        f"• Env: {st['environment']}\n"
        f"• Web App API: {st['webapp_api_url']}\n"
        f"• Total Downloaded: {st['total_downloaded']}\n"
        f"• Total Uploaded ({st['environment']}): {st['total_uploaded']}\n"
        f"• Pending Upload: {st['pending_upload']}\n"
        f"• Failed Uploads: {st['upload_failed']}\n"
        f"• Queued in books.csv: {st['queued_in_csv']}\n"
        f"• Free Disk: {st['free_disk_gb']} GB"
    )


async def cmd_run(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return
    args = context.args or []
    if not args or not args[0].isdigit():
        await update.message.reply_text("Usage: /run <count> [niche] [fixed_price]\nExample: /run 5 science_fiction 99")
        return

    count = int(args[0])
    niche = None
    fixed_price = None

    for token in args[1:]:
        if re.fullmatch(r"\d+(\.\d+)?", token):
            fixed_price = float(token)
        else:
            niche = token.strip().lower()

    await execute_job(update, count=count, niche=niche, fixed_price=fixed_price)


async def cmd_retry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return
    if JOB_LOCK.locked():
        await update.message.reply_text("⏳ Another job is running right now.")
        return
    async with JOB_LOCK:
        await update.message.reply_text("🔄 Retrying pending/failed uploads...")
        res = await asyncio.to_thread(upload_pending_books)
        await update.message.reply_text(
            f"Done retrying uploads ({res['environment']}):\n"
            f"• Uploaded: {res['uploaded']}\n"
            f"• Failed: {res['failed']}\n"
            f"• Missing local files: {res['missing_local_files']}"
        )


async def cmd_cleanup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return
    if JOB_LOCK.locked():
        await update.message.reply_text("⏳ Cannot clean up while a job is running.")
        return
    removed = await asyncio.to_thread(cleanup_uploaded_local_files)
    st = get_system_status()
    await update.message.reply_text(
        f"🧹 Removed {removed} already-uploaded local book folder(s).\n"
        f"Free disk space: {st['free_disk_gb']} GB"
    )


async def handle_plain_number(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_auth(update):
        return
    text = (update.message.text or "").strip()
    parts = text.split()
    if parts and parts[0].isdigit():
        count = int(parts[0])
        niche = None
        fixed_price = None
        for token in parts[1:]:
            if re.fullmatch(r"\d+(\.\d+)?", token):
                fixed_price = float(token)
            else:
                niche = token.strip().lower()
        await execute_job(update, count=count, niche=niche, fixed_price=fixed_price)
    else:
        await update.message.reply_text("Send a number like `5` or use /run 5 [niche] [price]. Type /help for options.")


def main():
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or token == "paste_your_bot_token_here":
        raise SystemExit("Set TELEGRAM_BOT_TOKEN in .env before running bot.py.")

    app = ApplicationBuilder().token(token).build()
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("run", cmd_run))
    app.add_handler(CommandHandler("retry", cmd_retry))
    app.add_handler(CommandHandler("cleanup", cmd_cleanup))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_plain_number))

    logger.info("Telegram bot polling started...")
    app.run_polling()


if __name__ == "__main__":
    main()
