#!/usr/bin/env python3
"""
GT Machine Job Scraper
======================
Discovers careers pages and scrapes jobs for companies stored in Supabase.
Works against two tables:
  - companies (machine list)
  - vc_portfolio_companies (VC list, manually imported from Crunchbase)

Usage:
    python job_scraper.py --all                          # both tables: discover + scrape
    python job_scraper.py --discover                     # discover careers pages (both tables)
    python job_scraper.py --scrape                       # scrape jobs (both tables)
    python job_scraper.py --table companies --discover   # discover for machine list only
    python job_scraper.py --table vc --discover          # discover for VC list only
    python job_scraper.py --table vc --scrape            # scrape jobs for VC list only
    python job_scraper.py --company <uuid>               # rescan one company (companies table)
    python job_scraper.py --table vc --company 123       # rescan one company (vc table)

Supabase prerequisites:
    - vc_portfolio_companies must have: careers_url, ats_type, ats_slug, last_scraped columns
    - vc_jobs table for VC job inserts
    - jobs table for companies job inserts
    - RLS disabled (or service-role key) on all target tables
    - jobs.engagement_type and vc_jobs.engagement_type (nullable text) store
      perm / fractional / interim / contract. If the column is missing the scraper
      omits it and continues. See migrations/20261202_jobs_engagement_type.sql.
"""

import argparse
import json
import logging
import os
import re
import signal
import threading
import time
from datetime import UTC, datetime
from typing import Optional
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from env_loader import load_local_env

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# ----------------------------------------------------------------
# SUPABASE CONFIG
# ----------------------------------------------------------------

load_local_env()

SUPABASE_URL = os.environ.get(
    "SUPABASE_URL",
    "https://jhreeyesdtnmanolmjqu.supabase.co/rest/v1",
)
SUPABASE_KEY = os.environ.get(
    "SUPABASE_KEY",
    "",  # set via env var or GitHub Secret
)

# ----------------------------------------------------------------
# MAKE.COM ENRICHMENT CHAINING
# ----------------------------------------------------------------
# After a scrape, kick off enrichment in Make so the pipeline runs as one flow
# (scrape -> company enrich -> contact enrich) instead of on a disconnected
# schedule. Opt-in: only fires when MAKE_API_KEY is set (the GitHub Actions
# secret), so local/manual runs are unaffected.

MAKE_API_KEY = os.environ.get("MAKE_API_KEY", "")
MAKE_API_BASE = os.environ.get("MAKE_API_BASE", "https://us1.make.com/api/v2")
# Scenarios run in order after a scrape. Both must be ACTIVE in Make to run via API.
#   4661650 = "S10: Apollo Org Enrichment"  (companies: funding / investors)
#   4657611 = "contact enrichment"          (people: title/company + job changes)
ENRICH_CHAIN = [
    (4661650, "S10 company enrichment"),
    (4657611, "contact enrichment"),
]

HEADERS_BROWSER = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/121.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def sb_headers(prefer: str = "return=minimal") -> dict:
    return {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": prefer,
    }


# ----------------------------------------------------------------
# SUPABASE HELPERS
# ----------------------------------------------------------------

def sb_get(table: str, params: dict, limit: int = 1000) -> list[dict]:
    """GET rows from a Supabase table with query params as filters. Paginates automatically."""
    url = f"{SUPABASE_URL}/{table}"
    all_rows = []
    offset = 0
    while True:
        params["limit"] = limit
        params["offset"] = offset
        try:
            resp = requests.get(url, headers=sb_headers(), params=params, timeout=15)
            resp.raise_for_status()
            batch = resp.json() if resp.text else []
        except Exception as e:
            log.error(f"Supabase GET {table} failed: {e}")
            break
        if not batch:
            break
        all_rows.extend(batch)
        if len(batch) < limit:
            break
        offset += limit
    return all_rows


# Tables this process has learned do not have engagement_type yet. After the first
# rejection, later writes omit the column so a missing migration cannot fail the scrape.
_TABLES_MISSING_ENGAGEMENT_TYPE: set[str] = set()


def _error_text(exc: BaseException, resp) -> str:
    parts = []
    if resp is not None:
        text = getattr(resp, "text", None)
        if isinstance(text, str) and text:
            parts.append(text)
    response = getattr(exc, "response", None)
    if response is not None and response is not resp:
        text = getattr(response, "text", None)
        if isinstance(text, str) and text:
            parts.append(text)
    parts.append(str(exc))
    return "\n".join(parts)


def _missing_engagement_column(body: str) -> bool:
    """True only for a schema-cache / undefined-column error about engagement_type.

    A generic failure that happens to echo the request body must not qualify, or
    we would drop the label for the rest of the run.
    """
    text = (body or "").lower()
    if "engagement_type" not in text:
        return False
    return any(token in text for token in ("pgrst204", "42703", "schema cache", "does not exist"))


def _without_engagement(data: dict) -> dict:
    return {key: value for key, value in data.items() if key != "engagement_type"}


def _payload_respecting_schema(table: str, data: dict) -> dict:
    if table in _TABLES_MISSING_ENGAGEMENT_TYPE and "engagement_type" in data:
        return _without_engagement(data)
    return data


def _note_missing_engagement_column(table: str) -> None:
    if table in _TABLES_MISSING_ENGAGEMENT_TYPE:
        return
    _TABLES_MISSING_ENGAGEMENT_TYPE.add(table)
    log.warning(
        f"Supabase table {table} has no engagement_type column. "
        "This run will omit it and keep scraping. Apply "
        "migrations/20261202_jobs_engagement_type.sql before fractional, interim, "
        "and contract roles can be filtered downstream."
    )


def sb_patch(table: str, filters: dict, data: dict) -> bool:
    """PATCH (update) rows matching filters."""
    url = f"{SUPABASE_URL}/{table}"
    filter_parts = [f"{k}=eq.{v}" for k, v in filters.items()]
    full_url = f"{url}?{'&'.join(filter_parts)}" if filter_parts else url
    payload = _payload_respecting_schema(table, data) if isinstance(data, dict) else data
    resp = None
    try:
        resp = requests.patch(full_url, json=payload, headers=sb_headers(), timeout=15)
        resp.raise_for_status()
        return True
    except Exception as e:
        if (
            isinstance(payload, dict)
            and "engagement_type" in payload
            and _missing_engagement_column(_error_text(e, resp))
        ):
            _note_missing_engagement_column(table)
            try:
                resp = requests.patch(
                    full_url, json=_without_engagement(payload), headers=sb_headers(), timeout=15,
                )
                resp.raise_for_status()
                return True
            except Exception as retry_error:
                log.error(f"Supabase PATCH {table} failed: {retry_error}")
                return False
        log.error(f"Supabase PATCH {table} failed: {e}")
        return False


def sb_patch_where(table: str, params: dict, data: dict) -> int:
    """PATCH rows matching raw query params. Unlike sb_patch, the param VALUES carry their
    own operator (e.g. {"last_seen": "lt.2026-..."}), so range/list filters work. Returns
    the number of rows updated, or -1 on failure."""
    url = f"{SUPABASE_URL}/{table}"
    try:
        resp = requests.patch(
            url, params=params, json=data,
            headers=sb_headers("return=representation"), timeout=15,
        )
        resp.raise_for_status()
        rows = resp.json() if resp.text else []
        return len(rows)
    except Exception as e:
        log.error(f"Supabase PATCH-where {table} failed: {e}")
        return -1


def sb_upsert(table: str, data: dict | list[dict]) -> bool:
    """POST with upsert (merge on conflict)."""
    url = f"{SUPABASE_URL}/{table}"
    try:
        resp = requests.post(
            url, json=data,
            headers=sb_headers("resolution=merge-duplicates,return=minimal"),
            timeout=15,
        )
        resp.raise_for_status()
        return True
    except Exception as e:
        log.error(f"Supabase UPSERT {table} failed: {e}")
        return False


def sb_insert(table: str, data: dict) -> bool:
    url = f"{SUPABASE_URL}/{table}"
    payload = _payload_respecting_schema(table, data) if isinstance(data, dict) else data
    resp = None
    try:
        resp = requests.post(url, json=payload, headers=sb_headers(), timeout=15)
        resp.raise_for_status()
        return True
    except Exception as e:
        if (
            isinstance(payload, dict)
            and "engagement_type" in payload
            and _missing_engagement_column(_error_text(e, resp))
        ):
            _note_missing_engagement_column(table)
            try:
                resp = requests.post(
                    url, json=_without_engagement(payload), headers=sb_headers(), timeout=15,
                )
                resp.raise_for_status()
                return True
            except Exception as retry_error:
                log.debug(f"Supabase INSERT {table} failed: {retry_error}")
                return False
        log.debug(f"Supabase INSERT {table} failed: {e}")
        return False


def log_write_failure(action: str, table: str, context: str):
    log.error(f"Supabase {action} failed for {table}: {context}")


# ----------------------------------------------------------------
# TARGET TITLES
# ----------------------------------------------------------------

TARGET_TITLES = [
    "CFO",
    "Chief of Staff",
    "COO",
    "CRO",
    "Director of Finance",
    "Director of Technical Accounting",
    "Head of Accounting Operations",
    "Head of Finance",
    "Head of Finance and Operations",
    "Head of FP&A",
    "Head of Operations",
    "Head of Operations and Finance",
    "Head of Ops and Finance",
    "Head of Revenue Cycle Management",
    "Head of Strategic Finance",
    "SVP of Finance",
    "SVP of Finance and Operations",
    "SVP of Operations",
    "Vice President of Revenue Operations",
    "VP of Operations",
]

