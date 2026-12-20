#!/usr/bin/env python3
"""
Appends verified Project Gutenberg books directly into books.csv,
skipping IDs already in state/history.db or already queued in books.csv.
Supports optional --niche filtering for targeted Telegram/CLI runs.
"""

import argparse
import csv
import gzip
import re
import sqlite3
import urllib.request
from pathlib import Path

CATALOG_URL = "https://www.gutenberg.org/cache/epub/feeds/pg_catalog.csv.gz"
USER_AGENT = "GutenbergWebsiteBuilder/5.0 (https://github.com/fogizxc/project-guten)"

NICHES = {
    "science_fiction": [
        "science fiction", "sci-fi", "interplanetary", "space flight",
        "time travel", "robots", "dystopias", "utopias", "mars (planet)",
        "life on other planets", "extraterrestrial",
    ],
    "mystery_detective": [
        "detective", "mystery", "crime", "murder", "police",
        "private investigators", "criminal investigation", "spy stories",
        "espionage", "thrillers", "suspense fiction",
    ],
    "fantasy_mythology": [
        "fantasy", "fairy tales", "mythology", "folklore", "legends",
        "magic", "fables", "witches", "fairies", "dragons", "arthurian",
        "arabian nights",
    ],
    "horror_gothic": [
        "horror", "gothic", "ghost stories", "supernatural", "vampires",
        "occult", "haunted", "macabre", "werewolves", "terror",
        "paranormal", "monsters", "demonology",
    ],
    "philosophy_ethics": [
        "philosophy", "ethics", "metaphysics", "logic", "stoicism",
        "conduct of life", "epistemology", "psychology", "aesthetics",
        "moral", "humanism",
    ],
    "history_biography": [
        "history", "ancient", "middle ages", "world war", "civil war",
        "biography", "autobiography", "memoirs", "civilization",
        "roman empire", "renaissance", "french revolution",
    ],
    "science_technology": [
        "physics", "biology", "astronomy", "mathematics", "chemistry",
        "engineering", "geology", "botany", "zoology", "natural history",
        "technology", "inventions", "medicine", "evolution",
    ],
    "romance_classics": [
        "love stories", "romance", "courtship", "marriage",
        "domestic fiction", "man-woman relationships", "young women -- fiction",
        "bildungsromans",
    ],
    "adventure_travel": [
        "adventure", "sea stories", "voyages and travels", "pirates",
        "western stories", "explorers", "expeditions", "shipwrecks",
        "frontier and pioneer life", "treasure", "mountaineering",
    ],
    "economics_politics": [
        "economics", "political science", "sociology", "capitalism",
        "socialism", "commerce", "finance", "government", "diplomacy",
        "constitution", "slavery", "women's rights", "labor", "law",
    ],
}

NOISE_TITLE_RE = re.compile(
    r"\b("
    r"punch, or the london charivari|notes and queries|chambers'?s journal|"
    r"scientific american|atlantic monthly|harper'?s|blackwood'?s|"
    r"encyclopaedia britannica|project gutenberg works of|index of the project gutenberg|"
    r"catalogue of|catalog of|dictionary of|periodical|magazine,|"
    r"vol\.?\s*\d+|volume\s+\d+|no\.?\s*\d+,"
    r")\b",
    re.IGNORECASE,
)


