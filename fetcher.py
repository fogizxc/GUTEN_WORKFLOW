#!/usr/bin/env python3
"""
Single-Queue Stateful Project Gutenberg Website Asset Fetcher (1 to 10,000 books/run).

- Reads from a single permanent input file: books.csv (override with --csv if needed).
- Automatically deletes downloaded (and already-in-history) rows from books.csv.
- Never pre-creates folders: creates downloads/<niche>/<book_id>_<slug>/ only when a
  book of that niche is actually downloaded.
- Uses OS /tmp for staging so zero temporary folders clutter the repo.
"""

import argparse
import csv
import gzip
import html
import json
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

DEFAULT_CSV = Path("books.csv")
DEFAULT_HEADERS = ["id", "title", "author", "niche"]

CATALOG_URL = "https://www.gutenberg.org/cache/epub/feeds/pg_catalog.csv.gz"
HTTP_BASE = "https://www.gutenberg.org/cache/epub"
RSYNC_MIRROR = "rsync.ibiblio.org::gutenberg-epub"
WIKI_SUMMARY_API = "https://en.wikipedia.org/api/rest_v1/page/summary/"
OPENLIBRARY_SEARCH_API = "https://openlibrary.org/search.json"
OPENLIBRARY_WORK_BASE = "https://openlibrary.org"
OPENLIBRARY_COVER_BASE = "https://covers.openlibrary.org/b/id"

USER_AGENT = "GutenbergWebsiteBuilder/4.0 (https://github.com/fogizxc/project-guten; polite archive tool)"
HEADERS = {"User-Agent": USER_AGENT, "Accept": "application/json"}

MAX_BATCH_LIMIT = 10_000
MIN_BATCH_LIMIT = 1

RDF_NS = {
    "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
    "dcterms": "http://purl.org/dc/terms/",
    "pgterms": "http://www.gutenberg.org/2009/pgterms/",
    "dcam": "http://purl.org/dc/dcam/",
}

LITERARY_KEYWORDS = (
    "novel", "book", "story", "stories", "poem", "poetry", "play", "drama",
    "comedy", "tragedy", "treatise", "essay", "memoir", "biography", "autobiography",
    "novella", "fiction", "satire", "work", "text", "collection", "chronicle",
    "dialogue", "epic", "fable", "fairy tale", "philosophical", "written by",
    "published in", "short story", "literature", "tale", "monograph", "handbook",
)

NON_FLIP_TOKENS = (
    "emperor", "king", "queen", "prince", "princess", "duke", "duchess",
    "earl", "baron", "lord", "lady", "saint", "pope", "bishop", "cardinal",
    "sir", "jr", "sr", "ii", "iii", "iv", "of ", "the ",
)

TAG_RE = re.compile(r"<[^>]+>")
SCRIPT_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
WORD_RE = re.compile(r"\b[\w']+\b")
WIKI_URL_RE = re.compile(r"https?://en\.wikipedia\.org/wiki/([^\s<>\"']+)")


# --- Utility Helpers ---

def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def clean_filename(text: str, max_len: int = 65) -> str:
    text = re.sub(r"[\r\n]+", " ", text or "")
    text = re.sub(r'[<>:"/\\|?*\'`]', "", text)
    text = re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_").lower()
    return text[:max_len].strip("_") or "untitled"


def make_url_slug(book_id: str, title: str, max_len: int = 70) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    slug = slug[:max_len].strip("-") or "book"
    return f"{book_id}-{slug}"


def normalize_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def clean_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def truncate_text(text: str, max_chars: int = 220) -> str:
    text = clean_whitespace(text)
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars].rsplit(" ", 1)[0].rstrip(",;:-")
    return f"{cut}..."


def check_disk_space(path: Path, min_free_gb: float) -> tuple[bool, float]:
    probe = path if path.exists() else path.parent
    if not probe.exists():
        probe = Path(".")
    usage = shutil.disk_usage(probe)
    free_gb = usage.free / (1024 ** 3)
    return free_gb >= min_free_gb, free_gb


def detect_image_ext(data: bytes) -> str | None:
    if not data or len(data) < 300:
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    return None


def parse_year(val: str | int | None) -> int | None:
    if val is None:
        return None
    m = re.search(r"-?\d{1,4}", str(val).strip())
    return int(m.group(0)) if m else None


def format_lifespan(birth: int | None, death: int | None) -> str:
    def fmt(y: int) -> str:
        return f"{abs(y)} BCE" if y < 0 else str(y)

    if birth is not None and death is not None:
        return f"{fmt(birth)}–{fmt(death)}"
    if birth is not None:
        return f"b. {fmt(birth)}"
    if death is not None:
        return f"d. {fmt(death)}"
    return ""


def format_author_name(raw_name: str) -> tuple[str, int | None, int | None]:
    name = clean_whitespace(raw_name)
    birth = None
    death = None

    date_match = re.search(r",?\s*(-?\d{1,4})\s*-\s*(-?\d{1,4})?\s*$", name)
    if date_match:
        birth = int(date_match.group(1))
        if date_match.group(2):
            death = int(date_match.group(2))
        name = name[: date_match.start()].strip(" ,")

    name = re.sub(r"\s*\[[^\]]+\]\s*$", "", name).strip(" ,")
    clean_no_paren = re.sub(r"\s*\([^)]*\)", "", name).strip(" ,")

    if "," in clean_no_paren:
        parts = [p.strip() for p in clean_no_paren.split(",", 1)]
        last, first = parts[0], parts[1]
        first_lower = first.lower()
        if first and not any(tok in first_lower for tok in NON_FLIP_TOKENS):
            display = f"{first} {last}"
        else:
            display = clean_no_paren
    else:
        display = clean_no_paren

    return clean_whitespace(display) or "Unknown Author", birth, death


def split_title_subtitle(raw_title: str) -> tuple[str, str]:
    lines = [clean_whitespace(line) for line in (raw_title or "").splitlines() if clean_whitespace(line)]
    if not lines:
        return "Untitled", ""
    if len(lines) > 1:
        return lines[0], " — ".join(lines[1:])
    full = lines[0]
    if " : " in full:
        t, sub = full.split(" : ", 1)
        return t.strip(), sub.strip()
    return full, ""


def ensure_queue_csv(csv_path: Path) -> bool:
    """Create an empty books.csv with headers if missing. Returns True if newly created."""
    if csv_path.exists():
        return False
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(DEFAULT_HEADERS)
    return True


def prune_csv_file(
    csv_path: Path,
    fieldnames: list[str],
    raw_rows: list[dict],
    removed_indices: set[int],
) -> None:
    """Atomically rewrite books.csv keeping only rows not in removed_indices."""
    tmp_path = csv_path.with_name(f".{csv_path.name}.tmp")
    with tmp_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for idx, row in enumerate(raw_rows):
            if idx not in removed_indices:
                writer.writerow(row)
    tmp_path.replace(csv_path)


