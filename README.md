# Project Gutenberg Bulk EPUB Fetcher

Single-queue (`books.csv`), stateful Project Gutenberg EPUB fetcher for GitHub Codespaces.

## Daily Workflow

1. Add desired book rows (`id,title,author,niche`) into `books.csv` (or run `python3 make_csv.py --total 100`).
2. Run `python3 fetcher.py` (or `python3 fetcher.py --limit 1` for a single book).
3. Downloaded books are saved under `downloads/<niche>/<book_id>_<slug>/` (niche folders are created only when needed), recorded in `state/history.db`, and automatically deleted from `books.csv`.
4. Check history anytime: `python3 fetcher.py --stats`
