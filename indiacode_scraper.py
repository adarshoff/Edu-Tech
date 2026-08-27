#!/usr/bin/env python3
"""
India Code (indiacode.nic.in) scraper
======================================

Builds a local, resumable database of Central Acts -> Sections -> Subordinate
Legislation (Rules, Regulations, Notifications, Orders, Circulars, Ordinances,
Statutes) from https://www.indiacode.nic.in/.

WHY THIS SCRIPT EXISTS
----------------------
The full dataset is huge (thousands of Central Acts spanning 1836-present,
each with multiple sections and subordinate legislation). It cannot be
scraped in a single short session. This script is built to run for a long
time (hours/days), resume safely if interrupted, and respect the site's
robots.txt.

ROBOTS.TXT / ETIQUETTE
-----------------------
https://www.indiacode.nic.in/robots.txt disallows: /discover, /simple-search,
/statistics (and a generic /browse rule intended for a different URL
pattern than the handle-scoped browse pages this script uses, e.g.
/handle/123456789/1362/browse?type=...). It also sets Crawl-delay: 10.
This script:
  - Never touches /discover, /simple-search, or /statistics
  - Sleeps >= 10 seconds between requests (CRAWL_DELAY below)
  - Sends a descriptive User-Agent with contact info (please edit it)
  - Runs single-threaded/sequential on purpose (do not parallelize this
    against a government server)

If you plan to run this at scale, consider also emailing the contact address
listed on the India Code site (feedback-indiacode[at]gov[dot]in) to let them
know, since this is a public-service, moderately-resourced government portal.

HOW IT WORKS
------------
1. discover_acts_by_year(): walks the "browse by Act Year" listing
   (1836 -> current year) to collect every Central Act's handle URL,
   short title, act number, and enactment date.
2. parse_act_page(): fetches each act's page and extracts:
     - full metadata table (Act ID, Ministry, Department, Long Title, etc.)
     - links to the full-text PDF(s) (English/Hindi)
     - the list of Sections (title + the show-data URL for each)
     - the embedded Subordinate Legislation tables (Rules, Regulations,
       Notifications, Orders, Circulars, Ordinance, Statutes) -- these are
       already present in the act page's HTML (client-side tabs), so no
       extra request is needed for them.
3. parse_section_page(): fetches each individual Section's show-data page
   and extracts the section's full text.
4. Everything is written incrementally to a local SQLite database
   (indiacode.db) so you can Ctrl+C and resume later with --resume.

USAGE
-----
    pip install requests beautifulsoup4 lxml --break-system-packages

    # Full run, metadata + full text of every section (slow, respects delay):
    python indiacode_scraper.py --start-year 1836 --end-year 2026

    # Just build the act list + metadata first (fast-ish), skip section text:
    python indiacode_scraper.py --skip-sections

    # Resume an interrupted run:
    python indiacode_scraper.py --resume

    # Small test run:
    python indiacode_scraper.py --start-year 2023 --end-year 2024 --max-acts 5

OUTPUT
------
    indiacode.db   SQLite database with tables: acts, sections, subordinate_legislation
    Also exportable to JSON with export_to_json.py (included alongside this file)

NOTE ON HTML SELECTORS
-----------------------
The parsing below is based on directly-observed page structure (fetched and
inspected while building this script). DSpace sites occasionally tweak
templates. If a page stops parsing correctly, the FIRST thing to check is
whether the table layout / CSS classes on the live page still match what
`parse_act_page` and `parse_section_page` expect -- open one act's page in a
browser, view source, and compare. Everything you'd need to adjust is
isolated inside those two functions.
"""

import argparse
import re
import sqlite3
import sys
import time
import logging
from datetime import datetime
from urllib.parse import urljoin, urlparse, parse_qs

import requests
from bs4 import BeautifulSoup

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

BASE_URL = "https://www.indiacode.nic.in"
CENTRAL_ACTS_HANDLE = "123456789/1362"  # "Central Act Legislation" collection
CRAWL_DELAY = 10  # seconds; matches robots.txt Crawl-delay for this site
REQUEST_TIMEOUT = 30
MAX_RETRIES = 3
RETRY_BACKOFF = 15  # seconds, multiplied by attempt number