MIN_SALARY = 200_000


def title_matches(title: str) -> bool:
    t = (title or "").lower().strip()
    if len(t) > 100:
        return False
    junk = [
        "cookie", "privacy policy", "gdpr", "javascript:", "visit site",
        "read more", "learn more", "sign up", "log in", "subscribe",
    ]
    if any(p in t for p in junk):
        return False

    # Seniority and function are separated by a space ("Director of Finance"),
    # a comma ("Director, Finance"), or a slash. ATS platforms use all three, and
    # requiring whitespace silently dropped every comma-form title.
    sep = r"(?:\s*[,/]\s*|\s+)(?:of\s+)?"

    patterns = [
        # C-suite
        r"\bcfo\b", r"\bcoo\b", r"\bcro\b", r"\bcao\b",
        r"\bchief of staff\b",
        r"\bchief financial officer\b",
        r"\bchief operating officer\b",
        r"\bchief revenue officer\b",
        r"\bchief accounting officer\b",
        # VP / SVP level
        r"\b(vp|vice president)" + sep + r"(finance|accounting|operations|ops|"
        r"revenue operations|rev ops|business operations|fp&a|"
        r"financial planning|strategic finance|corporate development)\b",
        r"\b(svp|senior vice president)" + sep + r"(finance|accounting|"
        r"operations|ops|finance and operations)\b",
        # Director level. "sr." is as common as "senior" in ATS titles.
        r"\b(?:sr\.?|senior)?\s*director" + sep + r"(finance|accounting|"
        r"technical accounting|business operations|operations|ops|fp&a|"
        r"financial planning|strategic finance|revenue operations|rev ops|"
        r"corporate development)\b",
        # Function-first word order: "Finance Director", "Finance Manager" is
        # deliberately NOT included - manager level is below the target band.
        r"\b(finance|accounting|operations|fp&a|strategic finance)\s+director\b",
        # Head of
        r"\bhead of" + sep + r"(finance|accounting|accounting operations|"
        r"operations|ops|fp&a|strategic finance|revenue cycle|"
        r"revenue cycle management|corporate development|event operations|"
        r"marketplace operations|business operations|financial operations|"
        r"finance and operations|ops and finance)\b",
        # Controller
        r"\bcontroller\b",
        # Strategic finance (standalone title)
        r"^strategic finance$",
    ]
    return any(re.search(p, t) for p in patterns)


# A title can match the target patterns above and still be the wrong thing: a role selling
# services TO a finance leader, a consulting-firm posting, or a marketing page that merely
# mentions "CFO". title_matches asks "does this look like our band"; this asks "is it
# actually a job at a company we would place into". Both must pass.
# "fractional" used to be blocked here. It is an engagement signal now (see
# classify_engagement), not a vendor block. consultant / consulting / advisory /
# outsourced still are, so "Fractional CFO Consultant" stays out.
DISQUALIFYING_TITLE_PATTERNS = [
    # Vendors and service providers. Their whole business is being the outsourced CFO,
    # so their pages are full of target-looking words that are never a hire.
    r"\bsolutions?\b",
    r"\bconsultants?\b",
    r"\bconsulting\b",
    r"\badvisory\b",
    r"\boutsourced\b",
    r"\bbookkeeping\b",
    r"\bcfo support\b",
    # Sales roles that sell to the office of the CFO.
    r"\baccount executive\b",
    r"\baccount manager\b",
    r"\bpartnerships?\b",
    r"\bbusiness development\b",
    r"\bsales\b",
    # Out of scope by function.
    r"\blegal\b",
    r"\bcounsel\b",
    # Marketing / directory pages, not postings: "For Accounting & CFO Firms".
    r"^for\s",
    r"\bfirms\b",
    r"\bagencies\b",
]


def title_disqualified(title: str) -> bool:
    """True when a title that passed title_matches() is still not a real target role."""
    t = (title or "").lower().strip()
    return any(re.search(p, t) for p in DISQUALIFYING_TITLE_PATTERNS)


# Stored on jobs.engagement_type / vc_jobs.engagement_type. Downstream perm workflows
# keep rows where the value is null or "perm", and the fractional view reads the
# other three. Part-time and temporary stay "perm": they were already kept inside
# the same seniority band, and this change does not open a new bucket for them.
ENGAGEMENT_PERM = "perm"
ENGAGEMENT_FRACTIONAL = "fractional"
ENGAGEMENT_INTERIM = "interim"
ENGAGEMENT_CONTRACT = "contract"
NON_PERM_ENGAGEMENTS = (ENGAGEMENT_FRACTIONAL, ENGAGEMENT_INTERIM, ENGAGEMENT_CONTRACT)

_TITLE_FRACTIONAL_RE = re.compile(r"\bfractional\b", re.I)
_TITLE_INTERIM_RE = re.compile(r"\binterim\b", re.I)
# Singular "contract" / "contractor". Plural "contracts" is a function
# ("Head of Contracts"), not an engagement, so it is not a signal.
_TITLE_CONTRACT_RE = re.compile(r"\b(?:contractor|contract)\b", re.I)


def engagement_from_title(title: str) -> Optional[str]:
    """Fractional, interim, or contract when the title says so. Otherwise None."""
    text = title or ""
    if _TITLE_FRACTIONAL_RE.search(text):
        return ENGAGEMENT_FRACTIONAL
    if _TITLE_INTERIM_RE.search(text):
        return ENGAGEMENT_INTERIM
    if _TITLE_CONTRACT_RE.search(text):
        return ENGAGEMENT_CONTRACT
    return None


def map_employment_type(raw: str) -> Optional[str]:
    """Map an ATS employment-type string onto the engagement set.

    Returns None when the string carries no recognized signal. Part-time,
    temporary, and intern are recognized and stay perm-equivalent: those
    postings already survive the seniority filter, and they are not the
    fractional / interim / contract set downstream will split out.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
    text = text.replace("_", " ").replace("-", " ")
    text = re.sub(r"\s+", " ", text).lower().strip()
    text = text.replace("fulltime", "full time").replace("parttime", "part time")
    if re.search(r"\bfractional\b", text):
        return ENGAGEMENT_FRACTIONAL
    if re.search(r"\binterim\b", text):
        return ENGAGEMENT_INTERIM
    if re.search(r"\b(?:contractors?|contracting|contract|freelance|freelancer|fixed term)\b", text):
        return ENGAGEMENT_CONTRACT
    if re.search(
        r"\b(?:full time|permanent|regular|employee|fte|direct hire|salaried)\b",
        text,
    ):
        return ENGAGEMENT_PERM
    if re.search(
        r"\b(?:part time|temporary|temp|intern|internship|casual|seasonal|volunteer)\b",
        text,
    ):
        return ENGAGEMENT_PERM
    return None


def classify_engagement(title: str, employment_type: str = "") -> str:
    """Combine the title and the ATS employment type.

    The title wins. A posting titled "Fractional CFO" stays fractional when the
    ATS calls it part-time or contract. No signal at all defaults to perm.
    """
    from_title = engagement_from_title(title)
    if from_title:
        return from_title
    mapped = map_employment_type(employment_type)
    if mapped:
        return mapped
    return ENGAGEMENT_PERM


def location_status(location: str) -> str:
    """"us", "non_us", or "unknown". Blank is unknown, NOT us — a posting whose location
    failed to parse must not be silently treated as American."""
    if not location or not str(location).strip():
        return "unknown"
    loc = str(location).lower()
    non_us = [
        "london", " uk", "united kingdom", "england", "canada", "toronto",
        "vancouver", "india", "bangalore", "bengaluru", "mumbai", "hyderabad",
        "australia", "sydney", "melbourne", "germany", "berlin", "france",
        "paris", "singapore", "hong kong", "mexico", "brazil", "netherlands",
        "amsterdam", "sweden", "stockholm", "ireland", "dublin", "israel",
        "tel aviv", "spain", "madrid", "barcelona", "poland", "warsaw",
        "japan", "tokyo", "korea", "seoul", "china", "beijing", "shanghai",
    ]
    return "non_us" if any(kw in loc for kw in non_us) else "us"


def is_us_location(location: str) -> bool:
    """Back-compat wrapper. Unknown locations are allowed through rather than dropped —
    dropping them would silently delete most of the feed. They are flagged instead:
    the location is persisted (Change 4) so an unparsed location is visible, not invisible."""
    return location_status(location) != "non_us"


_HOURLY_RE = re.compile(r"(?:per\s+hour|\bhourly\b|\ban\s+hour\b|/hour\b|/hr\b)", re.I)
_DAILY_RE = re.compile(r"(?:per\s+day|\bdaily\b|day\s+rate|per\s+diem|/day\b)", re.I)
_WEEKLY_RE = re.compile(r"(?:per\s+week|\bweekly\b|/week\b)", re.I)
_MONTHLY_RE = re.compile(
    r"(?:per\s+month|per\s+mo\b|\bmonthly\b|\ba\s+month\b|\bretainer\b|/month\b|/mo\b)",
    re.I,
)
_ANNUAL_RE = re.compile(
    r"(?:per\s+year|per\s+annum|\bannual(?:ly|ized)?\b|\ba\s+year\b|\byearly\b|/year\b|/yr\b)",
    re.I,
)


def compensation_period(salary_text: str) -> str:
    """annual, hourly, daily, weekly, monthly, or unspecified.

    An explicit annual marker wins when the text also mentions another period
    ("$200,000 per year or $100/hour"), so the $200k floor still applies to
    the annual figure. A day rate, hourly rate, weekly rate, or monthly
    retainer with no annual marker is not an annual salary.
    """
    text = str(salary_text or "")
    if not text.strip():
        return "unspecified"
    if _ANNUAL_RE.search(text):
        return "annual"
    if _HOURLY_RE.search(text):
        return "hourly"
    if _DAILY_RE.search(text):
        return "daily"
    if _WEEKLY_RE.search(text):
        return "weekly"
    if _MONTHLY_RE.search(text):
        return "monthly"
    return "unspecified"


def salary_qualifies(salary_text: str, engagement_type: str = ENGAGEMENT_PERM) -> bool:
    """$200k floor for annual (or unspecified numeric) salaries on perm roles.

    Hourly, daily, weekly, and monthly amounts are not compared to that floor.
    Fractional, interim, and contract roles are not dropped by it either: their
    posted pay is often a retainer or day rate, and a number under $200k must
    not throw the role away.
    """
    if engagement_type in NON_PERM_ENGAGEMENTS:
        return True
    if not salary_text or not str(salary_text).strip():
        return True
    if compensation_period(salary_text) in ("hourly", "daily", "weekly", "monthly"):
        return True
    text = str(salary_text).replace(",", "").lower()
    matches = re.findall(r"\$?(\d+(?:\.\d+)?)([km]?)", text)
    values = []
    for num_str, suffix in matches:
        val = float(num_str)
        if suffix == "k":
            val *= 1_000
        elif suffix == "m":
            val *= 1_000_000
        if val >= 10_000:
            values.append(int(val))
    if not values:
        return True
    # Qualify on the TOP of the posted band. Requiring the minimum to clear the bar
    # dropped bands that cross it ("$175K – $200K", "$194K – $227K") — measured
    # 2026-09-14, that was 27% of genuine target roles. Single values are unchanged.
    return max(values) >= MIN_SALARY


# ----------------------------------------------------------------
# URL / HTTP HELPERS
# ----------------------------------------------------------------

def safe_get(url: str, timeout: int = 15) -> Optional[requests.Response]:
    try:
        resp = requests.get(url, headers=HEADERS_BROWSER, timeout=timeout, allow_redirects=True)
        resp.raise_for_status()
        return resp
    except Exception as e:
        # WARNING (not debug) so ATS fetch failures — 403 (IP block) / 429 (rate limit) /
        # timeout — are visible in the run log instead of silently becoming "0 jobs".
        log.warning(f"GET {url} failed: {e}")
        return None


def get_domain(url: str) -> str:
    return urlparse(url).netloc.removeprefix("www.")


def url_is_live(url: str, timeout: int = 8) -> bool:
    """Return False only if the URL is definitively gone (HTTP 404/410).
    Fail-open on everything else (timeouts, bot-blocks, 5xx, redirects) so we
    never drop a real posting that simply doesn't like our request."""
    if not url:
        return False
    try:
        resp = requests.head(url, headers=HEADERS_BROWSER, timeout=timeout, allow_redirects=True)
        if resp.status_code == 405:  # HEAD not allowed — confirm with GET
            resp = requests.get(url, headers=HEADERS_BROWSER, timeout=timeout, allow_redirects=True)
        return resp.status_code not in (404, 410)
    except Exception:
        return True