def clean_line(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def load_history_ids(db_path: Path) -> set[str]:
    if not db_path.exists():
        return set()
    try:
        conn = sqlite3.connect(db_path)
        rows = conn.execute("SELECT book_id FROM download_history").fetchall()
        conn.close()
        return {str(r[0]) for r in rows}
    except Exception:
        return set()


def load_existing_csv_rows(csv_path: Path) -> tuple[list[dict], set[str]]:
    if not csv_path.exists():
        return [], set()
    rows, ids = [], set()
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            bid = (r.get("id") or "").strip()
            title = (r.get("title") or "").strip()
            if not bid and not title:
                continue
            rows.append({
                "id": bid,
                "title": title,
                "author": (r.get("author") or "").strip(),
                "niche": (r.get("niche") or "general").strip(),
            })
            if bid.isdigit():
                ids.add(bid)
    return rows, ids


def ensure_catalog(catalog_path: Path) -> None:
    if catalog_path.exists():
        return
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    print("Downloading Project Gutenberg catalog (~5.3 MB)...")
    req = urllib.request.Request(CATALOG_URL, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as resp:
        catalog_path.write_bytes(resp.read())


def append_books_to_csv(
    total: int,
    out_csv: Path = Path("books.csv"),
    niche: str | None = None,
    lang: str = "en",
    catalog_path: Path = Path("state/pg_catalog.csv.gz"),
    db_path: Path = Path("state/history.db"),
) -> int:
    ensure_catalog(catalog_path)
    existing_rows, queued_ids = load_existing_csv_rows(out_csv)
    skip_ids = load_history_ids(db_path) | queued_ids

    if niche:
        niche_key = niche.strip().lower()
        if niche_key not in NICHES:
            valid = ", ".join(NICHES.keys())
            raise ValueError(f"Unknown niche '{niche}'. Valid niches: {valid}")
        active_niches = {niche_key: NICHES[niche_key]}
    else:
        active_niches = NICHES

    niche_names = list(active_niches.keys())
    base_quota, remainder = divmod(total, len(niche_names))
    quotas = {
        name: base_quota + (1 if idx < remainder else 0)
        for idx, name in enumerate(niche_names)
    }
    counts = {name: 0 for name in niche_names}

    eligible = []
    with gzip.open(catalog_path, "rt", encoding="utf-8", errors="replace") as f:
        for row in csv.DictReader(f):
            if row.get("Type") != "Text" or row.get("Language", "").strip() != lang:
                continue
            book_id = row.get("Text#", "").strip()
            if not book_id.isdigit() or book_id in skip_ids:
                continue
            title = clean_line(row.get("Title", ""))
            author = clean_line(row.get("Authors", ""))
            if not title or not author:
                continue
            haystack = f"{row.get('Bookshelves', '')} {row.get('Subjects', '')}".lower()
            matched = [n for n, kws in active_niches.items() if any(kw in haystack for kw in kws)]
            if not matched:
                continue
            eligible.append({
                "id": book_id,
                "title": title,
                "author": author,
                "matched": matched,
                "is_noise": bool(NOISE_TITLE_RE.search(title)),
            })

    eligible.sort(key=lambda x: int(x["id"]))
    added, used = [], set()

    for allow_noise in (False, True):
        if len(added) >= total:
            break
        for item in eligible:
            if len(added) >= total:
                break
            if item["id"] in used or (not allow_noise and item["is_noise"]):
                continue
            open_niches = [n for n in item["matched"] if counts[n] < quotas[n]]
            if not open_niches:
                continue
            chosen = min(open_niches, key=lambda n: counts[n])
            counts[chosen] += 1
            used.add(item["id"])
            added.append({
                "id": item["id"],
                "title": item["title"],
                "author": item["author"],
                "niche": chosen,
            })

    added.sort(key=lambda x: (x["niche"], int(x["id"])))
    combined = existing_rows + added

    with out_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["id", "title", "author", "niche"])
        writer.writeheader()
        writer.writerows(combined)

    print(f"Appended {len(added)} new book(s) into {out_csv} (total queued: {len(combined)})")
    return len(added)


def main():
    parser = argparse.ArgumentParser(description="Append verified Gutenberg books into books.csv.")
    parser.add_argument("--total", type=int, default=100)
    parser.add_argument("--niche", default=None, help="Optional single niche filter")
    parser.add_argument("--out", type=Path, default=Path("books.csv"))
    parser.add_argument("--lang", default="en")
    parser.add_argument("--catalog", type=Path, default=Path("state/pg_catalog.csv.gz"))
    parser.add_argument("--db", type=Path, default=Path("state/history.db"))
    args = parser.parse_args()

    append_books_to_csv(
        total=args.total,
        out_csv=args.out,
        niche=args.niche,
        lang=args.lang,
        catalog_path=args.catalog,
        db_path=args.db,
    )


if __name__ == "__main__":
    main()