# Please put a real contact email here if you run this at any real scale.
USER_AGENT = (
    "IndiaCodeResearchBot/1.0 (+contact: your-email@example.com; "
    "personal/research use; respects robots.txt and crawl-delay)"
)

DB_PATH = "indiacode.db"

SUBORDINATE_CATEGORIES = [
    "Rules", "Regulations", "Notifications", "Orders",
    "Circulars", "Ordinance", "Statutes",
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler("scrape.log")],
)
log = logging.getLogger("indiacode")


# --------------------------------------------------------------------------
# HTTP session with polite retry/backoff
# --------------------------------------------------------------------------

session = requests.Session()
session.headers.update({"User-Agent": USER_AGENT})


def polite_get(url, **kwargs):
    """GET a URL with crawl-delay, retries, and basic error handling."""
    last_exc = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = session.get(url, timeout=REQUEST_TIMEOUT, **kwargs)
            time.sleep(CRAWL_DELAY)  # always pause, success or fail
            if resp.status_code == 200:
                return resp
            log.warning("HTTP %s for %s (attempt %d/%d)",
                        resp.status_code, url, attempt, MAX_RETRIES)
        except requests.RequestException as exc:
            last_exc = exc
            log.warning("Request error for %s: %s (attempt %d/%d)",
                        url, exc, attempt, MAX_RETRIES)
        time.sleep(RETRY_BACKOFF * attempt)
    log.error("Giving up on %s after %d attempts (%s)", url, MAX_RETRIES, last_exc)
    return None


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------

