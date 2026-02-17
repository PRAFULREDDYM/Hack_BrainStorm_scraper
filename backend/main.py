#!/usr/bin/env python3
import os
import time
import json
import random
import threading
import sqlite3
from datetime import datetime
from typing import List, Dict, Optional, Any
from hashlib import sha256
from zoneinfo import ZoneInfo
from contextlib import asynccontextmanager

import requests
from fastapi import FastAPI, HTTPException, Query, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator
import uvicorn

# Optional scheduler (recommended)
try:
    from apscheduler.schedulers.background import BackgroundScheduler
    APSCHEDULER_OK = True
except Exception:
    APSCHEDULER_OK = False

# =============================================================================
# CONFIG
# =============================================================================
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()
AUTO_SCRAPE_ON_STARTUP = (os.getenv("AUTO_SCRAPE_ON_STARTUP", "true").strip().lower() == "true")

# Respectful delay between API calls (search pages only)
REQUEST_DELAY = float(os.getenv("REQUEST_DELAY", "0.4"))
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "4"))

# How many repos to keep per run (final saved records)
MAX_GITHUB_REPOS_PER_RUN = int(os.getenv("MAX_GITHUB_REPOS_PER_RUN", "400"))

# How many pages to scan per query (per_page=50 -> 4 pages = 200 candidates/query)
MAX_PAGES_PER_QUERY = int(os.getenv("MAX_PAGES_PER_QUERY", "4"))
PER_PAGE = int(os.getenv("PER_PAGE", "50"))  # <= 100 for search; 50 is safer

# Quality filters
MIN_STARS = int(os.getenv("MIN_STARS", "30"))
MIN_FORKS = int(os.getenv("MIN_FORKS", "5"))
PUSHED_AFTER = os.getenv("PUSHED_AFTER", "2022-01-01")  # recency gate

# Enable GitHub only if token is present (prevents 60/hr pain)
GITHUB_SCRAPE_ENABLED = bool(GITHUB_TOKEN) and (os.getenv("GITHUB_SCRAPE_ENABLED", "true").strip().lower() == "true")

OUTPUT_DIR = os.path.dirname(os.path.abspath(__file__))
os.makedirs(OUTPUT_DIR, exist_ok=True)

SQLITE_PATH = os.path.join(OUTPUT_DIR, "scrape_state.db")