# --- HTTP / Web Enrichment Helpers ---

def fetch_json(url: str, timeout: int = 12, delay: float = 0.0) -> dict | None:
    if delay > 0:
        time.sleep(delay)
    req = urllib.request.Request(url, headers=HEADERS)
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt == 0:
                time.sleep(3)
                continue
            return None
        except Exception:
            return None
    return None


def fetch_bytes(url: str, timeout: int = 20) -> bytes | None:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except Exception:
        return None


def wiki_summary_from_slug(page_slug: str, delay: float = 0.12) -> dict | None:
    if not page_slug:
        return None
    slug = urllib.parse.unquote(page_slug).replace(" ", "_")
    encoded = urllib.parse.quote(slug, safe="")
    data = fetch_json(f"{WIKI_SUMMARY_API}{encoded}", delay=delay)
    if not data or data.get("type") == "disambiguation":
        return None
    extract = clean_whitespace(data.get("extract", ""))
    if not extract:
        return None
    return {
        "title": data.get("title", ""),
        "description": clean_whitespace(data.get("description", "")),
        "extract": extract,
        "page_url": data.get("content_urls", {}).get("desktop", {}).get("page", ""),
        "photo_url": data.get("thumbnail", {}).get("source", ""),
    }


def extract_wiki_slug(url: str) -> str:
    if not url:
        return ""
    m = WIKI_URL_RE.search(url)
    return m.group(1).split("#")[0] if m else ""


# --- SQLite History & Author Cache Layer ---