def init_db(path=DB_PATH):
    conn = sqlite3.connect(path)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS acts (
            handle TEXT PRIMARY KEY,
            url TEXT,
            short_title TEXT,
            hindi_title TEXT,
            long_title TEXT,
            act_id TEXT,
            act_number TEXT,
            act_year TEXT,
            enactment_date TEXT,
            enforcement_date TEXT,
            ministry TEXT,
            department TEXT,
            last_updated TEXT,
            pdf_url_en TEXT,
            pdf_url_hi TEXT,
            fetched_at TEXT,
            sections_done INTEGER DEFAULT 0
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS sections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            act_handle TEXT,
            section_no TEXT,
            title TEXT,
            url TEXT UNIQUE,
            text TEXT,
            fetched_at TEXT,
            FOREIGN KEY(act_handle) REFERENCES acts(handle)
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS subordinate_legislation (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            act_handle TEXT,
            category TEXT,
            year TEXT,
            description TEXT,
            hindi_description TEXT,
            file_url_en TEXT,
            file_url_hi TEXT,
            FOREIGN KEY(act_handle) REFERENCES acts(handle)
        )
    """)
    conn.commit()
    return conn


def act_already_done(conn, handle):
    row = conn.execute(
        "SELECT sections_done FROM acts WHERE handle=?", (handle,)
    ).fetchone()
    return row is not None and row[0] == 1


def upsert_act_stub(conn, handle, url, short_title, act_number, enactment_date):
    conn.execute("""
        INSERT INTO acts (handle, url, short_title, act_number, enactment_date, fetched_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(handle) DO NOTHING
    """, (handle, url, short_title, act_number, enactment_date, datetime.utcnow().isoformat()))
    conn.commit()


# --------------------------------------------------------------------------
# Step 1: discover every Central Act handle, by walking Act Year browse pages
# --------------------------------------------------------------------------

def extract_handle(href):
    """Pull the DSpace handle id (e.g. '123456789/2065') out of a URL."""
    m = re.search(r"/handle/(\d+/\d+)", href)
    return m.group(1) if m else None


def discover_acts_by_year(conn, start_year=1836, end_year=None, rpp=100):
    """
    Walk https://www.indiacode.nic.in/handle/123456789/1362/browse?type=actyear
    one year at a time, paginating with `offset` if a year has more than
    `rpp` acts. Populates the `acts` table with stub rows (handle, url,
    short_title, act_number, enactment_date) for every discovered act.
    """
    if end_year is None:
        end_year = datetime.now().year + 1

    total_found = 0
    for year in range(start_year, end_year + 1):
        offset = 0
        while True:
            url = (
                f"{BASE_URL}/handle/{CENTRAL_ACTS_HANDLE}/browse"
                f"?type=actyear&order=ASC&rpp={rpp}&value={year}&offset={offset}"
            )
            resp = polite_get(url)
            if resp is None:
                break

            soup = BeautifulSoup(resp.text, "lxml")
            rows = soup.select("table tr")
            found_this_page = 0

            for row in rows:
                link = row.find("a", href=re.compile(r"/handle/\d+/\d+"))
                if not link:
                    continue
                handle = extract_handle(link["href"])
                if not handle or handle == CENTRAL_ACTS_HANDLE:
                    continue

                cells = [td.get_text(strip=True) for td in row.find_all("td")]
                # Expected columns: Enactment Date | Act Number | Short Title | View
                enactment_date = cells[0] if len(cells) > 0 else None
                act_number = cells[1] if len(cells) > 1 else None
                short_title = cells[2] if len(cells) > 2 else link.get_text(strip=True)

                full_url = urljoin(BASE_URL, link["href"])
                upsert_act_stub(conn, handle, full_url, short_title, act_number, enactment_date)
                found_this_page += 1
                total_found += 1

            log.info("Year %s offset %s: found %d acts (running total %d)",
                      year, offset, found_this_page, total_found)

            # Look for "Showing items X to Y of Z" to decide whether to paginate
            m = re.search(r"Showing items (\d+) to (\d+) of (\d+)", resp.text)
            if not m or found_this_page == 0:
                break
            shown_to, total = int(m.group(2)), int(m.group(3))
            if shown_to >= total:
                break
            offset += rpp

    log.info("Discovery complete: %d Central Acts found across %d-%d",
              total_found, start_year, end_year)


# --------------------------------------------------------------------------
# Step 2: parse each act's page (metadata, PDF links, sections, subordinate leg.)
# --------------------------------------------------------------------------

def parse_act_page(conn, handle, url):
    resp = polite_get(url)
    if resp is None:
        return None
    soup = BeautifulSoup(resp.text, "lxml")

    meta = {}
    # The metadata is rendered as a two-column table: label | value
    for row in soup.select("table tr"):
        cells = row.find_all("td")
        if len(cells) == 2:
            label = cells[0].get_text(strip=True).rstrip(":")
            value = cells[1].get_text(strip=True)
            if label:
                meta[label] = value

    # Full text PDF links: usually the first links pointing at /bitstream/
    pdf_links = soup.find_all("a", href=re.compile(r"/bitstream/"))
    pdf_en, pdf_hi = None, None
    for a in pdf_links:
        href = urljoin(BASE_URL, a["href"])
        text = a.get_text(strip=True)
        if re.search(r"[\u0900-\u097F]", text):  # Devanagari => Hindi title
            pdf_hi = pdf_hi or href
        else:
            pdf_en = pdf_en or href

    conn.execute("""
        UPDATE acts SET
            hindi_title=?, long_title=?, act_id=?, act_year=?,
            enforcement_date=?, ministry=?, department=?, last_updated=?,
            pdf_url_en=?, pdf_url_hi=?, fetched_at=?
        WHERE handle=?
    """, (
        meta.get("Hindi Title"), meta.get("Long Title"), meta.get("Act ID"),
        meta.get("Act Year"), meta.get("Enforcement Date"), meta.get("Ministry"),
        meta.get("Department"), meta.get("Last Updated"),
        pdf_en, pdf_hi, datetime.utcnow().isoformat(), handle,
    ))
    conn.commit()

    # Section links: /show-data?...sectionId=...
    section_links = soup.find_all("a", href=re.compile(r"/show-data\?"))
    sections = []
    seen_urls = set()
    for a in section_links:
        href = urljoin(BASE_URL, a["href"])
        if href in seen_urls:
            continue
        seen_urls.add(href)
        title = a.get_text(strip=True)
        qs = parse_qs(urlparse(href).query)
        section_no = qs.get("sectionno", [None])[0]
        sections.append((section_no, title, href))

    # Subordinate legislation: tables following a heading matching one of
    # SUBORDINATE_CATEGORIES (Rules, Regulations, Notifications, ...).
    # These tables are already embedded in the page HTML.
    for category in SUBORDINATE_CATEGORIES:
        heading = soup.find(string=re.compile(rf"^\s*{category}\s*$"))
        if not heading:
            continue
        table = heading.find_next("table")
        if not table:
            continue
        for row in table.find_all("tr")[1:]:  # skip header row
            cells = row.find_all("td")
            if len(cells) < 4:
                continue
            year_txt = cells[0].get_text(strip=True)
            desc = cells[1].get_text(strip=True)
            hindi_desc = cells[2].get_text(strip=True) if len(cells) > 2 else None
            file_links = row.find_all("a", href=True)
            file_en = urljoin(BASE_URL, file_links[0]["href"]) if len(file_links) > 0 else None
            file_hi = urljoin(BASE_URL, file_links[1]["href"]) if len(file_links) > 1 else None
            if not (year_txt or desc):
                continue
            conn.execute("""
                INSERT INTO subordinate_legislation
                    (act_handle, category, year, description, hindi_description, file_url_en, file_url_hi)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (handle, category, year_txt, desc, hindi_desc, file_en, file_hi))
    conn.commit()

    return sections


# --------------------------------------------------------------------------
# Step 3: parse each section's full text
# --------------------------------------------------------------------------

def parse_section_page(url):
    resp = polite_get(url)
    if resp is None:
        return None
    soup = BeautifulSoup(resp.text, "lxml")

    # The section text typically lives in the main content area. We grab the
    # largest text block inside the primary content container and strip
    # obvious nav/header/footer boilerplate. Adjust the selector below if the
    # live page structure differs from what was observed while building this.
    content = soup.select_one("#content") or soup.select_one(".ds-static-div") or soup.body
    if content is None:
        return None

    # Remove nav/header/footer/script/style noise
    for tag in content.select("nav, header, footer, script, style"):
        tag.decompose()

    text = content.get_text("\n", strip=True)
    return text


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------

def run(start_year, end_year, resume, max_acts, skip_sections):
    conn = init_db()

    if not resume:
        log.info("Discovering Central Acts (Act Year browse, %s-%s)...", start_year, end_year)
        discover_acts_by_year(conn, start_year, end_year)
    else:
        log.info("Resuming: skipping discovery, using existing acts table.")

    rows = conn.execute(
        "SELECT handle, url FROM acts WHERE sections_done = 0 ORDER BY handle"
    ).fetchall()

    if max_acts:
        rows = rows[:max_acts]

    log.info("Processing %d acts...", len(rows))

    for i, (handle, url) in enumerate(rows, 1):
        log.info("[%d/%d] Act %s -> %s", i, len(rows), handle, url)
        sections = parse_act_page(conn, handle, url)
        if sections is None:
            continue

        if not skip_sections:
            for section_no, title, section_url in sections:
                existing = conn.execute(
                    "SELECT id FROM sections WHERE url=?", (section_url,)
                ).fetchone()
                if existing:
                    continue
                text = parse_section_page(section_url)
                conn.execute("""
                    INSERT INTO sections (act_handle, section_no, title, url, text, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (handle, section_no, title, section_url, text, datetime.utcnow().isoformat()))
                conn.commit()

        conn.execute("UPDATE acts SET sections_done=1 WHERE handle=?", (handle,))
        conn.commit()

    log.info("Done. Database at %s", DB_PATH)


def main():
    ap = argparse.ArgumentParser(description="Scrape India Code Central Acts into a local database.")
    ap.add_argument("--start-year", type=int, default=1836)
    ap.add_argument("--end-year", type=int, default=None)
    ap.add_argument("--resume", action="store_true", help="Skip discovery, continue processing existing acts table")
    ap.add_argument("--max-acts", type=int, default=None, help="Limit number of acts processed (testing)")
    ap.add_argument("--skip-sections", action="store_true", help="Only collect act-level metadata, skip per-section text")
    args = ap.parse_args()

    run(args.start_year, args.end_year, args.resume, args.max_acts, args.skip_sections)


if __name__ == "__main__":
    main()