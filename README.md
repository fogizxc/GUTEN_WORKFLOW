# GUTEN_WORKFLOW

Two-step Telegram-controlled Project Gutenberg scraping and ebook website publishing pipeline with separate permanent download and upload histories.

## Telegram Commands

- `/run` (or `run`) — Prompts for a `.csv` file, checks `download_history` to skip pre-downloaded books, and packages new books into `downloads/<niche>/<id>_<slug>/`.
- `/push` (or `push`) — Shows exact available range (`1` to `N`) in `downloads/`, asks how many to push, double-checks `upload_history` for duplicates, prices each book (₹49 / ₹59), uploads to `WEBAPP_API_URL`, records permanently in `upload_history`, and deletes only verified-uploaded local folders.
- `/download_history` (or `/download_history export`) — View or export permanent download history (never deleted).
- `/upload_history` (or `/upload_history export`) — View or export permanent upload history (never deleted).
- `/status` — Overview of both histories, ready-to-push count, and free disk space.
- `/cancel` — Cancel an active CSV or push prompt.

## Quick Start

1. Copy `.env.example` to `.env` and fill in `TELEGRAM_BOT_TOKEN` and `TELEGRAM_ALLOWED_USERS`.
2. Install dependencies: `pip install -r requirements.txt`
3. Start mock web app (for testing): `python3 mock_webapp.py`
4. Start Telegram bot: `python3 bot.py`