# A careers URL that answers 404/410 on this many separate scrape runs is treated as
# moved for good: it gets cleared so weekly discovery hunts for the company's new page.
# Bot-blocks, timeouts and 5xx never count as strikes (url_is_live fails open).
DEAD_BOARD_STRIKES = 3


def _board_probe_url(co: dict) -> str:
    """The URL whose liveness proves the board is really gone. For Greenhouse and
    Lever that is the ATS API endpoint the scraper actually reads — a company's
    marketing page can stay alive long after its board slug dies."""
    ats, slug = co.get("ats_type"), co.get("ats_slug")
    if ats == "greenhouse" and slug:
        return f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs"
    if ats == "lever" and slug:
        return f"https://api.lever.co/v0/postings/{slug}?mode=json"
    return co.get("careers_url") or ""


def _record_dead_board(tbl: str, co: dict, name: str, careers_url: str):
    """Called when a company's board returned zero jobs. Without this, a company that
    moves its board (new ATS, new slug) returns zero jobs forever — discovery only
    ever looks at companies with NO stored careers_url.

    Requires a careers_fail_streak int column on the table (see the PR that added
    this). If the column is missing, the read/write here fails loudly in the log and
    the scrape run continues unchanged."""
    probe = _board_probe_url(co) or careers_url
    if url_is_live(probe):
        return
    row = sb_get(tbl, {"id": f"eq.{co.get('id')}", "select": "careers_fail_streak"})
    strikes = ((row[0].get("careers_fail_streak") if row else 0) or 0) + 1
    if strikes >= DEAD_BOARD_STRIKES:
        payload = {"careers_url": None, "ats_type": None, "ats_slug": None,
                   "careers_fail_streak": 0}
        log.info(f"  {name}: board dead ({strikes} strikes) — cleared for re-discovery: {probe}")
    else:
        payload = {"careers_fail_streak": strikes}
        log.info(f"  {name}: board 404s (strike {strikes}/{DEAD_BOARD_STRIKES}): {probe}")
    if not sb_patch(tbl, {"id": co.get("id")}, payload):
        log_write_failure("PATCH", tbl, f"company={name} dead-board strikes={strikes}")


# ----------------------------------------------------------------
# CAREERS PAGE DETECTION
# ----------------------------------------------------------------

CAREERS_PATHS = [
    "/careers", "/jobs", "/open-roles", "/work-with-us", "/join-us",
    "/join", "/hiring", "/openings", "/company/careers", "/about/careers",
    "/careers/", "/jobs/", "/work-here", "/careers/open-positions",
]

# Path segments that are part of Greenhouse's own URL structure, never a board
# slug. Without this guard, "boards.greenhouse.io/embed/job_board?for=acme"
# captured "embed" as the slug and every later request 404'd.
ATS_RESERVED_SLUGS = {"embed", "job_board", "jobs", "job", "boards", "board"}

ATS_PATTERNS = [
    # The embed form must be tried BEFORE the generic boards.greenhouse.io
    # pattern, otherwise the generic one matches first and captures "embed".
    ("greenhouse", r"greenhouse\.io/embed/job_board\?for=([^&\s\"']+)", 1),
    ("greenhouse", r"boards\.greenhouse\.io/([^/\s\"'?#]+)", 1),
    ("greenhouse", r"job-boards\.greenhouse\.io/([^/\s\"'?#]+)", 1),
    ("lever", r"jobs\.lever\.co/([^/\s\"'?#]+)", 1),
    ("ashby", r"jobs\.ashbyhq\.com/([^/\s\"'?#]+)", 1),
    ("workday", r"([a-zA-Z0-9-]+)\.wd\d+\.myworkdayjobs\.com", 1),
    ("bamboohr", r"([a-zA-Z0-9-]+)\.bamboohr\.com/careers", 1),
    ("rippling", r"app\.rippling\.com/jobs/([^/\s\"'?#]+)", 1),
    ("smartrec", r"careers\.smartrecruiters\.com/([^/\s\"'?#]+)", 1),
    ("jobvite", r"jobs\.jobvite\.com/([^/\s\"'?#]+)", 1),
    ("breezy", r"([a-zA-Z0-9-]+)\.breezy\.hr/p/", 1),
    ("dover", r"app\.dover\.com/apply/([^/\s\"'?#]+)", 1),
    ("wellfound", r"wellfound\.com/company/([^/\s\"'?#]+)/jobs", 1),
]


