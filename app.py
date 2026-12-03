import asyncio
import os
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from google import genai
from pydantic import BaseModel

load_dotenv()

# --- CONFIGURATION (Easy to adjust during live interview) ---
DB_FILE = "uptime.db"
CHECK_INTERVAL_SECONDS = 60
SLOW_THRESHOLD_MS = 2000
TIMEOUT_SECONDS = 5.0
GEMINI_MODEL = "gemini-3.8-flash"

gemini_client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))


def get_db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS websites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT,
                url TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS checks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                site_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                ms INTEGER NOT NULL,
                ai_reason TEXT,
                checked_at TEXT NOT NULL,
                FOREIGN KEY (site_id) REFERENCES websites(id) ON DELETE CASCADE
            )
        """)


def explain_with_ai(url: str, status: str, raw_error: str) -> str:
    """Translates technical HTTP/network errors into plain English."""
    if not os.getenv("GEMINI_API_KEY"):
        return f"{raw_error} (Add GEMINI_API_KEY in .env for AI explanation)"
    try:
        prompt = (
            f"A website health check for {url} returned status '{status}' "
            f"with technical detail: '{raw_error}'. "
            "Explain the likely cause in 1 short, plain-English sentence for a non-technical user. "
            "Do not use markdown or jargon."
        )
        response = gemini_client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt,
        )
        return response.text.strip()
    except Exception:
        return f"Unable to reach site ({raw_error})."


async def check_site(site_id: int, url: str):
    """Pings a single URL, measures latency, classifies status, and stores the result."""
    start = time.perf_counter()
    status = "DOWN"
    raw_error = ""

    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=True) as client:
            resp = await client.get(url)
        elapsed_ms = int((time.perf_counter() - start) * 1000)

        if 200 <= resp.status_code < 400:
            if elapsed_ms >= SLOW_THRESHOLD_MS:
                status = "SLOW"
                raw_error = f"HTTP {resp.status_code} but took {elapsed_ms}ms"
            else:
                status = "UP"
        else:
            status = "DOWN"
            raw_error = f"HTTP {resp.status_code} {resp.reason_phrase}"
    except httpx.TimeoutException:
        elapsed_ms = int(TIMEOUT_SECONDS * 1000)
        raw_error = f"Request timed out after {TIMEOUT_SECONDS}s"
    except Exception as exc:
        elapsed_ms = int((time.perf_counter() - start) * 1000)
        raw_error = str(exc) or exc.__class__.__name__

    ai_reason = None
    if status in ("DOWN", "SLOW"):
        # Reuse previous explanation if the exact same failure just happened
        with get_db() as conn:
            prev = conn.execute(
                "SELECT status, ai_reason FROM checks WHERE site_id = ? ORDER BY id DESC LIMIT 1",
                (site_id,),
            ).fetchone()
        if prev and prev["status"] == status and prev["ai_reason"]:
            ai_reason = prev["ai_reason"]
        else:
            ai_reason = await asyncio.to_thread(explain_with_ai, url, status, raw_error)

    now_iso = datetime.now(timezone.utc).isoformat()
    with get_db() as conn:
        conn.execute(
            "INSERT INTO checks (site_id, status, ms, ai_reason, checked_at) VALUES (?, ?, ?, ?, ?)",
            (site_id, status, elapsed_ms, ai_reason, now_iso),
        )


async def monitor_loop():
    """Runs automated checks for all websites every CHECK_INTERVAL_SECONDS."""
    while True:
        await asyncio.sleep(CHECK_INTERVAL_SECONDS)
        with get_db() as conn:
            sites = conn.execute("SELECT id, url FROM websites").fetchall()
        if sites:
            await asyncio.gather(*(check_site(s["id"], s["url"]) for s in sites))


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    task = asyncio.create_task(monitor_loop())
    yield
    task.cancel()


app = FastAPI(title="Website Uptime Monitor", lifespan=lifespan)


class SiteCreate(BaseModel):
    name: str = ""
    url: str


@app.get("/")
def serve_home():
    return FileResponse("index.html")


@app.get("/api/sites")
def list_sites():
    with get_db() as conn:
        sites = conn.execute("SELECT id, name, url FROM websites ORDER BY id DESC").fetchall()
        result = []
        for s in sites:
            history = conn.execute(
                "SELECT status, ms, ai_reason, checked_at FROM checks WHERE site_id = ? ORDER BY id DESC LIMIT 20",
                (s["id"],),
            ).fetchall()
            counts = conn.execute(
                "SELECT COUNT(*) AS total, SUM(CASE WHEN status != 'DOWN' THEN 1 ELSE 0 END) AS ok FROM checks WHERE site_id = ?",
                (s["id"],),
            ).fetchone()

            total = counts["total"] or 0
            ok = counts["ok"] or 0
            uptime_pct = round((ok / total) * 100, 1) if total > 0 else 100.0
            latest = history[0] if history else None

            result.append({
                "id": s["id"],
                "name": s["name"] or s["url"],
                "url": s["url"],
                "status": latest["status"] if latest else "PENDING",
                "ms": latest["ms"] if latest else 0,
                "ai_reason": latest["ai_reason"] if latest else None,
                "checked_at": latest["checked_at"] if latest else None,
                "uptime_pct": uptime_pct,
                "history": [dict(h) for h in reversed(history)],
            })
    return result


@app.post("/api/sites")
async def add_site(payload: SiteCreate):
    url = payload.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="URL is required")
    if not url.startswith(("http://", "https://")):
        url = "https://" + url

    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO websites (name, url) VALUES (?, ?)",
            (payload.name.strip(), url),
        )
        site_id = cur.lastrowid

    await check_site(site_id, url)
    return {"id": site_id, "url": url}


@app.post("/api/sites/{site_id}/check")
async def trigger_check(site_id: int):
    with get_db() as conn:
        site = conn.execute("SELECT id, url FROM websites WHERE id = ?", (site_id,)).fetchone()
    if not site:
        raise HTTPException(status_code=404, detail="Website not found")
    await check_site(site["id"], site["url"])
    return {"ok": True}


@app.delete("/api/sites/{site_id}")
def delete_site(site_id: int):
    with get_db() as conn:
        conn.execute("DELETE FROM websites WHERE id = ?", (site_id,))
    return {"ok": True}