BASE_HEADERS = {
    "User-Agent": "HackathonIdeasBot/4.0",
    "Accept": "application/vnd.github+json",
}
if GITHUB_TOKEN:
    BASE_HEADERS["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    print("✓ GitHub token configured → GitHub scraping ENABLED")
else:
    print("⚠ No GitHub token → GitHub scraping DISABLED by default (prevents 60/hr throttle). Set GITHUB_TOKEN to enable.")

STOP_EVENT = threading.Event()
SESSION = requests.Session()

# In-memory store (FastAPI serves from here)
projects_db: List[Dict[str, Any]] = []
last_updated: Optional[datetime] = None
is_scraping: bool = False
_db_lock = threading.Lock()

# =============================================================================
# SQLITE (incremental + persistence)
# =============================================================================
def db_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(SQLITE_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def init_state_db() -> None:
    conn = db_conn()
    cur = conn.cursor()

    cur.execute("""
    CREATE TABLE IF NOT EXISTS scrape_items (
        source TEXT NOT NULL,
        key TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        last_scraped_at TEXT NOT NULL,
        PRIMARY KEY (source, key)
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS projects (
        id TEXT PRIMARY KEY,
        json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """)

    conn.commit()
    conn.close()

def now_iso_et() -> str:
    return datetime.now(ZoneInfo("America/New_York")).isoformat()

def get_state(source: str, key: str) -> Optional[Dict[str, str]]:
    conn = db_conn()
    cur = conn.cursor()
    cur.execute("SELECT source, key, fingerprint, last_scraped_at FROM scrape_items WHERE source=? AND key=?",
                (source, key))
    row = cur.fetchone()
    conn.close()
    return dict(row) if row else None

def set_state(source: str, key: str, fingerprint: str) -> None:
    conn = db_conn()
    cur = conn.cursor()
    cur.execute("""
    INSERT INTO scrape_items (source, key, fingerprint, last_scraped_at)
    VALUES (?, ?, ?, ?)
    ON CONFLICT(source, key) DO UPDATE SET
      fingerprint=excluded.fingerprint,
      last_scraped_at=excluded.last_scraped_at
    """, (source, key, fingerprint, now_iso_et()))
    conn.commit()
    conn.close()

def should_scrape(source: str, key: str, fingerprint: str) -> bool:
    st = get_state(source, key)
    if not st:
        return True
    return (st.get("fingerprint") != fingerprint)

def persist_project(project: Dict[str, Any]) -> None:
    conn = db_conn()
    cur = conn.cursor()
    cur.execute("""
    INSERT INTO projects (id, json, updated_at)
    VALUES (?, ?, ?)
    ON CONFLICT(id) DO UPDATE SET
      json=excluded.json,
      updated_at=excluded.updated_at
    """, (project["id"], json.dumps(project, ensure_ascii=False), now_iso_et()))
    conn.commit()
    conn.close()

def load_projects_from_sqlite(limit: int = 10000) -> List[Dict[str, Any]]:
    conn = db_conn()
    cur = conn.cursor()
    cur.execute("SELECT json FROM projects ORDER BY updated_at DESC LIMIT ?", (limit,))
    rows = cur.fetchall()
    conn.close()
    out = []
    for r in rows:
        try:
            out.append(json.loads(r["json"]))
        except Exception:
            pass
    return out

# =============================================================================
# MODELS
# =============================================================================
class Project(BaseModel):
    id: str
    source: str
    title: str
    description: str
    url: str

    stars: int = 0
    forks: int = 0
    language: str = "Various"
    topics: List[str] = Field(default_factory=list)

    @field_validator("topics", mode="before")
    @classmethod
    def topics_to_list(cls, v: Any) -> List[str]:
        if isinstance(v, list):
            return v
        if isinstance(v, str):
            return [t.strip() for t in (v.replace(";", ",").split(",")) if t.strip()]
        return []

    owner: str = "Unknown"
    full_name: str = ""
    license: str = ""
    open_issues: int = 0
    watchers: int = 0
    size_kb: int = 0

    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    pushed_at: Optional[str] = None

    homepage: str = ""
    has_pages: bool = False

    first_seen: Optional[str] = None
    last_seen: Optional[str] = None

class StatsResponse(BaseModel):
    total_projects: int
    sources: Dict[str, int]
    last_updated: Optional[str]
    is_scraping: bool

class SearchResponse(BaseModel):
    projects: List[Project]
    total: int
    page: int
    per_page: int
    source_filter: Optional[str] = None

class ScrapeStatus(BaseModel):
    status: str
    message: str
    last_updated: Optional[str]
    projects_count: int

# =============================================================================
# UTILS
# =============================================================================
def compute_idea_id(row: dict) -> str:
    base = (row.get("url") or "").strip()
    if not base:
        base = f"{row.get('source','')}\n{row.get('full_name','')}\n{row.get('title','')}".strip()
    return sha256(base.encode("utf-8")).hexdigest()[:16]

def _sleep_interruptible(seconds: float) -> None:
    end = time.time() + seconds
    while time.time() < end:
        if STOP_EVENT.is_set():
            return
        time.sleep(min(0.5, end - time.time()))

# =============================================================================
# REQUESTS (rate limit safe)
# =============================================================================
def _parse_rate_limit_headers(resp: requests.Response) -> Dict[str, Any]:
    h = resp.headers
    out = {}
    for k in ["X-RateLimit-Remaining", "X-RateLimit-Reset", "X-RateLimit-Limit"]:
        if k in h:
            out[k] = h.get(k)
    return out

def _wait_for_rate_limit_reset(resp: requests.Response) -> None:
    if STOP_EVENT.is_set():
        return

    remaining = resp.headers.get("X-RateLimit-Remaining")
    reset = resp.headers.get("X-RateLimit-Reset")

    try:
        rem_i = int(remaining) if remaining is not None else None
        reset_i = int(reset) if reset is not None else None
    except Exception:
        rem_i, reset_i = None, None

    if rem_i == 0 and reset_i:
        wait_s = max(0, reset_i - int(time.time()) + 2)
        print(f"⏳ GitHub rate limit exhausted. Sleeping until reset ({wait_s}s)...")
        _sleep_interruptible(wait_s)
        return

    backoff = 20 + random.uniform(0, 10)
    print(f"⏳ GitHub throttle/secondary limit. Backing off {backoff:.1f}s...")
    _sleep_interruptible(backoff)

def make_request(url: str, params: Optional[dict] = None, max_retries: int = MAX_RETRIES) -> Optional[dict]:
    for attempt in range(max_retries):
        if STOP_EVENT.is_set():
            return None

        try:
            resp = SESSION.get(url, headers=BASE_HEADERS, params=params, timeout=40)

            if resp.status_code in (403, 429):
                body = (resp.text or "")[:1500].lower()

                # Rate-limit headers present → wait until reset
                if "x-ratelimit-remaining" in (k.lower() for k in resp.headers.keys()):
                    print(f"⏳ Throttled ({resp.status_code}). Rate headers: {_parse_rate_limit_headers(resp)}")
                    _wait_for_rate_limit_reset(resp)
                    continue

                # Secondary rate limit mention
                if "secondary rate limit" in body:
                    _sleep_interruptible(30 + random.uniform(0, 15))
                    continue

                retry_after = resp.headers.get("Retry-After")
                if retry_after:
                    try:
                        wait_s = int(retry_after)
                    except Exception:
                        wait_s = 60
                    _sleep_interruptible(wait_s)
                    continue

                print(f"⚠ 403/429 without usable headers. Giving up URL: {url}")
                return None

            if resp.status_code >= 500:
                raise requests.HTTPError(f"Server error {resp.status_code}")

            resp.raise_for_status()

            if REQUEST_DELAY > 0:
                _sleep_interruptible(REQUEST_DELAY)

            return resp.json()

        except (requests.Timeout, requests.ConnectionError, requests.HTTPError) as e:
            if attempt < max_retries - 1:
                backoff = (2 ** attempt) + random.uniform(0, 0.8)
                print(f"  Retry {attempt+1}/{max_retries} after {backoff:.1f}s: {e}")
                _sleep_interruptible(backoff)
                continue
            print(f"  Failed after {max_retries} attempts: {e}")
            return None
        except Exception as e:
            print(f"  Non-retriable error: {e}")
            return None

    return None

# =============================================================================
# GITHUB SEARCH (NO README SCRAPE)
# =============================================================================
def _github_search_queries() -> List[str]:
    """
    Hard filters for "meaningful hackathon-ish projects":
    - Must have description (we filter after)
    - Must be non-archived, non-fork
    - Recency pushed
    - Exclude obvious list/curation repos
    """
    excludes = "-awesome -list -curated -resources -collection -tutorial -guide -roadmap -cheatsheet -interview -questions"
    base = f"fork:false archived:false stars:>={MIN_STARS} pushed:>={PUSHED_AFTER} {excludes}"

    # Keep queries tight to reduce junk
    return [
        f"hackathon in:name,description {base}",
        f"devpost in:description {base} stars:>={max(15, MIN_STARS)}",
        f"hackathon-submission in:topics {base} stars:>={max(10, MIN_STARS)}",
    ]

def _is_meaningful_repo(repo: dict) -> bool:
    """
    Filters to keep only good repos without scraping.
    """
    if not repo:
        return False

    if repo.get("fork") or repo.get("archived"):
        return False

    stars = int(repo.get("stargazers_count") or 0)
    forks = int(repo.get("forks_count") or 0)
    if stars < MIN_STARS or forks < MIN_FORKS:
        return False

    desc = (repo.get("description") or "").strip()
    if len(desc) < 50:
        return False  # require something more than 1-liner fluff

    name = (repo.get("name") or "").lower()
    full_name = (repo.get("full_name") or "").lower()
    bad_words = ["awesome", "curated", "resources", "roadmap", "cheatsheet", "interview", "questions", "collection", "list"]
    if any(w in name or w in full_name for w in bad_words):
        return False

    # topics: if empty, still allow if stars strong enough
    topics = repo.get("topics") or []
    if not topics and stars < (MIN_STARS * 2):
        return False

    # Avoid tiny empty repos
    if int(repo.get("size") or 0) < 50:  # size in KB
        return False

    return True

def scrape_github_search_only(max_keep: int = MAX_GITHUB_REPOS_PER_RUN) -> List[Dict[str, Any]]:
    if not GITHUB_SCRAPE_ENABLED:
        print("⛔ GitHub scraping skipped (no token / disabled).")
        return []

    print("\n" + "=" * 60)
    print("🔍 GITHUB SEARCH (FAST, NO README)")
    print("=" * 60)

    kept: List[Dict[str, Any]] = []
    candidates_seen = 0
    skipped_unchanged = 0
    skipped_low_quality = 0

    for query in _github_search_queries():
        if STOP_EVENT.is_set():
            break

        print(f"\n📌 Searching: {query}")
        page = 1

        while page <= MAX_PAGES_PER_QUERY and len(kept) < max_keep and not STOP_EVENT.is_set():
            params = {"q": query, "sort": "stars", "order": "desc", "per_page": PER_PAGE, "page": page}
            data = make_request("https://api.github.com/search/repositories", params=params)
            if not data or not data.get("items"):
                break

            items = data["items"]
            for repo in items:
                if STOP_EVENT.is_set():
                    break

                candidates_seen += 1

                full_name = (repo.get("full_name") or "").lower().strip()
                pushed_at = repo.get("pushed_at") or repo.get("updated_at") or ""
                fingerprint = pushed_at  # incremental key

                if not full_name:
                    continue

                # Incremental skip if unchanged
                if not should_scrape("github_repo_search", full_name, fingerprint):
                    skipped_unchanged += 1
                    continue

                # Mark state now so even if we crash mid-run we don't re-process endlessly
                set_state("github_repo_search", full_name, fingerprint)

                if not _is_meaningful_repo(repo):
                    skipped_low_quality += 1
                    continue

                topics = repo.get("topics") or []
                license_name = ""
                try:
                    license_obj = repo.get("license") or {}
                    license_name = license_obj.get("spdx_id") or license_obj.get("name") or ""
                except Exception:
                    pass

                project = {
                    "source": "GitHub",
                    "title": repo.get("name") or "",
                    "description": (repo.get("description") or "").strip(),
                    "url": repo.get("html_url") or "",
                    "stars": int(repo.get("stargazers_count") or 0),
                    "forks": int(repo.get("forks_count") or 0),
                    "language": repo.get("language") or "Various",
                    "topics": topics[:20],

                    "owner": (repo.get("owner") or {}).get("login") or "Unknown",
                    "full_name": repo.get("full_name") or "",
                    "license": license_name,
                    "open_issues": int(repo.get("open_issues_count") or 0),
                    "watchers": int(repo.get("watchers_count") or 0),
                    "size_kb": int(repo.get("size") or 0),

                    "homepage": (repo.get("homepage") or "").strip(),
                    "has_pages": bool(repo.get("has_pages") or False),

                    "created_at": repo.get("created_at"),
                    "updated_at": repo.get("updated_at"),
                    "pushed_at": repo.get("pushed_at"),
                }

                kept.append(project)
                if len(kept) >= max_keep:
                    break

            print(f"  Page {page}: scanned {len(items)} | kept {len(kept)}")
            if len(items) < PER_PAGE:
                break
            page += 1

    print("\n" + "-" * 60)
    print(f"✓ GitHub search done.")
    print(f"  candidates_seen: {candidates_seen}")
    print(f"  kept:           {len(kept)}")
    print(f"  skipped_low_q:  {skipped_low_quality}")
    print(f"  skipped_same:   {skipped_unchanged}")
    print("-" * 60)
    return kept

# =============================================================================
# UPSERT (memory + sqlite)
# =============================================================================
def upsert_projects(new_projects: List[Dict[str, Any]]) -> None:
    global projects_db
    now_iso = now_iso_et()

    with _db_lock:
        for project in new_projects:
            project["id"] = compute_idea_id(project)
            project["last_seen"] = now_iso

            idx = next((i for i, p in enumerate(projects_db) if p.get("id") == project["id"]), None)
            if idx is not None:
                old_first_seen = projects_db[idx].get("first_seen")
                projects_db[idx].update(project)
                projects_db[idx]["first_seen"] = old_first_seen or now_iso
            else:
                project["first_seen"] = now_iso
                projects_db.append(project)

            persist_project(project)

def run_full_scrape() -> None:
    global is_scraping, last_updated

    with _db_lock:
        if is_scraping:
            return
        is_scraping = True

    try:
        print("\n" + "=" * 60)
        print("🎯 STARTING FULL SCRAPE (FAST SEARCH ONLY)")
        print("=" * 60)

        if STOP_EVENT.is_set():
            return

        all_projects: List[Dict[str, Any]] = []
        all_projects.extend(scrape_github_search_only())

        # De-dupe by url
        seen = set()
        unique = []
        for p in all_projects:
            u = p.get("url", "")
            if not u:
                continue
            if u in seen:
                continue
            seen.add(u)
            unique.append(p)

        upsert_projects(unique)

        with _db_lock:
            last_updated = datetime.now(ZoneInfo("America/New_York"))

        print(f"✅ SCRAPE COMPLETE. Total projects in DB: {len(projects_db)}")

    finally:
        with _db_lock:
            is_scraping = False

# =============================================================================
# FASTAPI
# =============================================================================
scheduler = None

@asynccontextmanager
async def lifespan(app: FastAPI):
    import asyncio
    STOP_EVENT.clear()
    init_state_db()

    # Rehydrate memory
    with _db_lock:
        projects_db.clear()
        projects_db.extend(load_projects_from_sqlite())
    print(f"📦 Loaded {len(projects_db)} projects from SQLite")

    # Scheduler daily 6AM ET (non-blocking)
    global scheduler
    if APSCHEDULER_OK:
        scheduler = BackgroundScheduler(timezone="America/New_York")
        scheduler.add_job(lambda: run_full_scrape(), "cron", hour=6, minute=0, id="daily_scrape_6am_et", replace_existing=True)
        scheduler.start()
        print("⏰ APScheduler enabled: daily scrape at 6:00 AM ET")
    else:
        print("⚠ APScheduler not installed. Install it for daily schedule:")
        print("   pip install apscheduler")

    if AUTO_SCRAPE_ON_STARTUP:
        if not GITHUB_SCRAPE_ENABLED:
            print("🚀 Startup scrape skipped (GitHub disabled: set GITHUB_TOKEN).")
        else:
            print("🚀 Startup: launching initial scrape in background thread")
            asyncio.create_task(asyncio.to_thread(run_full_scrape))

    yield

    print("🛑 Shutdown: stopping background work")
    STOP_EVENT.set()
    try:
        SESSION.close()
    except Exception:
        pass
    try:
        if scheduler:
            scheduler.shutdown(wait=False)
    except Exception:
        pass

app = FastAPI(title="Hackathon Ideas API (Fast Search Only)", version="4.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# =============================================================================
# ENDPOINTS
# =============================================================================
@app.get("/")
async def root():
    return {
        "message": "Hackathon Ideas API (Fast GitHub Search Only)",
        "docs": "/docs",
        "github_token_configured": bool(GITHUB_TOKEN),
        "github_scrape_enabled": bool(GITHUB_SCRAPE_ENABLED),
        "auto_scrape_on_startup": AUTO_SCRAPE_ON_STARTUP,
        "apscheduler_available": APSCHEDULER_OK,
        "sqlite_db": SQLITE_PATH,
    }

@app.get("/stats", response_model=StatsResponse)
async def get_stats():
    with _db_lock:
        db_copy = list(projects_db)
        lu = last_updated
        scraping = is_scraping

    sources: Dict[str, int] = {}
    for p in db_copy:
        src = p.get("source", "Unknown")
        sources[src] = sources.get(src, 0) + 1

    return StatsResponse(
        total_projects=len(db_copy),
        sources=sources,
        last_updated=lu.isoformat() if lu else None,
        is_scraping=scraping,
    )

@app.get("/projects", response_model=SearchResponse)
async def get_projects(
    source: Optional[str] = Query(None),
    q: Optional[str] = Query(None, description="Simple text search on title/description/topics"),
    page: int = Query(1, ge=1),
    per_page: int = Query(10, ge=1, le=5000),
):
    with _db_lock:
        filtered = list(projects_db)

    if source:
        filtered = [p for p in filtered if p.get("source") == source]

    if q:
        qq = q.strip().lower()
        def _match(p: dict) -> bool:
            t = (p.get("title") or "").lower()
            d = (p.get("description") or "").lower()
            topics = " ".join(p.get("topics") or []).lower()
            return (qq in t) or (qq in d) or (qq in topics)
        filtered = [p for p in filtered if _match(p)]

    total = len(filtered)
    start = (page - 1) * per_page
    paginated = filtered[start:start + per_page]

    return SearchResponse(
        projects=[Project(**p) for p in paginated],
        total=total,
        page=page,
        per_page=per_page,
        source_filter=source,
    )

@app.post("/scrape", response_model=ScrapeStatus)
async def trigger_scrape(background_tasks: BackgroundTasks):
    if not GITHUB_SCRAPE_ENABLED:
        raise HTTPException(status_code=400, detail="GitHub scraping disabled. Set GITHUB_TOKEN.")

    with _db_lock:
        scraping = is_scraping
        lu = last_updated
        count = len(projects_db)

    if scraping:
        return ScrapeStatus(status="running", message="Scrape already in progress",
                            last_updated=lu.isoformat() if lu else None, projects_count=count)

    background_tasks.add_task(run_full_scrape)
    return ScrapeStatus(status="started", message="GitHub search-only scrape started",
                        last_updated=lu.isoformat() if lu else None, projects_count=count)

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)