def detect_ats(html: str, base_url: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
    content = html + " " + base_url
    for ats_type, pattern, group in ATS_PATTERNS:
        for m in re.finditer(pattern, content, re.IGNORECASE):
            slug = m.group(group).rstrip("/").lower() if m.lastindex and group <= m.lastindex else None
            # A reserved segment means we matched Greenhouse's own URL scaffolding,
            # not a company board. Keep scanning: the real slug usually appears
            # elsewhere on the page (e.g. in the embed's ?for= parameter).
            if slug in ATS_RESERVED_SLUGS:
                continue
            if ats_type == "greenhouse":
                direct = f"https://boards.greenhouse.io/{slug}"
            elif ats_type == "lever":
                direct = f"https://jobs.lever.co/{slug}"
            elif ats_type == "ashby":
                direct = f"https://jobs.ashbyhq.com/{slug}"
            else:
                direct = None
            return ats_type, slug, direct
    return None, None, None


def _careers_link_from_soup(soup: BeautifulSoup, base: str) -> Optional[str]:
    """Find a careers/jobs link in parsed page HTML. Shared by the static homepage
    scan and the Playwright fallback so both paths apply identical rules."""
    careers_kw = ["career", "job", "hiring", "join us", "work with us", "open role"]
    for link in soup.find_all("a", href=True):
        href = link["href"].lower()
        link_text = link.get_text().lower()
        if any(kw in href or kw in link_text for kw in careers_kw):
            full_url = urljoin(base, link["href"])
            if any(s in full_url for s in ["linkedin", "twitter", "facebook", "instagram"]):
                continue
            return full_url
    return None


def find_careers_url(company_domain: str) -> Optional[str]:
    if not company_domain:
        return None
    base = f"https://{company_domain}"

    # Try common paths
    for path in CAREERS_PATHS:
        url = base + path
        resp = safe_get(url, timeout=8)
        if resp and resp.status_code == 200 and len(resp.text) > 300:
            soup = BeautifulSoup(resp.text, "lxml")
            text = soup.get_text().lower()
            job_signals = [
                "open role", "open position", "join our team",
                "job opening", "career opportunity", "we're hiring",
                "apply now", "view openings",
            ]
            if any(sig in text for sig in job_signals):
                return url
            ats_type, slug, direct = detect_ats(resp.text, url)
            if ats_type:
                return direct or url

    # Scan homepage for careers links
    resp = safe_get(base, timeout=10)
    if resp:
        hit = _careers_link_from_soup(BeautifulSoup(resp.text, "lxml"), base)
        if hit:
            return hit

    # Last resort: the site bot-blocks plain HTTP (403/429) or renders its nav
    # client-side, so the static passes above saw nothing. Render the homepage the
    # same way scrape_generic does and re-run both detections on what a browser sees.
    # A direct board URL from detect_ats is preferred: it is plain-fetchable, so the
    # caller's ATS-detection re-fetch fills ats_type/ats_slug normally.
    try:
        for html in _render_careers_page(base):
            ats_type, slug, direct = detect_ats(html, base)
            if direct:
                return direct
            hit = _careers_link_from_soup(BeautifulSoup(html, "lxml"), base)
            if hit:
                return hit
    except ImportError:
        log.debug("Playwright not installed, skipping discovery JS fallback")
    except Exception as e:
        log.debug(f"Discovery Playwright fallback failed for {base}: {e}")
    return None


# ----------------------------------------------------------------
# ATS SCRAPERS
# ----------------------------------------------------------------

def _job_field(value) -> str:
    """Coerce a job field to text. A missing key and JSON null are both blank.

    dict.get(key, "") still returns None when the key is present and null, and
    .strip() on that None crashed the Built Greenhouse board (run 37524335070).
    """
    if value is None:
        return ""
    return str(value).strip()


def _job_record(title, location, url, salary_text="", employment_type="") -> dict:
    return {
        "title": _job_field(title),
        "location": _job_field(location),
        "url": _job_field(url),
        "salary_text": _job_field(salary_text),
        "employment_type": _job_field(employment_type),
    }


def _employment_strings(value) -> list[str]:
    """Flatten a string, id/label object, or list into candidate employment texts."""
    if isinstance(value, dict):
        texts = []
        for key in ("label", "name", "value", "id"):
            texts.extend(_employment_strings(value.get(key)))
        return texts
    if isinstance(value, list):
        texts = []
        for item in value:
            texts.extend(_employment_strings(item))
        return texts
    text = _job_field(value)
    return [text] if text else []


def _pick_employment_type(*values) -> str:
    """First non-perm signal, else the first value that maps to perm, else blank.

    Unrecognized strings are ignored so a department name in a loose `type`
    field cannot become the engagement.
    """
    seen: list[str] = []
    for value in values:
        for text in _employment_strings(value):
            if text not in seen:
                seen.append(text)
    for text in seen:
        if map_employment_type(text) in NON_PERM_ENGAGEMENTS:
            return text
    for text in seen:
        if map_employment_type(text) == ENGAGEMENT_PERM:
            return text
    return ""


# Greenhouse has no standard employment field on the public board. Companies put
# it in metadata under names like "Employment Type" (Full-time, Contract, Regular)
# and sometimes also "Time Type" (Full time). Workplace Type is remote/hybrid
# and must not be read as employment.
_GREENHOUSE_EMPLOYMENT_NAMES = (
    "employment type",
    "type of employment",
    "employee type",
    "commitment",
    "time type",
    "position type",
    "job type",
)


def _greenhouse_employment_type(job: dict) -> str:
    ranked: list[tuple[int, str]] = []
    for meta in job.get("metadata") or []:
        if not isinstance(meta, dict):
            continue
        name = _job_field(meta.get("name")).lower()
        if not name or "workplace" in name or "location" in name:
            continue
        priority = None
        for index, hint in enumerate(_GREENHOUSE_EMPLOYMENT_NAMES):
            if name == hint or hint in name:
                priority = index
                break
        if priority is None:
            continue
        for text in _employment_strings(meta.get("value")):
            ranked.append((priority, text))
    ranked.sort(key=lambda item: item[0])
    return _pick_employment_type(
        job.get("employment_type"),
        job.get("employmentType"),
        *[text for _, text in ranked],
    )


def _greenhouse_location(job: dict) -> str:
    names = []
    for loc in job.get("offices") or []:
        if not isinstance(loc, dict):
            continue
        name = _job_field(loc.get("name"))
        if name:
            names.append(name)
    if names:
        return ", ".join(names)
    raw = job.get("location")
    if isinstance(raw, dict):
        return _job_field(raw.get("name"))
    return _job_field(raw)


def scrape_greenhouse(slug: str) -> list[dict]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    resp = safe_get(url)
    if not resp:
        return []
    try:
        data = resp.json()
    except Exception as e:
        log.warning(f"Greenhouse board unreadable ({slug}): {e}")
        return []

    jobs = []
    bad = 0
    # Per-posting guard: Greenhouse serves optional fields as explicit nulls
    # (e.g. "metadata": null), so a single posting used to raise inside the loop
    # and the old board-level except discarded EVERY job on that board.
    for j in data.get("jobs") or []:
        try:
            title = _job_field(j.get("title"))
            location = _greenhouse_location(j)
            job_url = _job_field(j.get("absolute_url"))

            salary_text = ""
            for meta in j.get("metadata") or []:
                if not isinstance(meta, dict):
                    continue
                name = _job_field(meta.get("name")).lower()
                if "salary" in name or "comp" in name:
                    salary_text = _job_field(meta.get("value"))
            if not salary_text:
                content = _job_field(j.get("content"))
                m = re.search(r"\$[\d,]+\s*[-\u2013]\s*\$[\d,]+", content)
                if m:
                    salary_text = m.group(0)

            jobs.append(_job_record(
                title, location, job_url, salary_text, _greenhouse_employment_type(j),
            ))
        except Exception as e:
            bad += 1
            log.warning(f"Greenhouse posting skipped ({slug}): {e}")
    if bad:
        log.warning(f"Greenhouse {slug}: skipped {bad} malformed posting(s), kept {len(jobs)}")
    return jobs


def scrape_lever(slug: str) -> list[dict]:
    url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    resp = safe_get(url)
    if not resp:
        return []
    try:
        data = resp.json()
    except Exception as e:
        log.warning(f"Lever board unreadable ({slug}): {e}")
        return []

    jobs = []
    bad = 0
    for j in data or []:
        try:
            title = _job_field(j.get("text"))
            cats = j.get("categories") or {}
            if not isinstance(cats, dict):
                cats = {}
            all_locs = cats.get("allLocations") or []
            location = _job_field(cats.get("location"))
            if not location:
                for loc in all_locs:
                    location = _job_field(loc)
                    if location:
                        break
            job_url = _job_field(j.get("hostedUrl"))

            salary_text = ""
            for lst in j.get("lists") or []:
                if not isinstance(lst, dict):
                    continue
                if any(kw in _job_field(lst.get("text")).lower() for kw in ["salary", "compensation", "pay"]):
                    salary_text = BeautifulSoup(lst.get("content") or "", "lxml").get_text(" ")
            if not salary_text:
                plain = _job_field(j.get("descriptionPlain"))
                m = re.search(r"\$[\d,]+\s*[-\u2013]\s*\$[\d,]+", plain)
                if m:
                    salary_text = m.group(0)

            # categories.commitment is Lever's employment type (Full-time, Contract,
            # Permanent). workplaceType is remote/hybrid/onsite and is not read.
            jobs.append(_job_record(
                title, location, job_url, salary_text,
                _pick_employment_type(cats.get("commitment")),
            ))
        except Exception as e:
            bad += 1
            log.warning(f"Lever posting skipped ({slug}): {e}")
    if bad:
        log.warning(f"Lever {slug}: skipped {bad} malformed posting(s), kept {len(jobs)}")
    return jobs


def _ashby_query(include_employment: bool) -> dict:
    extra = " employmentType" if include_employment else ""
    return {
        "operationName": "ApiJobBoardWithTeams",
        "variables": {},  # filled by the caller; kept here so the shape stays obvious
        "query": f"""
            query ApiJobBoardWithTeams($organizationHostedJobsPageName: String!) {{
              jobBoard: jobBoardWithTeams(
                organizationHostedJobsPageName: $organizationHostedJobsPageName
              ) {{
                jobPostings {{
                  id title locationName compensationTierSummary{extra}
                }}
              }}
            }}
        """,
    }


def _ashby_employment_rejected(body: dict) -> bool:
    """True when the public schema refused the employmentType field.

    A bad field makes GraphQL return errors and no postings, which would zero
    the board. The caller retries without the field.
    """
    for err in body.get("errors") or []:
        message = err.get("message") if isinstance(err, dict) else str(err)
        folded = str(message).lower().replace("_", "")
        if "employmenttype" in folded:
            return True
    return False


def scrape_ashby(slug: str) -> list[dict]:
    url = "https://jobs.ashbyhq.com/api/non-user-graphql"

    def _post(include_employment: bool) -> dict:
        query = _ashby_query(include_employment)
        query["variables"] = {"organizationHostedJobsPageName": slug}
        resp = requests.post(url, json=query, timeout=15)
        body = resp.json() or {}
        if not isinstance(body, dict):
            raise TypeError(f"Ashby response is {type(body).__name__}")
        return body

    try:
        body = _post(True)
        if _ashby_employment_rejected(body):
            log.warning(f"Ashby board {slug} rejected employmentType; retrying without it")
            body = _post(False)
        board = (body.get("data") or {}).get("jobBoard") or {}
        postings = board.get("jobPostings") or []
        jobs = []
        bad = 0
        for p in postings:
            try:
                if not isinstance(p, dict):
                    raise TypeError(f"posting is {type(p).__name__}")
                posting_id = _job_field(p.get("id"))
                jobs.append(_job_record(
                    p.get("title"),
                    p.get("locationName"),
                    f"https://jobs.ashbyhq.com/{slug}/{posting_id}",
                    p.get("compensationTierSummary"),
                    _pick_employment_type(p.get("employmentType")),
                ))
            except Exception as e:
                bad += 1
                log.warning(f"Ashby posting skipped ({slug}): {e}")
        if bad:
            log.warning(f"Ashby {slug}: skipped {bad} malformed posting(s), kept {len(jobs)}")
        return jobs
    except Exception as e:
        log.warning(f"Ashby parse error ({slug}): {e}")
        return []


def scrape_smartrecruiters(slug: str) -> list[dict]:
    """SmartRecruiters public API."""
    url = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
    jobs = []
    offset = 0
    while True:
        resp = safe_get(f"{url}?offset={offset}&limit=100")
        if not resp:
            break
        try:
            data = resp.json()
            postings = data.get("content", [])
            if not postings:
                break
            for p in postings:
                try:
                    loc = p.get("location") or {}
                    if not isinstance(loc, dict):
                        loc = {}
                    city = _job_field(loc.get("city"))
                    region = _job_field(loc.get("region"))
                    country = _job_field(loc.get("country"))
                    location = ", ".join(part for part in [city, region, country] if part)
                    comp = p.get("compensation") or {}
                    if not isinstance(comp, dict):
                        comp = {}
                    salary_text = ""
                    if comp:
                        sal_min = _job_field(comp.get("min"))
                        sal_max = _job_field(comp.get("max"))
                        currency = _job_field(comp.get("currency"))
                        if sal_min or sal_max:
                            salary_text = f"{currency} {sal_min}-{sal_max}".strip()
                    posting_id = _job_field(p.get("id"))
                    jobs.append(_job_record(
                        p.get("name"),
                        location,
                        _job_field(p.get("ref")) or f"https://careers.smartrecruiters.com/{slug}/{posting_id}",
                        salary_text,
                        _pick_employment_type(p.get("typeOfEmployment"), p.get("employmentType")),
                    ))
                except Exception as e:
                    log.warning(f"SmartRecruiters posting skipped ({slug}): {e}")
            if len(postings) < 100:
                break
            offset += 100
        except Exception as e:
            log.debug(f"SmartRecruiters parse error ({slug}): {e}")
            break
    return jobs


def scrape_workday(slug: str, careers_url: str = "") -> list[dict]:
    """Workday JSON API scraper. Tries to extract the site name from the careers_url."""
    # Workday URLs look like: company.wd5.myworkdayjobs.com/en-US/External
    # We need both the company slug and the site path
    site = "External"  # most common default
    wd_num = "1"
    if careers_url:
        m = re.search(r"([a-zA-Z0-9-]+)\.wd(\d+)\.myworkdayjobs\.com(?:/[a-z-]+)?/([^/?\s]+)", careers_url, re.I)
        if m:
            slug = m.group(1)
            wd_num = m.group(2)
            site = m.group(3)
        else:
            m2 = re.search(r"([a-zA-Z0-9-]+)\.wd(\d+)\.myworkdayjobs\.com", careers_url, re.I)
            if m2:
                slug = m2.group(1)
                wd_num = m2.group(2)

    def _one(posting) -> dict:
        bullets = posting.get("bulletFields") or []
        loc = _job_field(posting.get("locationsText"))
        if not loc and bullets:
            loc = _job_field(bullets[0])
        ext_path = _job_field(posting.get("externalPath"))
        job_url = (
            f"https://{slug}.wd{wd_num}.myworkdayjobs.com/en-US/{site}{ext_path}"
            if ext_path else ""
        )
        # timeType is the employment field when the list payload has it. Fall
        # back to short bullet labels ("Full time") only when it is absent.
        # Long bullets are ignored so a description that mentions "contract"
        # cannot set the engagement.
        employment = _pick_employment_type(posting.get("timeType"))
        if not employment:
            short_bullets = [
                bullet for bullet in (posting.get("bulletFields") or [])
                if len(_job_field(bullet)) <= 40
            ]
            employment = _pick_employment_type(*short_bullets)
        return _job_record(posting.get("title"), loc, job_url, "", employment)

    api_url = f"https://{slug}.wd{wd_num}.myworkdayjobs.com/wday/cxs/{slug}/{site}/jobs"
    payload = {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": ""}
    jobs = []
    try:
        resp = requests.post(api_url, json=payload, headers=HEADERS_BROWSER, timeout=15)
        if resp.status_code != 200:
            log.debug(f"Workday API returned {resp.status_code} for {slug}")
            return []
        data = resp.json()
        total = data.get("total", 0)
        for posting in data.get("jobPostings") or []:
            if isinstance(posting, dict):
                jobs.append(_one(posting))

        # Paginate if there are more
        offset = 20
        while offset < total:
            payload["offset"] = offset
            resp = requests.post(api_url, json=payload, headers=HEADERS_BROWSER, timeout=15)
            if resp.status_code != 200:
                break
            for posting in resp.json().get("jobPostings") or []:
                if isinstance(posting, dict):
                    jobs.append(_one(posting))
            offset += 20
    except Exception as e:
        log.debug(f"Workday parse error ({slug}): {e}")
    return jobs


def scrape_rippling(slug: str) -> list[dict]:
    """Rippling public job board API."""
    url = f"https://api.rippling.com/platform/api/ats/v1/board/{slug}/jobs"
    resp = safe_get(url)
    if not resp:
        return []
    try:
        data = resp.json()
        jobs = []
        for j in data if isinstance(data, list) else data.get("jobs", []):
            if not isinstance(j, dict):
                continue
            posting_id = _job_field(j.get("id"))
            jobs.append(_job_record(
                _job_field(j.get("title")) or _job_field(j.get("name")),
                _job_field(j.get("location")) or _job_field(j.get("workLocation")),
                _job_field(j.get("url")) or f"https://app.rippling.com/jobs/{slug}/{posting_id}",
                j.get("salary"),
                # The public list payload often has no employment field (name, url,
                # department, workLocation only). Read it when a board sends one.
                _pick_employment_type(
                    j.get("employmentType"),
                    j.get("employment_type"),
                    j.get("commitment"),
                    j.get("typeOfEmployment"),
                ),
            ))
        return jobs
    except Exception as e:
        log.debug(f"Rippling parse error ({slug}): {e}")
        return []


def scrape_dover(slug: str) -> list[dict]:
    """Dover public job board API."""
    url = f"https://app.dover.com/api/careers-page/{slug}/jobs"
    resp = safe_get(url)
    if not resp:
        return []
    try:
        data = resp.json()
        jobs_list = data if isinstance(data, list) else data.get("jobs", [])
        jobs = []
        for j in jobs_list:
            if not isinstance(j, dict):
                continue
            posting_id = _job_field(j.get("id"))
            jobs.append(_job_record(
                _job_field(j.get("title")) or _job_field(j.get("name")),
                j.get("location"),
                _job_field(j.get("url")) or f"https://app.dover.com/apply/{slug}/{posting_id}",
                j.get("salary_range"),
                _pick_employment_type(
                    j.get("employmentType"),
                    j.get("employment_type"),
                    j.get("commitment"),
                    j.get("typeOfEmployment"),
                ),
            ))
        return jobs
    except Exception as e:
        log.debug(f"Dover parse error ({slug}): {e}")
        return []


def scrape_bamboohr(slug: str) -> list[dict]:
    """BambooHR public careers JSON API.

    An empty board is a real, distinguishable state here (meta.totalCount == 0),
    unlike the generic scraper where zero jobs could also mean an unparseable page.
    """
    url = f"https://{slug}.bamboohr.com/careers/list"
    resp = safe_get(url)
    if not resp:
        return []
    try:
        data = resp.json()
        jobs = []
        for j in data.get("result") or []:
            if not isinstance(j, dict):
                continue
            loc = j.get("location") or {}
            if not isinstance(loc, dict):
                loc = {}
            parts = [_job_field(loc.get("city")), _job_field(loc.get("state"))]
            location = ", ".join(p for p in parts if p)
            if j.get("isRemote") and not location:
                location = "Remote"
            jobs.append(_job_record(
                j.get("jobOpeningName"),
                location,
                f"https://{slug}.bamboohr.com/careers/{_job_field(j.get('id'))}",
                "",
                _pick_employment_type(j.get("employmentStatusLabel"), j.get("employmentType")),
            ))
        return jobs
    except Exception as e:
        log.debug(f"BambooHR parse error ({slug}): {e}")
        return []


def _clean_title(el) -> str:
    """First non-empty text line of an element, capped at 100 chars (Change 3).
    Dropping later lines strips appended location text, e.g.
    'Head of Business Operations' + newline + 'San Francisco, United States'."""
    for line in el.get_text("\n", strip=True).split("\n"):
        line = line.strip()
        if line:
            return line[:100]
    return ""


def _extract_jobs_from_soup(soup: BeautifulSoup, careers_url: str) -> list[dict]:
    """Shared logic for extracting jobs from a parsed HTML page."""
    jobs = []
    seen = set()

    selectors = [
        "[class*='job-item']", "[class*='job-listing']", "[class*='job-posting']",
        "[class*='opening']", "[class*='position']", "[class*='role']",
        "[class*='career-item']", "li[class*='job']", "tr[class*='job']",
        "[data-job]", "[data-position]",
    ]
    containers = []
    for sel in selectors:
        containers.extend(soup.select(sel))

    if not containers:
        containers = [
            a for a in soup.find_all("a", href=True)
            if not re.search(
                r"cookie|privacy|terms|gdpr|legal|policy|javascript:|#",
                (a.get("href", "") + a.get_text()).lower(),
            )
        ]

    # Change 2: also skip team/people profiles, leadership/staff pages, and
    # marketing pages (surveys) that get mistaken for job postings.
    junk_url = re.compile(
        r"cookie|privacy|terms|legal|gdpr|javascript:|#cookie|#privacy"
        r"|/blog/|/press/|/news/|/about|/contact|/team|/people/|/profile"
        r"|/leadership|/staff/|survey|linkedin\.com/in/", re.I
    )

    careers_norm = careers_url.rstrip("/")

    for item in containers:
        if item.name == "a":
            title = _clean_title(item)
            href = item.get("href", "")
        else:
            h_tag = item.find(["h2", "h3", "h4", "h5", "strong"])
            title = _clean_title(h_tag if h_tag else item)
            a_tag = item.find("a", href=True)
            href = a_tag["href"] if a_tag else ""

        if not title or len(title) < 5 or len(title) > 100 or title in seen:
            continue

        # Change 1: a real job needs its own per-job link — not blank, and not
        # just the careers page itself (those are "ghost" rows like m3ter/Botrista).
        if not href:
            continue
        full_url = urljoin(careers_url, href)
        if junk_url.search(full_url):
            continue
        if full_url.rstrip("/") == careers_norm:
            continue

        seen.add(title)
        job_url = full_url

        loc_tags = item.find_all(["span", "p", "div"], class_=re.compile(r"loc|location|office", re.I))
        location = loc_tags[0].get_text(" ", strip=True) if loc_tags else ""

        jobs.append({
            "title": title,
            "location": location,
            "url": job_url,
            "salary_text": "",
            "employment_type": "",
        })
    return jobs


# One company must not be able to stall discover or scrape until the Actions
# job timeout. 90s covers the static probes plus the Playwright fallback.
# find_careers_url / get_jobs_for_company run on a daemon thread; on expiry the
# parent stops waiting and SIGKILLs Playwright/Chromium descendants so a stuck
# frame.content() cannot pin the run.
COMPANY_TIME_CAP_SECONDS = 90
_CAP_GRACE_SECONDS = 1
_BROWSER_PROC_MARKERS = ("playwright", "chrom", "headless_shell")


class CompanyTimeCapExceeded(Exception):
    """Raised when one company's discover or scrape lookup exceeds the cap."""


def _descendant_pids(root: int) -> list[int]:
    children: dict[int, list[int]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return []
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
                stat = fh.read()
        except OSError:
            continue
        rparen = stat.rfind(")")
        if rparen < 0:
            continue
        parts = stat[rparen + 2:].split()
        if len(parts) < 2:
            continue
        try:
            ppid = int(parts[1])
        except ValueError:
            continue
        children.setdefault(ppid, []).append(pid)
    ordered: list[int] = []
    stack = list(children.get(root, []))
    while stack:
        pid = stack.pop()
        ordered.append(pid)
        stack.extend(children.get(pid, []))
    return ordered


def _proc_cmdline(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            raw = fh.read()
    except OSError:
        return ""
    return raw.replace(b"\x00", b" ").decode("utf-8", "replace").lower()


def _kill_browser_descendants() -> None:
    """SIGKILL this process's Playwright driver and Chromium children.

    frame.content() blocks in the driver with no timeout of its own. Killing
    those descendants is what lets the capped call actually end. The scraper
    process and unrelated children are left alone.
    """
    if not os.path.isdir("/proc"):
        return
    for pid in _descendant_pids(os.getpid()):
        cmd = _proc_cmdline(pid)
        if not cmd or not any(marker in cmd for marker in _BROWSER_PROC_MARKERS):
            continue
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def run_with_company_cap(fn, *args, timeout: float | None = None):
    """Run fn(*args) and give up after `timeout` seconds (default: the per-company cap).

    The callable runs on a daemon thread so a hung Playwright call cannot freeze
    the pipeline. Monkeypatches in this process still apply. A late return after
    the cap is ignored — the company already used its budget.
    """
    if timeout is None:
        timeout = COMPANY_TIME_CAP_SECONDS
    box: dict = {}

    def _target():
        try:
            box["value"] = fn(*args)
        except Exception as exc:
            box["error"] = exc

    thread = threading.Thread(
        target=_target,
        name=f"company-cap-{getattr(fn, '__name__', 'step')}",
        daemon=True,
    )
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        _kill_browser_descendants()
        thread.join(_CAP_GRACE_SECONDS)
        raise CompanyTimeCapExceeded(f"exceeded the {timeout:g}s per-company cap")
    if "error" in box:
        raise box["error"]
    if "value" not in box:
        raise RuntimeError(f"{getattr(fn, '__name__', 'company step')} finished without a result")
    return box["value"]


def _frame_url(frame) -> str:
    try:
        return (frame.url or "").strip()
    except Exception:
        return ""


def _skip_unreadable_frame(frame, main_frame) -> bool:
    """Skip child frames whose document will never commit.

    Playwright's frame.content() waits until the frame has a document and does
    not apply a timeout. A blank or hidden child — on justswish.in, a YouTube
    iframe that stays at about:blank — blocks the whole discovery run. The main
    frame is always read. Embedded job boards (a real https URL, still visible)
    are kept; visibility failures fail open so a flaky is_visible() cannot drop
    a board that lives in an iframe.
    """
    try:
        if frame.is_detached():
            return True
    except Exception:
        return True
    if frame == main_frame or getattr(frame, "parent_frame", None) is None:
        return False
    url = _frame_url(frame)
    if not url or url.startswith("about:"):
        return True
    try:
        handle = frame.frame_element()
        if handle is None or not handle.is_visible():
            return True
    except Exception:
        return False
    return False


def _html_from_frames(frames, main_frame) -> list[str]:
    """HTML of the main frame and readable child frames. Blank/hidden frames are skipped."""
    htmls = []
    skipped = []
    for frame in frames:
        if _skip_unreadable_frame(frame, main_frame):
            skipped.append(_frame_url(frame) or "(no url)")
            continue
        try:
            htmls.append(frame.content())
        except Exception:
            continue
    if skipped:
        log.info(f"  skipped {len(skipped)} blank/hidden frame(s): {skipped[:5]}")
    return htmls


def _render_careers_page(careers_url: str) -> list[str]:
    """Render a JS-heavy careers page headless. Returns HTML of the page and
    every readable iframe (embedded boards live in iframes, not the main document).

    Blank, detached, and hidden child frames are not read — see _skip_unreadable_frame.
    """
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            # Bound ordinary Playwright ops. frame.content() on a frame that never
            # commits still ignores this (that case is filtered above); the
            # per-company cap is the backstop if a readable frame hangs anyway.
            page.set_default_timeout(20_000)
            page.set_default_navigation_timeout(30_000)
            # skip heavy assets so renders stay fast
            page.route("**/*", lambda route: route.abort()
                       if route.request.resource_type in ("image", "media", "font")
                       else route.continue_())
            # networkidle flakes on pages with analytics beacons; a fixed settle
            # wait after DOM load is what reliably surfaces client-rendered boards
            page.goto(careers_url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(4000)
            return _html_from_frames(page.frames, page.main_frame)
        finally:
            try:
                browser.close()
            except Exception:
                pass


def scrape_generic(careers_url: str) -> list[dict]:
    """Scrape jobs from a non-ATS careers page. Falls back to Playwright for JS-rendered pages."""
    jobs = []
    resp = safe_get(careers_url)
    if resp:
        soup = BeautifulSoup(resp.text, "lxml")
        jobs = _extract_jobs_from_soup(soup, careers_url)

    # Fallback: static fetch was blocked or found nothing -> render with Playwright
    if not jobs:
        try:
            log.info(f"  Trying Playwright fallback for {careers_url}")
            seen_urls = set()
            for html in _render_careers_page(careers_url):
                soup = BeautifulSoup(html, "lxml")
                for job in _extract_jobs_from_soup(soup, careers_url):
                    if job["url"] not in seen_urls:
                        seen_urls.add(job["url"])
                        jobs.append(job)
        except ImportError:
            log.debug("Playwright not installed, skipping JS fallback")
        except Exception as e:
            log.debug(f"Playwright fallback failed for {careers_url}: {e}")

    return jobs


def get_jobs_for_company(co: dict) -> list[dict]:
    ats_type = co.get("ats_type")
    slug = co.get("ats_slug")
    careers_url = co.get("careers_url", "")

    if ats_type == "greenhouse" and slug:
        return scrape_greenhouse(slug)
    if ats_type == "lever" and slug:
        return scrape_lever(slug)
    if ats_type == "ashby" and slug:
        return scrape_ashby(slug)
    if ats_type == "smartrec" and slug:
        return scrape_smartrecruiters(slug)
    if ats_type == "workday" and slug:
        return scrape_workday(slug, careers_url)
    if ats_type == "rippling" and slug:
        return scrape_rippling(slug)
    if ats_type == "dover" and slug:
        return scrape_dover(slug)
    if ats_type == "bamboohr" and slug:
        return scrape_bamboohr(slug)

    if ats_type and ats_type not in ("greenhouse", "lever", "ashby", "smartrec", "workday", "rippling", "dover", "bamboohr"):
        log.warning(f"  No dedicated scraper for ATS '{ats_type}' (slug: {slug}), falling back to generic")

    if careers_url:
        return scrape_generic(careers_url)
    return []


# ----------------------------------------------------------------
# TABLE CONFIG
# ----------------------------------------------------------------

TABLE_CONFIG = {
    "companies": {
        "table": "companies",
        "name_col": "name",
        "domain_col": "website",
        "jobs_table": "jobs",
        "source": "scraper",
    },
    "vc": {
        "table": "vc_portfolio_companies",
        "name_col": "company",
        "domain_col": "domain",
        "jobs_table": "vc_jobs",
        "source": "vc_scraper",
    },
}


# ----------------------------------------------------------------
# MAIN PIPELINES
# ----------------------------------------------------------------

_COMPANY_INDEX: Optional[dict] = None


def _norm_company_name(name: str) -> str:
    """Normalise a company name for equality comparison. Conservative: this
    decides whether we write a foreign key, so it must not merge two firms."""
    if not name:
        return ""
    n = re.sub(r"[^a-z0-9]+", " ", name.lower().strip())
    n = re.sub(r"\b(inc|llc|ltd|limited|corp|corporation|co|the|plc|gmbh|ag|bv|pte|pty)\b", " ", n)
    return re.sub(r"\s+", " ", n).strip()


def resolve_company_id(name: str, domain: str = "") -> Optional[int]:
    """Find the `companies` row for a VC-portfolio company, by domain then name.

    VC-portfolio roles are mirrored into the main `jobs` table, but that insert
    used to omit company_id. The Roles UI joins jobs -> companies -> dna_fit, so
    an unlinked job is invisible even when its company is approved. Returns None
    unless exactly one company matches, because a wrong link is worse than none.
    """
    global _COMPANY_INDEX
    if _COMPANY_INDEX is None:
        by_domain: dict = {}
        by_name: dict = {}
        for c in sb_get("companies", {"select": "id,name,website"}):
            cid = c.get("id")
            d = extract_domain(c.get("website"))
            if d:
                by_domain.setdefault(d, set()).add(cid)
            n = _norm_company_name(c.get("name"))
            if n:
                by_name.setdefault(n, set()).add(cid)
        _COMPANY_INDEX = {"domain": by_domain, "name": by_name}
        log.info(f"[link] company index built: {len(by_domain)} domains, {len(by_name)} names")

    d = extract_domain(domain)
    if d:
        hit = _COMPANY_INDEX["domain"].get(d)
        if hit and len(hit) == 1:
            return next(iter(hit))
    n = _norm_company_name(name)
    if n:
        hit = _COMPANY_INDEX["name"].get(n)
        if hit and len(hit) == 1:
            return next(iter(hit))
    return None


def extract_domain(website: str) -> Optional[str]:
    """Pull bare domain from a website URL."""
    if not website:
        return None
    website = website.strip()
    if not website.startswith("http"):
        website = f"https://{website}"
    try:
        parsed = urlparse(website)
        host = parsed.netloc or parsed.path.split("/")[0]
        # str.lstrip("www.") strips characters, not the prefix — it turned
        # "willreed.com" into "illreed.com" and broke discovery for every
        # domain starting with "w".
        return host.lower().rstrip("/").removeprefix("www.")
    except Exception:
        return None


def _mark_careers_none(tbl: str, company_id, name: str) -> None:
    """Record a finished discovery miss so the company leaves the queue.

    `careers_url='none'` is the sentinel discover already writes when no page is
    found (`careers_url IS NULL` is the queue). ats fields are cleared so a
    failed or timed-out attempt cannot leave a partial board behind.
    """
    if not sb_patch(tbl, {"id": company_id}, {
        "careers_url": "none",
        "ats_type": None,
        "ats_slug": None,
    }):
        log_write_failure("PATCH", tbl, f"company={name} id={company_id} careers_url=none")


def _discover_company_careers(domain: str):
    """Return (careers_url, ats_type, ats_slug). No database writes."""
    careers_url = find_careers_url(domain)
    ats_type = ats_slug = None
    if careers_url:
        resp = safe_get(careers_url, timeout=10)
        if resp:
            ats_type, ats_slug, direct = detect_ats(resp.text, careers_url)
            careers_url = direct or careers_url
    return careers_url, ats_type, ats_slug


def discover_careers(table_key: str, og_only: bool = False):
    """Find careers pages for companies that don't have one yet."""
    cfg = TABLE_CONFIG[table_key]
    tbl = cfg["table"]
    name_col = cfg["name_col"]
    domain_col = cfg["domain_col"]

    params = {
        "careers_url": "is.null",
        # A company with no website has nothing to search — selecting those rows just
        # produces a "Found 0/87 pages" line every run for companies that can never hit.
        domain_col: "not.is.null",
        "select": f"id,{name_col},{domain_col}",
    }
    if og_only and tbl == "companies":
        params["has_og_members"] = "eq.true"
    # Only touch companies we're actively monitoring. dna_fit=true == approved or
    # provisional-pass; rejected/archived companies are dna_fit=false, so we don't waste
    # discovery on them (and never learn a careers_url for a company we've excluded).
    if tbl == "companies":
        params["dna_fit"] = "eq.true"

    rows = sb_get(tbl, params)
    log.info(f"[{tbl}] Discovering careers pages for {len(rows)} companies{'  (OG only)' if og_only else ''}...")

    found = 0
    for row in rows:
        domain = extract_domain(row.get(domain_col))
        name = row.get(name_col)
        company_id = row.get("id")
        if not domain:
            continue

        try:
            careers_url, ats_type, ats_slug = run_with_company_cap(
                _discover_company_careers, domain
            )
        except CompanyTimeCapExceeded as e:
            log.warning(f"  {name} ({domain}): {e} — recording careers_url=none")
            _mark_careers_none(tbl, company_id, name)
            continue
        except Exception as e:
            log.warning(f"  {name} ({domain}): discovery failed ({e}) — recording careers_url=none")
            _mark_careers_none(tbl, company_id, name)
            continue

        if not careers_url:
            log.debug(f"  No careers page: {name} ({domain})")
            _mark_careers_none(tbl, company_id, name)
            continue

        if not sb_patch(tbl, {"id": company_id}, {
            "careers_url": careers_url,
            "ats_type": ats_type,
            "ats_slug": ats_slug,
        }):
            log_write_failure(
                "PATCH",
                tbl,
                f"company={name} id={company_id} careers_url={careers_url} ats_type={ats_type or 'unknown'}",
            )
        log.info(f"  Found: {name} -> {careers_url} [ATS: {ats_type or 'unknown'}]")
        found += 1
        time.sleep(0.5)

    log.info(f"[{tbl}] Careers discovery complete. Found {found}/{len(rows)} pages.")


def scrape_jobs(table_key: str, company_id: Optional[str] = None, og_only: bool = False):
    """Scrape jobs for all companies (or one specific company)."""
    cfg = TABLE_CONFIG[table_key]
    tbl = cfg["table"]
    name_col = cfg["name_col"]
    domain_col = cfg["domain_col"]
    jobs_table = cfg["jobs_table"]
    source = cfg["source"]

    if company_id:
        rows = sb_get(tbl, {"id": f"eq.{company_id}"})
    else:
        params = {
            "careers_url": "neq.none",
            "select": f"id,{name_col},{domain_col},careers_url,ats_type,ats_slug"
                + (",vc_names" if table_key == "vc" else ""),
        }
        if og_only and tbl == "companies":
            params["has_og_members"] = "eq.true"
        # Only scrape companies we're actively monitoring (dna_fit=true). Rejecting or
        # archiving a company in the Review UI sets dna_fit=false, which is now the single
        # off-switch that also stops the scraper from pulling its listings — this is what
        # keeps spam sources (deals/aggregator sites like Slickdeals) out once flagged.
        if tbl == "companies":
            params["dna_fit"] = "eq.true"
        rows = sb_get(tbl, params)

    log.info(f"[{tbl}] Scraping jobs for {len(rows)} companies...")
    now = datetime.now(UTC).isoformat()
    total_matches = 0
    total_closed = 0
    unknown_locations = 0
    skipped_jobs = 0
    failed_companies = 0

    for co in rows:
        name = co.get(name_col) or "unknown"
        careers_url = co.get("careers_url")
        if not careers_url:
            continue

        try:
            jobs = run_with_company_cap(get_jobs_for_company, co)
        except CompanyTimeCapExceeded as e:
            # Leave careers_url alone so the next run can retry. A timeout is not
            # a dead board and must not stall the rest of the queue.
            failed_companies += 1
            log.warning(f"  {name}: {e} — skipping company this run")
            continue
        except Exception as e:
            failed_companies += 1
            log.warning(f"  {name}: scrape failed ({type(e).__name__}: {e}) — skipping company this run")
            continue

        try:
            if not jobs:
                log.warning(f"  {name}: 0 jobs returned (ATS: {co.get('ats_type') or 'generic'}, URL: {careers_url})")
                _record_dead_board(tbl, co, name, careers_url)
            else:
                log.info(f"  {name}: {len(jobs)} total jobs found (ATS: {co.get('ats_type') or 'generic'})")
            matches = 0
            company_job_errors = 0

            for job in jobs:
                try:
                    if not isinstance(job, dict):
                        raise TypeError(f"job record is {type(job).__name__}")
                    title = _job_field(job.get("title"))
                    location = _job_field(job.get("location"))
                    salary_text = _job_field(job.get("salary_text"))
                    job_url = _job_field(job.get("url"))

                    if not title_matches(title):
                        continue
                    if title_disqualified(title):
                        log.debug(f"  SKIP disqualified title: {title} at {name}")
                        continue
                    engagement = classify_engagement(title, _job_field(job.get("employment_type")))
                    if not is_us_location(location):
                        continue
                    if not salary_qualifies(salary_text, engagement):
                        continue
                    if location_status(location) == "unknown":
                        unknown_locations += 1
                    if engagement in NON_PERM_ENGAGEMENTS:
                        raw_type = _job_field(job.get("employment_type"))
                        suffix = f" (ats {raw_type})" if raw_type else ""
                        log.info(f"  {name}: {engagement} role: {title}{suffix}")

                    # Check if job URL already exists. Re-seen rows are relabeled so
                    # interim/contract jobs already in the table pick up engagement_type
                    # on the next scan instead of staying unlabeled forever.
                    existing = sb_get(jobs_table, {"url": f"eq.{job_url}", "limit": "1"})
                    if existing:
                        update_payload = {
                            "last_seen": now,
                            "engagement_type": engagement,
                        }
                        if table_key == "companies":
                            update_payload["dna_fit"] = True

                        if not sb_patch(jobs_table, {"url": job_url}, update_payload):
                            log_write_failure("PATCH", jobs_table, f"company={name} url={job_url}")
                    else:
                        # Change 4: don't insert a brand-new job whose link is already dead.
                        if not url_is_live(job_url):
                            log.info(f"  SKIP dead link: {title} at {name} ({job_url})")
                            continue
                        if table_key == "vc":
                            if not sb_insert(jobs_table, {
                                "company_id": co.get("id"),
                                "title": title,
                                "url": job_url,
                                "location": location,
                                "salary_text": salary_text,
                                "engagement_type": engagement,
                                "vc_names": co.get("vc_names"),
                                "source": source,
                                "first_seen": now,
                                "last_seen": now,
                                "active": True,
                            }):
                                log_write_failure("INSERT", jobs_table, f"company={name} title={title} url={job_url}")
                        else:
                            if not sb_insert(jobs_table, {
                                "company_id": co.get("id"),
                                "company_name": name,
                                "title": title,
                                "url": job_url,
                                "location": location,
                                "salary_text": salary_text,
                                "engagement_type": engagement,
                                "source": source,
                                "first_seen": now,
                                "last_seen": now,
                                "dna_fit": True,
                                "status": "new",
                            }):
                                log_write_failure("INSERT", jobs_table, f"company={name} title={title} url={job_url}")
                        log.info(f"  NEW: {title} at {name} [{engagement}]")

                    if table_key == "vc":
                        existing_main = sb_get("jobs", {"url": f"eq.{job_url}", "limit": "1"})
                        if existing_main:
                            if not sb_patch("jobs", {"url": job_url}, {
                                "last_seen": now,
                                "dna_fit": True,
                                "engagement_type": engagement,
                            }):
                                log_write_failure("PATCH", "jobs", f"company={name} url={job_url}")
                        else:
                            # Link the mirrored row to its `companies` record. Without
                            # this the Roles UI cannot reach companies.dna_fit and the
                            # job never appears, even at an approved company.
                            linked_id = resolve_company_id(name, co.get("domain") or "")
                            mirror = {
                                "company_name": name,
                                "title": title,
                                "url": job_url,
                                "source": source,
                                "engagement_type": engagement,
                                "first_seen": now,
                                "last_seen": now,
                                "dna_fit": True,
                                "status": "new",
                            }
                            if linked_id is not None:
                                mirror["company_id"] = linked_id
                            else:
                                log.info(f"  UNLINKED: no unique companies row for {name}")
                            if not sb_insert("jobs", mirror):
                                log_write_failure("INSERT", "jobs", f"company={name} title={title} url={job_url}")

                    matches += 1
                except Exception as e:
                    company_job_errors += 1
                    skipped_jobs += 1
                    ident = job if isinstance(job, dict) else {}
                    log.warning(
                        f"  {name}: skipped job title={_job_field(ident.get('title'))!r} "
                        f"url={_job_field(ident.get('url'))!r} ({type(e).__name__}: {e})",
                        exc_info=True,
                    )

            # Update last_scraped on the company
            if not sb_patch(tbl, {"id": co["id"]}, {"last_scraped": now}):
                log_write_failure("PATCH", tbl, f"company={name} id={co['id']} last_scraped={now}")

            # Stage 4 — stale-close: every job we re-saw this run had its last_seen bumped to
            # `now`, so any still-open job for this company with an older last_seen has dropped
            # off the board. Mark it closed. Guarded on a non-empty scrape (`jobs`) so a
            # transient fetch failure (0 jobs returned) never wrongly closes live roles.
            # Also skipped when a posting raised: that row was not re-seen, and closing it
            # would drop a role that is still on the board.
            if jobs and not company_job_errors:
                if table_key == "vc":
                    n_closed = sb_patch_where(
                        jobs_table,
                        {"company_id": f"eq.{co['id']}", "last_seen": f"lt.{now}", "active": "eq.true"},
                        {"active": False},
                    )
                else:
                    n_closed = sb_patch_where(
                        jobs_table,
                        {"company_id": f"eq.{co['id']}", "last_seen": f"lt.{now}", "status": "in.(new,active)"},
                        {"status": "closed"},
                    )
                if n_closed < 0:
                    log_write_failure("PATCH", jobs_table, f"stale-close company={name} id={co['id']}")
                elif n_closed:
                    total_closed += n_closed
                    log.info(f"  {name}: closed {n_closed} stale job(s) no longer on the board")
            elif company_job_errors:
                log.warning(
                    f"  {name}: not closing stale jobs; {company_job_errors} posting(s) failed to process"
                )

            if matches:
                log.info(f"  {name}: {matches} matching job(s)")
            total_matches += matches
            time.sleep(0.5)
        except Exception as e:
            failed_companies += 1
            log.warning(f"  {name}: company scrape failed ({type(e).__name__}: {e}) — continuing")

    summary = (
        f"[{tbl}] Scraping complete. {total_matches} total matching jobs across {len(rows)} companies. "
        f"{total_closed} stale job(s) closed. {skipped_jobs} job(s) skipped after an error. "
        f"{failed_companies} company scrape(s) failed."
    )
    log.info(summary)
    log.info(f"Locations unparsed on {unknown_locations} matching posting(s) — these bypass the US filter")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as fh:
                fh.write(f"\n{summary}\n")
                fh.write(
                    f"Locations unparsed on {unknown_locations} matching posting(s).\n"
                )
        except Exception as e:
            log.debug(f"Could not write GitHub summary: {e}")


# ----------------------------------------------------------------
# ENRICHMENT CHAIN
# ----------------------------------------------------------------

def trigger_enrichment_chain() -> None:
    """Run company- then contact-enrichment in Make, in sequence, after a scrape.

    Best-effort and non-fatal: a chaining failure must never fail the scrape.
    No-op unless MAKE_API_KEY is set. Each scenario must be ACTIVE in Make; an
    inactive/failed scenario is logged and skipped so the next one still runs.
    """
    if not MAKE_API_KEY:
        log.info("[chain] MAKE_API_KEY not set — skipping enrichment auto-chain.")
        return
    headers = {"Authorization": f"Token {MAKE_API_KEY}", "Content-Type": "application/json"}
    for sid, name in ENRICH_CHAIN:
        try:
            log.info(f"[chain] running {name} (scenario {sid})…")
            # Long timeout so the call blocks until the run finishes and the next
            # scenario starts after it (Apollo rate-friendly). If a run outlasts the
            # timeout the scenario still completes server-side; only the ordering is lost.
            resp = requests.post(
                f"{MAKE_API_BASE}/scenarios/{sid}/run",
                headers=headers,
                json={},
                timeout=1500,
            )
            if resp.status_code >= 400:
                log.warning(
                    f"[chain] {name} did not run [{resp.status_code}]: "
                    f"{resp.text[:200]} (is the scenario active?)"
                )
                continue
            log.info(f"[chain] {name} done [{resp.status_code}].")
        except requests.RequestException as e:
            log.warning(f"[chain] {name} trigger failed ({e}); continuing.")


# ----------------------------------------------------------------
# CLI
# ----------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="GT Machine Job Scraper")
    parser.add_argument("--all", action="store_true", help="Discover careers + scrape jobs")
    parser.add_argument("--discover", action="store_true", help="Only discover careers pages")
    parser.add_argument("--scrape", action="store_true", help="Only scrape jobs")
    parser.add_argument("--table", choices=["companies", "vc", "both"], default="both",
                        help="Which table to run against (default: both)")
    parser.add_argument("--og-only", action="store_true",
                        help="Only process companies with OG members (companies table only)")
    # No type=int: companies.id is a uuid, vc_portfolio_companies.id is numeric —
    # the old int-only version could never match a companies row.
    parser.add_argument("--company",
                        help="Scrape one company by id (uuid for companies, numeric for vc); "
                             "targets --table, default companies")
    parser.add_argument("--chain-enrich", action="store_true",
                        help="Only fire the Make enrichment chain (company then contact); no scraping")
    args = parser.parse_args()

    # Enrichment chain is a standalone step (run once after both tables are scraped
    # by the workflow), so it lives outside the scrape branches and needs no SUPABASE_KEY.
    if args.chain_enrich:
        trigger_enrichment_chain()
        return

    if not SUPABASE_KEY:
        log.error("SUPABASE_KEY not set. Export it or pass via environment variable.")
        return

    tables = ["companies", "vc"] if args.table == "both" else [args.table]

    if args.company:
        target = "companies" if args.table == "both" else args.table
        scrape_jobs(target, company_id=args.company)
    elif args.discover:
        for t in tables:
            discover_careers(t, og_only=args.og_only)
    elif args.scrape:
        for t in tables:
            scrape_jobs(t, og_only=args.og_only)
    elif args.all:
        for t in tables:
            discover_careers(t, og_only=args.og_only)
            scrape_jobs(t, og_only=args.og_only)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
