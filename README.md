# Hackathon Ideas Explorer

A full-stack web app for discovering and exploring hackathon project ideas. The backend scrapes GitHub and Devpost for hackathon-related repositories and projects, stores them in SQLite, and serves them via a FastAPI REST API. The frontend provides an interactive, topic-based explorer with search, filters, and sorting.

---

## Project Structure

```
hackathon-ideas/
├── backend/
│   ├── main.py              # FastAPI server + scraping logic
│   ├── requirements.txt     # Python dependencies
│   ├── .env                  # Environment variables (create from .env.example)
│   └── scrape_state.db      # SQLite DB (auto-created on first run)
├── frontend/
│   └── index.html           # Single-page HTML/CSS/JS frontend
└── README.md
```

---

## Features

- **Multi-source scraping**: GitHub (search API) and Devpost
- **Persistent storage**: SQLite for incremental scraping and fast startup
- **REST API**: Paginated projects, search, source filter, stats
- **Optional scheduler**: Daily scrape at 6:00 AM ET (requires `apscheduler`)
- **Interactive frontend**: Topic-based browsing, search, language filter, sort by stars/forks/latest

---

## Quick Start

### 1. Backend Setup

```bash
cd hackathon-ideas
python3 -m venv venv
source venv/bin/activate   # On Windows: venv\Scripts\activate
cd backend
pip install -r requirements.txt

# Optional: for daily scheduled scrapes
pip install apscheduler
```

### 2. Environment Variables

Create `backend/.env` (or copy from `.env.example`):

```env
# Required for GitHub scraping (60 req/hr without token; 5000/hr with token)
GITHUB_TOKEN=your_github_token_here

# Server settings
HOST=0.0.0.0
PORT=8000
```

**GitHub token**: Create at [GitHub Settings → Developer settings → Personal access tokens](https://github.com/settings/tokens). Without a token, GitHub scraping is disabled to avoid rate limits (60 requests/hour).

### 3. Run the Backend

```bash
cd backend
uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

API will be available at:
- **API root**: http://localhost:8000
- **Swagger docs**: http://localhost:8000/docs
- **ReDoc**: http://localhost:8000/redoc

### 4. Run the Frontend

```bash
cd frontend
python3 -m http.server 3000
```

Open **http://localhost:3000** in your browser.

---

## API Reference

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/` | API info (docs, config status) |
| `GET` | `/projects` | List projects (paginated, searchable) |
| `GET` | `/stats` | Total count, sources, last updated |
| `POST` | `/scrape` | Trigger a full scrape (background) |

### GET /projects

Query parameters:

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `source` | string | - | Filter by source: `GitHub`, `Devpost`, `Curated Ideas` |
| `q` | string | - | Search in title, description, topics |
| `page` | int | 1 | Page number |
| `per_page` | int | 10 | Items per page (max 5000) |

Example:
```
GET /projects?per_page=100&q=ai&source=GitHub
```

---

## Environment Variables (Backend)

| Variable | Default | Description |
|----------|---------|-------------|
| `GITHUB_TOKEN` | - | GitHub personal access token (required for scraping) |
| `GITHUB_SCRAPE_ENABLED` | `true` | Enable GitHub scraping (only if token set) |
| `AUTO_SCRAPE_ON_STARTUP` | `true` | Run scrape on server startup |
| `REQUEST_DELAY` | `0.4` | Delay between API calls (seconds) |
| `MAX_RETRIES` | `4` | Retries per request |
| `MIN_STARS` | `30` | Minimum GitHub stars to include |
| `MIN_FORKS` | `5` | Minimum forks to include |
| `MAX_GITHUB_REPOS_PER_RUN` | `400` | Max repos to keep per scrape run |

---

## Stopping Processes

**Kill backend (uvicorn):**
```bash
pkill -9 -f "uvicorn main:app"
# Or: lsof -ti :8000 | xargs kill -9
```

**Kill frontend (http.server):**
```bash
lsof -ti :3000 | xargs kill -9
```

**Kill all project processes:**
```bash
pkill -9 -f "uvicorn main:app"
lsof -ti :8000 | xargs kill -9
lsof -ti :3000 | xargs kill -9
```

---

## Data Flow

1. **Startup**: Backend loads projects from `scrape_state.db` into memory.
2. **Scraping**: On startup (if enabled) or via `POST /scrape`, the server fetches from GitHub and Devpost, deduplicates, and upserts into SQLite.
3. **API**: `/projects` serves from in-memory store for fast responses.
4. **Frontend**: Fetches from `http://localhost:8000`, groups by topic, and renders the explorer.

---

## Tech Stack

- **Backend**: Python 3.11+, FastAPI, Uvicorn, Requests, BeautifulSoup4, Pydantic, SQLite
- **Frontend**: Vanilla HTML/CSS/JS (no build step)
- **Optional**: APScheduler for cron-style daily scrapes

---

## License

MIT
