# Website Uptime Monitor

A lightweight full-stack web application that monitors websites automatically, tracks uptime percentage and response times, and uses Google Gemini to translate technical errors into plain-English explanations.

## Tech Stack
- **Backend:** Python, FastAPI, Uvicorn, `httpx` (async HTTP requests)
- **Database:** SQLite (`sqlite3`, auto-initialized on startup)
- **Frontend:** Vanilla HTML, CSS, JavaScript, Chart.js
- **AI Model:** Google Gemini (`gemini-3.8-flash` via `google-genai`)

## How to Run Locally
1. Install dependencies:
   ```bash
   python -m pip install fastapi "uvicorn[standard]" httpx google-genai python-dotenv