def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS download_history (
            book_id TEXT PRIMARY KEY,
            title TEXT,
            author TEXT,
            niche TEXT,
            filename TEXT,
            file_path TEXT,
            folder_path TEXT DEFAULT '',
            size_bytes INTEGER DEFAULT 0,
            word_count INTEGER DEFAULT 0,
            has_cover INTEGER DEFAULT 0,
            has_description INTEGER DEFAULT 0,
            has_author_bio INTEGER DEFAULT 0,
            status TEXT NOT NULL,
            source_csv TEXT,
            updated_at TEXT NOT NULL
        )
    """)

    existing_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(download_history)").fetchall()
    }
    migrations = {
        "folder_path": "TEXT DEFAULT ''",
        "word_count": "INTEGER DEFAULT 0",
        "has_cover": "INTEGER DEFAULT 0",
        "has_description": "INTEGER DEFAULT 0",
        "has_author_bio": "INTEGER DEFAULT 0",
    }
    for col, col_def in migrations.items():
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE download_history ADD COLUMN {col} {col_def}")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS author_cache (
            author_key TEXT PRIMARY KEY,
            display_name TEXT,
            short_tagline TEXT,
            bio TEXT,
            bio_source TEXT,
            wikipedia_url TEXT,
            photo_url TEXT,
            updated_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_status ON download_history(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_niche ON download_history(niche)")
    conn.commit()
    return conn


def get_history_sets(conn: sqlite3.Connection, retry_failed: bool) -> tuple[set[str], set[str]]:
    downloaded = {
        row[0]
        for row in conn.execute(
            "SELECT book_id FROM download_history WHERE status = 'downloaded'"
        ).fetchall()
    }
    if retry_failed:
        not_found: set[str] = set()
    else:
        not_found = {
            row[0]
            for row in conn.execute(
                "SELECT book_id FROM download_history WHERE status = 'not_found'"
            ).fetchall()
        }
    return downloaded, not_found


def record_history(
    conn: sqlite3.Connection,
    book: dict,
    status: str,
    source_csv: str,
    folder_path: Path | None = None,
    epub_path: Path | None = None,
    word_count: int = 0,
    has_cover: bool = False,
    has_description: bool = False,
    has_author_bio: bool = False,
):
    size_bytes = epub_path.stat().st_size if epub_path and epub_path.exists() else 0
    conn.execute(
        """
        INSERT INTO download_history (
            book_id, title, author, niche, filename, file_path, folder_path,
            size_bytes, word_count, has_cover, has_description, has_author_bio,
            status, source_csv, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(book_id) DO UPDATE SET
            title = excluded.title,
            author = excluded.author,
            niche = excluded.niche,
            filename = excluded.filename,
            file_path = excluded.file_path,
            folder_path = excluded.folder_path,
            size_bytes = excluded.size_bytes,
            word_count = excluded.word_count,
            has_cover = excluded.has_cover,
            has_description = excluded.has_description,
            has_author_bio = excluded.has_author_bio,
            status = excluded.status,
            source_csv = excluded.source_csv,
            updated_at = excluded.updated_at
        """,
        (
            book["id"],
            book["title"],
            book["author"],
            book["niche"],
            epub_path.name if epub_path else "",
            str(epub_path) if epub_path else "",
            str(folder_path) if folder_path else "",
            size_bytes,
            word_count,
            1 if has_cover else 0,
            1 if has_description else 0,
            1 if has_author_bio else 0,
            status,
            source_csv,
            utc_now(),
        ),
    )


def print_stats(conn: sqlite3.Connection):
    print("\n=== History Summary ===")
    rows_summary = conn.execute(
        """
        SELECT status, COUNT(*), COALESCE(SUM(size_bytes), 0), COALESCE(SUM(has_cover), 0)
        FROM download_history GROUP BY status
        """
    ).fetchall()
    if not rows_summary:
        print("  (no downloads recorded yet)")
    for status, count, total_bytes, covers in rows_summary:
        mb = total_bytes / (1024 ** 2)
        print(f"  {status:<12}: {count:>6} books | {mb:>8,.1f} MB | covers: {covers}")

    cached_authors = conn.execute("SELECT COUNT(*) FROM author_cache").fetchone()[0]
    print(f"  Cached author bios : {cached_authors}")

    print("\n=== Downloaded by Niche ===")
    rows = conn.execute(
        """
        SELECT niche, COUNT(*), COALESCE(SUM(size_bytes), 0)
        FROM download_history
        WHERE status = 'downloaded'
        GROUP BY niche
        ORDER BY COUNT(*) DESC
        """
    ).fetchall()
    if not rows:
        print("  (none yet)")
    for niche, count, total_bytes in rows:
        mb = total_bytes / (1024 ** 2)
        print(f"  {niche:<24}: {count:>6} books ({mb:,.1f} MB)")
    print()


def export_history_csv(conn: sqlite3.Connection, out_csv: Path):
    rows = conn.execute(
        """
        SELECT book_id, title, author, niche, folder_path, file_path,
               size_bytes, word_count, has_cover, has_description, has_author_bio,
               status, source_csv, updated_at
        FROM download_history ORDER BY updated_at DESC
        """
    ).fetchall()
    headers = [
        "book_id", "title", "author", "niche", "folder_path", "file_path",
        "size_bytes", "word_count", "has_cover", "has_description", "has_author_bio",
        "status", "source_csv", "updated_at",
    ]
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        writer.writerows(rows)
    print(f"Exported {len(rows)} history records to {out_csv}")


def export_website_catalog(out_dir: Path, output_file: Path):
    if not out_dir.exists():
        return
    records = []
    for meta_file in sorted(out_dir.glob("*/*/metadata.json")):
        try:
            data = json.loads(meta_file.read_text(encoding="utf-8"))
            rel_folder = meta_file.parent.relative_to(out_dir).as_posix()
            data["relative_paths"] = {
                "folder": rel_folder,
                "epub": f"{rel_folder}/{data['files']['epub']}" if data.get("files", {}).get("epub") else None,
                "cover": f"{rel_folder}/{data['files']['cover']}" if data.get("files", {}).get("cover") else None,
            }
            records.append(data)
        except Exception as e:
            print(f"[WARN] Skipping unreadable {meta_file}: {e}")

    if not records:
        return
    output_file.write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Updated {output_file} ({len(records)} book package(s))")


# --- Catalog & CSV Resolution ---

def load_catalog(catalog_path: Path, refresh: bool = False) -> tuple[dict[str, dict], dict[str, list[dict]]]:
    if refresh or not catalog_path.exists():
        catalog_path.parent.mkdir(parents=True, exist_ok=True)
        print("Downloading Project Gutenberg catalog (~5.3 MB)...")
        req = urllib.request.Request(CATALOG_URL, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=60) as resp:
            catalog_path.write_bytes(resp.read())

    by_id: dict[str, dict] = {}
    by_title: dict[str, list[dict]] = {}

    with gzip.open(catalog_path, "rt", encoding="utf-8", errors="replace") as f:
        for row in csv.DictReader(f):
            if row.get("Type") != "Text":
                continue
            book_id = row.get("Text#", "").strip()
            if not book_id.isdigit():
                continue
            entry = {
                "id": book_id,
                "title": row.get("Title", "").strip(),
                "author": row.get("Authors", "").replace("\n", " ").strip(),
                "lang": row.get("Language", "").strip(),
                "issued": row.get("Issued", "").strip(),
                "subjects": [s.strip() for s in row.get("Subjects", "").split(";") if s.strip()],
                "locc": [s.strip() for s in row.get("LoCC", "").split(";") if s.strip()],
                "bookshelves": [
                    re.sub(r"^Browsing:\s*", "", s.strip())
                    for s in row.get("Bookshelves", "").split(";")
                    if s.strip()
                ],
            }
            by_id[book_id] = entry
            tkey = normalize_key(entry["title"])
            if tkey:
                by_title.setdefault(tkey, []).append(entry)

    return by_id, by_title


def resolve_input_csv(
    csv_path: Path,
    by_id: dict[str, dict],
    by_title: dict[str, list[dict]],
) -> tuple[list[dict], list[dict], dict[str, list[int]], list[str], list[dict]]:
    resolved: list[dict] = []
    unmatched: list[dict] = []
    id_to_row_indices: dict[str, list[int]] = {}
    seen_ids: set[str] = set()
    raw_rows: list[dict] = []

    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            return [], [], {}, list(DEFAULT_HEADERS), []
        fieldnames = [fn for fn in reader.fieldnames if fn is not None]

        for raw_row in reader:
            cleaned_raw = {k: (raw_row.get(k) or "") for k in fieldnames}
            if not any(v.strip() for v in cleaned_raw.values()):
                continue

            row_idx = len(raw_rows)
            raw_rows.append(cleaned_raw)

            row = {k.strip().lower(): v.strip() for k, v in cleaned_raw.items()}
            raw_id = (
                row.get("id")
                or row.get("book_id")
                or row.get("gutenberg_id")
                or row.get("text#")
                or ""
            )
            raw_title = row.get("title") or row.get("book_title") or ""
            raw_author = row.get("author") or row.get("authors") or ""
            niche = clean_filename(
                row.get("niche") or row.get("category") or row.get("genre") or row.get("folder") or "general",
                max_len=45,
            )

            cat = None
            book_id = ""
            if raw_id.isdigit():
                book_id = raw_id
                cat = by_id.get(raw_id)
            elif raw_title:
                candidates = by_title.get(normalize_key(raw_title), [])
                if candidates:
                    picked = candidates[0]
                    if raw_author:
                        akey = normalize_key(raw_author)
                        for c in candidates:
                            if akey in normalize_key(c["author"]):
                                picked = c
                                break
                    book_id = picked["id"]
                    cat = picked

            if not book_id:
                unmatched.append({"row": row_idx + 2, "id": raw_id, "title": raw_title, "author": raw_author})
                continue

            id_to_row_indices.setdefault(book_id, []).append(row_idx)
            if book_id in seen_ids:
                continue
            seen_ids.add(book_id)

            resolved.append({
                "id": book_id,
                "title": raw_title or (cat["title"] if cat else f"Book {book_id}"),
                "author": raw_author or (cat["author"] if cat else ""),
                "niche": niche,
                "catalog": cat or {},
            })

    return resolved, unmatched, id_to_row_indices, fieldnames, raw_rows


# --- RDF Parser & EPUB Inspector ---

def parse_rdf_file(rdf_path: Path | None) -> dict:
    empty = {
        "title": "",
        "summaries": [],
        "descriptions": [],
        "book_wiki_url": "",
        "issued": "",
        "rights": "",
        "downloads": None,
        "languages": [],
        "subjects": [],
        "locc": [],
        "bookshelves": [],
        "creators": [],
    }
    if not rdf_path or not rdf_path.exists():
        return empty

    try:
        root = ET.parse(rdf_path).getroot()
    except Exception:
        return empty

    ebook = root.find(".//pgterms:ebook", RDF_NS)
    if ebook is None:
        return empty

    result = {k: (list(v) if isinstance(v, list) else v) for k, v in empty.items()}

    title_el = ebook.find("dcterms:title", RDF_NS)
    if title_el is not None and title_el.text:
        result["title"] = title_el.text.strip()

    for s_el in ebook.findall("pgterms:marc520", RDF_NS):
        txt = clean_whitespace(s_el.text or "")
        if txt:
            result["summaries"].append(txt)

    for d_el in ebook.findall("dcterms:description", RDF_NS):
        txt = clean_whitespace(d_el.text or "")
        if not txt:
            continue
        wiki_match = WIKI_URL_RE.search(txt)
        if wiki_match and not result["book_wiki_url"]:
            result["book_wiki_url"] = wiki_match.group(0)
        lower = txt.lower()
        if lower.startswith(("reading ease score", "wikipedia page about this book")):
            continue
        result["descriptions"].append(txt)

    issued_el = ebook.find("dcterms:issued", RDF_NS)
    if issued_el is not None and issued_el.text:
        result["issued"] = issued_el.text.strip()

    rights_el = ebook.find("dcterms:rights", RDF_NS)
    if rights_el is not None and rights_el.text:
        result["rights"] = clean_whitespace(rights_el.text)

    dl_el = ebook.find("pgterms:downloads", RDF_NS)
    if dl_el is not None and dl_el.text and dl_el.text.strip().isdigit():
        result["downloads"] = int(dl_el.text.strip())

    for lang_el in ebook.findall(".//dcterms:language//rdf:value", RDF_NS):
        val = (lang_el.text or "").strip()
        if val and val not in result["languages"]:
            result["languages"].append(val)

    rdf_res_attr = f"{{{RDF_NS['rdf']}}}resource"
    for subj_desc in ebook.findall(".//dcterms:subject/rdf:Description", RDF_NS):
        val_el = subj_desc.find("rdf:value", RDF_NS)
        mem_el = subj_desc.find("dcam:memberOf", RDF_NS)
        if val_el is None or not val_el.text:
            continue
        val = clean_whitespace(val_el.text)
        member_res = mem_el.get(rdf_res_attr, "") if mem_el is not None else ""
        if member_res.endswith("LCC"):
            if val not in result["locc"]:
                result["locc"].append(val)
        else:
            if val not in result["subjects"]:
                result["subjects"].append(val)

    for shelf_el in ebook.findall(".//pgterms:bookshelf//rdf:value", RDF_NS):
        val = re.sub(r"^Browsing:\s*", "", clean_whitespace(shelf_el.text or ""))
        if val and val not in result["bookshelves"]:
            result["bookshelves"].append(val)

    for agent in ebook.findall(".//dcterms:creator/pgterms:agent", RDF_NS):
        raw_name = clean_whitespace(agent.findtext("pgterms:name", default="", namespaces=RDF_NS))
        if not raw_name:
            continue
        display_name, parsed_b, parsed_d = format_author_name(raw_name)
        birth = parse_year(agent.findtext("pgterms:birthdate", default="", namespaces=RDF_NS)) or parsed_b
        death = parse_year(agent.findtext("pgterms:deathdate", default="", namespaces=RDF_NS)) or parsed_d
        aliases = [
            clean_whitespace(a.text or "")
            for a in agent.findall("pgterms:alias", RDF_NS)
            if clean_whitespace(a.text or "")
        ]
        wiki_url = ""
        for wp in agent.findall("pgterms:webpage", RDF_NS):
            href = wp.get(rdf_res_attr, "")
            if "en.wikipedia.org/wiki/" in href:
                wiki_url = href
                break

        result["creators"].append({
            "name": display_name,
            "sort_name": raw_name,
            "birth_year": birth,
            "death_year": death,
            "lifespan": format_lifespan(birth, death),
            "aliases": aliases,
            "wikipedia_url": wiki_url,
        })

    return result


def inspect_epub(epub_path: Path) -> tuple[dict, tuple[bytes, str] | None]:
    stats = {
        "word_count": 0,
        "estimated_pages": 0,
        "estimated_reading_time_minutes": 0,
        "chapter_count": 0,
    }
    embedded_cover: tuple[bytes, str] | None = None

    try:
        with zipfile.ZipFile(epub_path, "r") as zf:
            names = zf.namelist()
            name_set = set(names)

            text_chunks = []
            html_files = [
                n for n in names
                if n.lower().endswith((".xhtml", ".html", ".htm"))
                and not any(skip in n.lower() for skip in ("wrap0000", "cover", "toc", "nav"))
            ]
            for hf in html_files:
                try:
                    raw = zf.read(hf).decode("utf-8", errors="ignore")
                    cleaned = SCRIPT_STYLE_RE.sub(" ", raw)
                    cleaned = html.unescape(TAG_RE.sub(" ", cleaned))
                    text_chunks.append(cleaned)
                except Exception:
                    continue

            full_text = "\n".join(text_chunks)
            start_m = re.search(r"\*\*\*\s*START OF (THE|THIS) PROJECT GUTENBERG.*?\*\*\*", full_text, re.IGNORECASE)
            if start_m:
                full_text = full_text[start_m.end():]
            end_m = re.search(r"\*\*\*\s*END OF (THE|THIS) PROJECT GUTENBERG.*?\*\*\*", full_text, re.IGNORECASE)
            if end_m:
                full_text = full_text[: end_m.start()]

            words = len(WORD_RE.findall(full_text))
            stats["word_count"] = words
            if words > 0:
                stats["estimated_pages"] = max(1, round(words / 275))
                stats["estimated_reading_time_minutes"] = max(1, round(words / 250))

            ncx_files = [n for n in names if n.lower().endswith(".ncx")]
            if ncx_files:
                try:
                    ncx_root = ET.fromstring(zf.read(ncx_files[0]))
                    nav_points = [el for el in ncx_root.iter() if el.tag.endswith("navPoint")]
                    stats["chapter_count"] = len(nav_points)
                except Exception:
                    pass
            if stats["chapter_count"] == 0:
                stats["chapter_count"] = len(html_files)

            cover_candidate_paths = []
            opf_files = [n for n in names if n.lower().endswith(".opf")]
            if opf_files:
                opf_path = opf_files[0]
                opf_dir = str(Path(opf_path).parent)
                opf_dir = "" if opf_dir == "." else opf_dir + "/"
                try:
                    opf_root = ET.fromstring(zf.read(opf_path))
                    cover_id = ""
                    for el in opf_root.iter():
                        if el.tag.endswith("meta") and el.get("name") == "cover":
                            cover_id = el.get("content", "")
                    for el in opf_root.iter():
                        if el.tag.endswith("item"):
                            props = (el.get("properties") or "").split()
                            href = el.get("href", "")
                            if not href:
                                continue
                            if "cover-image" in props or (cover_id and el.get("id") == cover_id):
                                cover_candidate_paths.append(opf_dir + href.lstrip("/"))
                except Exception:
                    pass

            for n in names:
                nl = n.lower()
                if "cover" in nl and nl.endswith((".jpg", ".jpeg", ".png", ".webp")):
                    if n not in cover_candidate_paths:
                        cover_candidate_paths.append(n)

            for cp in cover_candidate_paths:
                norm_cp = cp.replace("\\", "/")
                if norm_cp in name_set:
                    img_bytes = zf.read(norm_cp)
                    ext = detect_image_ext(img_bytes)
                    if ext:
                        embedded_cover = (img_bytes, ext)
                        break
    except Exception:
        pass

    return stats, embedded_cover


# --- Author Bio & Book Description Enrichment ---

def enrich_author(conn: sqlite3.Connection, author: dict, book_title: str, web_enrich: bool) -> dict:
    display_name = author["name"]
    akey = normalize_key(display_name)

    cached = conn.execute(
        "SELECT short_tagline, bio, bio_source, wikipedia_url, photo_url FROM author_cache WHERE author_key = ?",
        (akey,),
    ).fetchone()
    if cached:
        author["short_tagline"] = cached[0] or ""
        author["bio"] = cached[1] or ""
        author["bio_source"] = cached[2] or "cache"
        if cached[3] and not author.get("wikipedia_url"):
            author["wikipedia_url"] = cached[3]
        author["photo_url"] = cached[4] or ""
        return author

    tagline = ""
    bio = ""
    bio_source = ""
    wiki_url = author.get("wikipedia_url", "")
    photo_url = ""

    if web_enrich and akey not in ("", "unknown author", "anonymous", "various"):
        wiki = None
        if wiki_url:
            wiki = wiki_summary_from_slug(extract_wiki_slug(wiki_url))
        if not wiki:
            wiki = wiki_summary_from_slug(display_name)
        if wiki:
            bio = wiki["extract"]
            tagline = wiki["description"]
            wiki_url = wiki["page_url"] or wiki_url
            photo_url = wiki["photo_url"]
            bio_source = "wikipedia"

    if not bio:
        lifespan = f" ({author['lifespan']})" if author.get("lifespan") else ""
        bio = (
            f"{display_name}{lifespan} is the author of {book_title}. "
            f"Their work is preserved as part of the Project Gutenberg public domain collection."
        )
        tagline = tagline or (f"Author ({author['lifespan']})" if author.get("lifespan") else "Classic Author")
        bio_source = "catalog_generated"

    author["short_tagline"] = tagline
    author["bio"] = bio
    author["bio_source"] = bio_source
    author["wikipedia_url"] = wiki_url
    author["photo_url"] = photo_url

    if akey and akey not in ("unknown author", "anonymous", "various"):
        conn.execute(
            """
            INSERT INTO author_cache (author_key, display_name, short_tagline, bio, bio_source, wikipedia_url, photo_url, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(author_key) DO UPDATE SET
                short_tagline = excluded.short_tagline,
                bio = excluded.bio,
                bio_source = excluded.bio_source,
                wikipedia_url = excluded.wikipedia_url,
                photo_url = excluded.photo_url,
                updated_at = excluded.updated_at
            """,
            (akey, display_name, tagline, bio, bio_source, wiki_url, photo_url, utc_now()),
        )

    return author


def enrich_book_description_and_cover(
    title: str,
    primary_author: str,
    rdf_data: dict,
    subjects: list[str],
    bookshelves: list[str],
    reading_stats: dict,
    web_enrich: bool,
    need_cover: bool,
) -> tuple[str, str, tuple[bytes, str] | None]:
    ol_cover: tuple[bytes, str] | None = None

    if rdf_data.get("summaries"):
        return "\n\n".join(rdf_data["summaries"]), "gutenberg_rdf", ol_cover

    if rdf_data.get("descriptions"):
        desc = "\n\n".join(rdf_data["descriptions"])
        if len(desc) >= 60:
            return desc, "gutenberg_rdf_description", ol_cover

    if web_enrich and rdf_data.get("book_wiki_url"):
        wiki = wiki_summary_from_slug(extract_wiki_slug(rdf_data["book_wiki_url"]))
        if wiki and wiki["extract"]:
            return wiki["extract"], "wikipedia_rdf_link", ol_cover

    author_last = primary_author.split()[-1].lower() if primary_author else ""
    if web_enrich and title:
        wiki = wiki_summary_from_slug(title)
        if wiki and wiki["extract"]:
            wdesc = wiki["description"].lower()
            wext = wiki["extract"].lower()
            is_book = any(kw in wdesc for kw in LITERARY_KEYWORDS) or (
                len(author_last) >= 4 and author_last in wext
            )
            if is_book:
                return wiki["extract"], "wikipedia", ol_cover

    if web_enrich and title:
        q_params = {"title": title, "limit": "1", "fields": "key,cover_i,first_sentence"}
        if primary_author and primary_author not in ("Unknown Author", "Anonymous"):
            q_params["author"] = primary_author
        ol_url = f"{OPENLIBRARY_SEARCH_API}?{urllib.parse.urlencode(q_params)}"
        ol_data = fetch_json(ol_url, delay=0.15)
        docs = (ol_data or {}).get("docs") or []
        if docs:
            doc = docs[0]
            if need_cover and doc.get("cover_i"):
                img = fetch_bytes(f"{OPENLIBRARY_COVER_BASE}/{doc['cover_i']}-L.jpg")
                ext = detect_image_ext(img or b"")
                if img and ext:
                    ol_cover = (img, ext)

            work_key = doc.get("key")
            if work_key:
                work = fetch_json(f"{OPENLIBRARY_WORK_BASE}{work_key}.json", delay=0.1)
                raw_desc = (work or {}).get("description")
                if isinstance(raw_desc, dict):
                    raw_desc = raw_desc.get("value", "")
                if isinstance(raw_desc, str) and len(clean_whitespace(raw_desc)) >= 40:
                    return clean_whitespace(raw_desc), "openlibrary", ol_cover

    topic_list = bookshelves[:3] or [s.split(" -- ")[0] for s in subjects[:3]]
    topic_phrase = f" exploring {', '.join(topic_list)}" if topic_list else ""
    pages = reading_stats.get("estimated_pages", 0)
    length_phrase = f" Spanning approximately {pages} pages ({reading_stats['word_count']:,} words)," if pages else ""
    fallback = (
        f"{title} is a classic public domain work by {primary_author}{topic_phrase}.{length_phrase} "
        f"This complete digital edition is sourced from Project Gutenberg and formatted in EPUB for seamless reading."
    )
    return clean_whitespace(fallback), "catalog_generated", ol_cover


# --- Book Website Package Builder ---

def build_book_package(
    book: dict,
    epub_src: Path,
    cover_src: Path | None,
    cover_source_label: str,
    rdf_src: Path | None,
    out_dir: Path,
    conn: sqlite3.Connection,
    source_csv: str,
    web_enrich: bool,
) -> Path:
    cat = book.get("catalog", {})
    rdf_data = parse_rdf_file(rdf_src)

    raw_title = rdf_data["title"] or book["title"] or cat.get("title") or f"Book {book['id']}"
    title, subtitle = split_title_subtitle(raw_title)

    authors = rdf_data["creators"]
    if not authors:
        raw_authors = [a.strip() for a in (book["author"] or cat.get("author") or "").split(";") if a.strip()]
        for ra in raw_authors:
            dname, b, d = format_author_name(ra)
            authors.append({
                "name": dname,
                "sort_name": ra,
                "birth_year": b,
                "death_year": d,
                "lifespan": format_lifespan(b, d),
                "aliases": [],
                "wikipedia_url": "",
            })
    if not authors:
        authors = [{
            "name": "Unknown Author",
            "sort_name": "Unknown Author",
            "birth_year": None,
            "death_year": None,
            "lifespan": "",
            "aliases": [],
            "wikipedia_url": "",
        }]

    # Create niche folder and book folder ONLY now that this book is confirmed downloaded
    folder_name = f"{book['id']}_{clean_filename(title, max_len=60)}"
    book_dir = out_dir / book["niche"] / folder_name
    book_dir.mkdir(parents=True, exist_ok=True)

    epub_dest = book_dir / "book.epub"
    shutil.move(str(epub_src), str(epub_dest))

    reading_stats, embedded_cover = inspect_epub(epub_dest)

    cover_filename = None
    final_cover_source = "none"
    if cover_src and cover_src.exists():
        img_bytes = cover_src.read_bytes()
        ext = detect_image_ext(img_bytes)
        if ext:
            cover_filename = f"cover.{ext}"
            (book_dir / cover_filename).write_bytes(img_bytes)
            final_cover_source = cover_source_label

    if not cover_filename and embedded_cover:
        img_bytes, ext = embedded_cover
        cover_filename = f"cover.{ext}"
        (book_dir / cover_filename).write_bytes(img_bytes)
        final_cover_source = "epub_embedded"

    enriched_authors = [enrich_author(conn, dict(a), title, web_enrich=web_enrich) for a in authors]
    primary_author = enriched_authors[0]["name"]

    subjects = rdf_data["subjects"] or cat.get("subjects") or []
    bookshelves = rdf_data["bookshelves"] or cat.get("bookshelves") or []
    locc = rdf_data["locc"] or cat.get("locc") or []
    languages = rdf_data["languages"] or ([cat["lang"]] if cat.get("lang") else ["en"])

    description, description_source, ol_cover = enrich_book_description_and_cover(
        title=title,
        primary_author=primary_author,
        rdf_data=rdf_data,
        subjects=subjects,
        bookshelves=bookshelves,
        reading_stats=reading_stats,
        web_enrich=web_enrich,
        need_cover=(cover_filename is None),
    )

    if not cover_filename and ol_cover:
        img_bytes, ext = ol_cover
        cover_filename = f"cover.{ext}"
        (book_dir / cover_filename).write_bytes(img_bytes)
        final_cover_source = "openlibrary"

    raw_tags = [book["niche"].replace("_", " ")] + bookshelves[:5] + [s.split(" -- ")[0] for s in subjects[:6]]
    tags = []
    seen_tags = set()
    for t in raw_tags:
        clean_t = clean_whitespace(t)
        tl = clean_t.lower()
        if clean_t and tl not in seen_tags:
            seen_tags.add(tl)
            tags.append(clean_t)

    rights = rdf_data["rights"] or "Public domain in the USA."
    is_pd_us = "public domain" in rights.lower()

    metadata = {
        "gutenberg_id": book["id"],
        "slug": make_url_slug(book["id"], title),
        "niche": book["niche"],
        "title": title,
        "subtitle": subtitle,
        "primary_author": primary_author,
        "authors": enriched_authors,
        "description": description,
        "short_description": truncate_text(description, 220),
        "description_source": description_source,
        "languages": languages,
        "subjects": subjects,
        "bookshelves": bookshelves,
        "loc_classifications": locc,
        "tags": tags,
        "published_on_gutenberg": rdf_data["issued"] or cat.get("issued", ""),
        "gutenberg_downloads_30d": rdf_data["downloads"],
        "copyright_status": rights,
        "is_public_domain_us": is_pd_us,
        "license_note": (
            "Public domain in the USA. Free to read, share, and distribute."
            if is_pd_us
            else rights
        ),
        "source_url": f"https://www.gutenberg.org/ebooks/{book['id']}",
        "reading_stats": reading_stats,
        "files": {
            "epub": "book.epub",
            "epub_size_bytes": epub_dest.stat().st_size,
            "cover": cover_filename,
            "cover_source": final_cover_source,
            "description_txt": "description.txt",
            "about_author_txt": "about_author.txt",
        },
        "seo": {
            "meta_title": f"{title} by {primary_author} — Free EPUB",
            "meta_description": truncate_text(f"Read {title} by {primary_author}. {description}", 155),
        },
        "fetched_at_utc": utc_now(),
    }

    (book_dir / "metadata.json").write_text(
        json.dumps(metadata, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (book_dir / "description.txt").write_text(description + "\n", encoding="utf-8")

    author_blocks = []
    for a in enriched_authors:
        header = a["name"] + (f" ({a['lifespan']})" if a.get("lifespan") else "")
        lines = [header]
        if a.get("short_tagline"):
            lines.append(a["short_tagline"])
        lines.append("")
        lines.append(a["bio"])
        if a.get("wikipedia_url"):
            lines.append(f"\nMore info: {a['wikipedia_url']}")
        author_blocks.append("\n".join(lines))
    (book_dir / "about_author.txt").write_text("\n\n---\n\n".join(author_blocks) + "\n", encoding="utf-8")

    book_record = dict(book)
    book_record["title"] = title
    book_record["author"] = primary_author
    record_history(
        conn=conn,
        book=book_record,
        status="downloaded",
        source_csv=source_csv,
        folder_path=book_dir,
        epub_path=epub_dest,
        word_count=reading_stats["word_count"],
        has_cover=(cover_filename is not None),
        has_description=bool(description),
        has_author_bio=bool(enriched_authors[0].get("bio")),
    )
    return book_dir


# --- Download Engines ---

def epub_candidates(book_id: str, with_images: bool) -> tuple[str, str]:
    if with_images:
        return f"pg{book_id}-images-3.epub", f"pg{book_id}.epub"
    return f"pg{book_id}.epub", f"pg{book_id}-images-3.epub"


def run_rsync_files(rel_paths: list[str], staging: Path, list_file: Path) -> tuple[int, str]:
    if not rel_paths:
        return 0, ""
    list_file.write_text("\n".join(rel_paths) + "\n", encoding="utf-8")
    cmd = [
        "rsync",
        "-a",
        "--ignore-missing-args",
        f"--files-from={list_file}",
        RSYNC_MIRROR,
        str(staging),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    return proc.returncode, (proc.stderr or "").strip()


def download_via_rsync(
    books: list[dict],
    out_dir: Path,
    conn: sqlite3.Connection,
    source_csv: str,
    with_images: bool,
    chunk_size: int,
    min_free_gb: float,
    web_enrich: bool,
    on_downloaded: Callable[[list[str]], int],
) -> int:
    if shutil.which("rsync") is None:
        raise SystemExit(
            "rsync is not installed. Run: sudo apt-get update && sudo apt-get install -y rsync\n"
            "Or run with --mode http."
        )

    total = len(books)
    downloaded_count = 0
    missing_count = 0

    with tempfile.TemporaryDirectory(prefix="guten_rsync_") as tmp_root:
        tmp_path = Path(tmp_root)
        staging = tmp_path / "staging"
        list_file = tmp_path / "files.txt"

        for start in range(0, total, chunk_size):
            ok, free_gb = check_disk_space(out_dir, min_free_gb)
            if not ok:
                print(f"\n[STOPPED] Low disk space ({free_gb:.2f} GB free; minimum is {min_free_gb:.2f} GB).")
                break

            chunk = books[start : start + chunk_size]
            chunk_end = start + len(chunk)
            print(f"\n[Chunk {start + 1}-{chunk_end} of {total}] Free disk: {free_gb:.2f} GB — syncing EPUB + cover + RDF...")

            shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir(parents=True, exist_ok=True)

            pass1_paths = []
            for b in chunk:
                bid = b["id"]
                primary_epub, _ = epub_candidates(bid, with_images)
                pass1_paths.append(f"{bid}/{primary_epub}")
                pass1_paths.append(f"{bid}/pg{bid}.cover.medium.jpg")
                pass1_paths.append(f"{bid}/pg{bid}.rdf")

            rc1, stderr1 = run_rsync_files(pass1_paths, staging, list_file)

            pass2_paths = []
            for b in chunk:
                bid = b["id"]
                p1, p2 = epub_candidates(bid, with_images)
                if not (staging / bid / p1).exists():
                    pass2_paths.append(f"{bid}/{p2}")
                if not (staging / bid / f"pg{bid}.cover.medium.jpg").exists():
                    pass2_paths.append(f"{bid}/pg{bid}.cover.small.jpg")

            if pass2_paths:
                run_rsync_files(pass2_paths, staging, list_file)

            synced_any = any(staging.rglob("*"))
            if rc1 not in (0, 23, 24) and not synced_any:
                print(f"[ERROR] rsync failed (code {rc1}): {stderr1[:240]}")
                print("If port 873 is blocked in this network, rerun with: --mode http")
                break

            chunk_downloaded_ids: list[str] = []
            for idx_in_chunk, b in enumerate(chunk, start=start + 1):
                bid = b["id"]
                p1, p2 = epub_candidates(bid, with_images)
                epub_src = None
                for candidate in (staging / bid / p1, staging / bid / p2):
                    if candidate.exists() and candidate.stat().st_size > 1024:
                        epub_src = candidate
                        break

                if not epub_src:
                    record_history(conn, b, "not_found", source_csv)
                    missing_count += 1
                    print(f"  [{idx_in_chunk}/{total}] NOT FOUND ID {bid}")
                    continue

                med_cover = staging / bid / f"pg{bid}.cover.medium.jpg"
                sml_cover = staging / bid / f"pg{bid}.cover.small.jpg"
                if med_cover.exists():
                    cover_src, cover_label = med_cover, "gutenberg_medium"
                elif sml_cover.exists():
                    cover_src, cover_label = sml_cover, "gutenberg_small"
                else:
                    cover_src, cover_label = None, "none"

                rdf_src = staging / bid / f"pg{bid}.rdf"
                book_dir = build_book_package(
                    book=b,
                    epub_src=epub_src,
                    cover_src=cover_src,
                    cover_source_label=cover_label,
                    rdf_src=rdf_src if rdf_src.exists() else None,
                    out_dir=out_dir,
                    conn=conn,
                    source_csv=source_csv,
                    web_enrich=web_enrich,
                )
                downloaded_count += 1
                chunk_downloaded_ids.append(bid)
                print(f"  [{idx_in_chunk}/{total}] Packaged -> {book_dir.relative_to(out_dir)}")

            conn.commit()
            if chunk_downloaded_ids:
                on_downloaded(chunk_downloaded_ids)
            shutil.rmtree(staging, ignore_errors=True)
            print(f"  Checkpoint saved & queue pruned -> downloaded: {downloaded_count}, unavailable: {missing_count}")

    print(f"\nRun complete. Downloaded: {downloaded_count}, Unavailable: {missing_count}")
    return downloaded_count


def download_via_http(
    books: list[dict],
    out_dir: Path,
    conn: sqlite3.Connection,
    source_csv: str,
    with_images: bool,
    delay: float,
    min_free_gb: float,
    web_enrich: bool,
    on_downloaded: Callable[[list[str]], int],
) -> int:
    total = len(books)
    downloaded_count = 0
    failed_count = 0

    with tempfile.TemporaryDirectory(prefix="guten_http_") as tmp_root:
        staging = Path(tmp_root)

        for idx, b in enumerate(books, 1):
            ok, free_gb = check_disk_space(out_dir, min_free_gb)
            if not ok:
                print(f"\n[STOPPED] Low disk space ({free_gb:.2f} GB free; minimum is {min_free_gb:.2f} GB).")
                break

            bid = b["id"]
            tmp_dir = staging / bid
            shutil.rmtree(tmp_dir, ignore_errors=True)
            tmp_dir.mkdir(parents=True, exist_ok=True)

            p1, p2 = epub_candidates(bid, with_images)
            epub_src = None
            had_server_error = False

            for fname in (p1, p2):
                url = f"{HTTP_BASE}/{bid}/{fname}"
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        data = resp.read()
                    if len(data) > 1024:
                        epub_src = tmp_dir / fname
                        epub_src.write_bytes(data)
                        break
                except urllib.error.HTTPError as e:
                    if e.code == 404:
                        continue
                    had_server_error = True
                    print(f"[{idx}/{total}] HTTP {e.code} on ID {bid}, backing off 15s...")
                    time.sleep(15)
                except Exception as e:
                    had_server_error = True
                    print(f"[{idx}/{total}] Error on ID {bid}: {e}")
                    time.sleep(5)

            if not epub_src:
                status = "failed" if had_server_error else "not_found"
                record_history(conn, b, status, source_csv)
                conn.commit()
                shutil.rmtree(tmp_dir, ignore_errors=True)
                failed_count += 1
                print(f"[{idx}/{total}] {status.upper()} ID {bid}")
                if idx < total:
                    time.sleep(delay)
                continue

            cover_src, cover_label = None, "none"
            for cname, clabel in (
                (f"pg{bid}.cover.medium.jpg", "gutenberg_medium"),
                (f"pg{bid}.cover.small.jpg", "gutenberg_small"),
            ):
                time.sleep(0.5)
                cdata = fetch_bytes(f"{HTTP_BASE}/{bid}/{cname}")
                if cdata and detect_image_ext(cdata):
                    cover_src = tmp_dir / cname
                    cover_src.write_bytes(cdata)
                    cover_label = clabel
                    break

            time.sleep(0.5)
            rdf_src = None
            rdata = fetch_bytes(f"{HTTP_BASE}/{bid}/pg{bid}.rdf")
            if rdata and b"<rdf:RDF" in rdata[:500]:
                rdf_src = tmp_dir / f"pg{bid}.rdf"
                rdf_src.write_bytes(rdata)

            book_dir = build_book_package(
                book=b,
                epub_src=epub_src,
                cover_src=cover_src,
                cover_source_label=cover_label,
                rdf_src=rdf_src,
                out_dir=out_dir,
                conn=conn,
                source_csv=source_csv,
                web_enrich=web_enrich,
            )
            conn.commit()
            on_downloaded([bid])
            shutil.rmtree(tmp_dir, ignore_errors=True)
            downloaded_count += 1
            print(f"[{idx}/{total}] Packaged & pruned -> {book_dir.relative_to(out_dir)}")

            if idx < total:
                time.sleep(delay)

    print(f"\nRun complete. Downloaded: {downloaded_count}, Unavailable/Failed: {failed_count}")
    return downloaded_count


# --- CLI Entrypoint ---

def main():
    parser = argparse.ArgumentParser(
        description="Single-queue Project Gutenberg fetcher (reads books.csv & auto-deletes downloaded rows)."
    )
    parser.add_argument("--csv", type=Path, default=None, help="Input queue CSV (default: books.csv)")
    parser.add_argument("--limit", type=int, default=MAX_BATCH_LIMIT, help="Max new books per run (1-10000)")
    parser.add_argument("--mode", choices=["rsync", "http"], default="rsync", help="Download engine")
    parser.add_argument("--chunk-size", type=int, default=100, help="Books per rsync checkpoint batch")
    parser.add_argument("--delay", type=float, default=2.5, help="HTTP delay in seconds (min 2.0)")
    parser.add_argument("--images", action="store_true", help="Prefer illustrated EPUB3 inside book.epub")
    parser.add_argument("--no-web-enrich", action="store_true", help="Skip Wikipedia/OpenLibrary calls")
    parser.add_argument("--keep-csv", action="store_true", help="Do not delete downloaded rows from books.csv")
    parser.add_argument("--out", type=Path, default=Path("downloads"), help="Output folder (created on demand)")
    parser.add_argument("--state-dir", type=Path, default=Path("state"), help="Folder for history.db & catalog")
    parser.add_argument("--min-free-gb", type=float, default=2.0, help="Stop safely if free disk drops below this")
    parser.add_argument("--retry-failed", action="store_true", help="Retry IDs previously marked not_found")
    parser.add_argument("--refresh-catalog", action="store_true", help="Force re-download of pg_catalog.csv.gz")
    parser.add_argument("--stats", action="store_true", help="Print history database summary")
    parser.add_argument("--export-history", action="store_true", help="Export history.db to state/history_export.csv")
    parser.add_argument("--export-website-json", action="store_true", help="Rebuild downloads/website_catalog.json")
    args = parser.parse_args()

    if not (MIN_BATCH_LIMIT <= args.limit <= MAX_BATCH_LIMIT):
        raise SystemExit(f"--limit must be between {MIN_BATCH_LIMIT} and {MAX_BATCH_LIMIT}.")

    utility_only = (args.stats or args.export_history or args.export_website_json) and args.csv is None

    db_path = args.state_dir / "history.db"
    if utility_only:
        if args.stats or args.export_history:
            if not db_path.exists():
                print("No history database yet (0 books downloaded).")
            else:
                conn = init_db(db_path)
                if args.stats:
                    print_stats(conn)
                if args.export_history:
                    export_history_csv(conn, args.state_dir / "history_export.csv")
        if args.export_website_json:
            export_website_catalog(args.out, args.out / "website_catalog.json")
        return

    csv_path = args.csv or DEFAULT_CSV
    if ensure_queue_csv(csv_path):
        print(f"Created empty queue file: {csv_path}. Add book rows to it and run fetcher.py again.")
        return

    conn = init_db(db_path)
    by_id, by_title = load_catalog(args.state_dir / "pg_catalog.csv.gz", refresh=args.refresh_catalog)
    requested, unmatched, id_to_row_indices, fieldnames, raw_rows = resolve_input_csv(csv_path, by_id, by_title)

    if not raw_rows:
        print(f"{csv_path} has no books queued. Add rows to {csv_path} and run again.")
        return

    removed_indices: set[int] = set()

    def mark_downloaded(book_ids: list[str]) -> int:
        if args.keep_csv:
            return 0
        added = 0
        for bid in book_ids:
            for ridx in id_to_row_indices.get(bid, []):
                if ridx not in removed_indices:
                    removed_indices.add(ridx)
                    added += 1
        if added > 0:
            prune_csv_file(csv_path, fieldnames, raw_rows, removed_indices)
        return added

    already_downloaded_ids, not_found_ids = get_history_sets(conn, retry_failed=args.retry_failed)
    skip_ids = already_downloaded_ids | not_found_ids

    # Auto-remove rows from books.csv that were already downloaded in past runs
    dup_ids = [b["id"] for b in requested if b["id"] in already_downloaded_ids]
    pruned_dupes = mark_downloaded(dup_ids)

    pending = [b for b in requested if b["id"] not in skip_ids]
    batch = pending[: args.limit]

    print(f"Queue CSV          : {csv_path} ({len(raw_rows)} row(s))")
    print(f"Resolved unique IDs: {len(requested)} (unmatched rows kept in CSV: {len(unmatched)})")
    print(f"Already in history : {len(dup_ids)} (auto-removed {pruned_dupes} row(s) from {csv_path})")
    print(f"Queued this run    : {len(batch)} (cap: {args.limit}, remaining in queue after run: {max(0, len(pending) - len(batch))})")
    print(f"Web enrichment     : {'OFF' if args.no_web_enrich else 'ON (Wikipedia/OpenLibrary + author cache)'}")

    if unmatched:
        preview = ", ".join(f"row {u['row']} ({u['title'] or u['id']})" for u in unmatched[:5])
        more = f" +{len(unmatched) - 5} more" if len(unmatched) > 5 else ""
        print(f"Unmatched rows     : {preview}{more}")

    if not batch:
        print("Nothing new to download.")
        return

    if args.mode == "rsync":
        dl_count = download_via_rsync(
            books=batch,
            out_dir=args.out,
            conn=conn,
            source_csv=csv_path.name,
            with_images=args.images,
            chunk_size=max(1, args.chunk_size),
            min_free_gb=args.min_free_gb,
            web_enrich=(not args.no_web_enrich),
            on_downloaded=mark_downloaded,
        )
    else:
        dl_count = download_via_http(
            books=batch,
            out_dir=args.out,
            conn=conn,
            source_csv=csv_path.name,
            with_images=args.images,
            delay=max(2.0, args.delay),
            min_free_gb=args.min_free_gb,
            web_enrich=(not args.no_web_enrich),
            on_downloaded=mark_downloaded,
        )

    if dl_count > 0:
        export_website_catalog(args.out, args.out / "website_catalog.json")

    remaining_rows = len(raw_rows) - len(removed_indices)
    print(f"Rows remaining in {csv_path}: {remaining_rows}")


if __name__ == "__main__":
    main()
