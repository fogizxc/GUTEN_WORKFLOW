# GUTEN_WORKFLOW

Two-step Telegram-controlled Project Gutenberg scraping and ebook website publishing pipeline with dual-history duplicate protection, delete-protected permanent history ledgers, and automated backup/restore.

## Telegram Commands

- `/run` (or `run`) — Prompts for a `.csv` file, checks **both** `download_history` and `upload_history`, and downloads only genuinely new books into `downloads/`.
- `/push` (or `push`) — Displays available range (`1` to `N`) in `downloads/`, double-checks `upload_history`, uploads with ₹49/₹59 pricing, records permanently in `upload_history`, and deletes only verified-uploaded local folders.
- `/push_status` — Confirms production/mock upload counts from the local permanent history; natural-language push-status questions get the same check.
- `/download_history` — View permanent Day-1-to-present download history (`export`, `search <query>`, `count`).
- `/upload_history` — View permanent Day-1-to-present upload history (`export`, `export all`, `search <query>`, `count`).
- `/backup` — Refreshes `state/backups/` and sends both history CSVs plus `history_backup.db` straight to Telegram.
- `/restore_history` — Safely merges records from any backup `.csv` or `.db` without overwriting or deleting existing rows.
- `/status` — Dashboard of both histories, ready-to-push count, backup status, and disk space.
- `/cancel` — Cancels any active prompt.

## Safety Guarantees

- **No History Deletion:** SQLite `BEFORE DELETE` triggers block deletion of recorded `download_history` and `upload_history` rows.
- **Triple Duplicate Defense:** `/run` blocks any book found in either `download_history` or `upload_history`; `/push` checks `upload_history` twice and sends `Idempotency-Key: gutenberg-<book_id>`.
- **Automatic Local Mirrors:** Every download and push refreshes `state/backups/download_history_backup.csv`, `state/backups/upload_history_backup.csv`, and `state/backups/history_backup.db`.
