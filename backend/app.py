"""Entrypoint for hosts that look for `backend.app:app` (Vercel), and for `uvicorn backend.app:app`.

The app is built from environment variables (and `.env` when present) when this module is imported.
"""

from .web import app_from_env

app = app_from_env()

