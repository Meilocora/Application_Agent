"""Central configuration, read from environment variables (.env)."""

import os
from pathlib import Path

from dotenv import load_dotenv

# Runs once, on the first import of this module - before any other module reads a setting.
load_dotenv(override=True)

# src/application_agent/config.py -> three levels up is the project root.
ROOT_DIR = Path(__file__).resolve().parents[2]

FAST_MODEL = os.getenv("APP_FAST_MODEL", "gpt-5.4-mini")
# Stronger model, only used for writing cover letters - quality matters more than cost there.
WRITER_MODEL = os.getenv("APP_WRITER_MODEL", "gpt-5.5")
# Each cover letter draft is reviewed; at most this many revisions follow.
MAX_REVISIONS = int(os.getenv("APP_MAX_REVISIONS", "2"))

# USD per 1M tokens: (input, cached input, output). Prices change - check
# https://openai.com/api/pricing and add an entry when you switch models via APP_*_MODEL.
MODEL_PRICES: dict[str, tuple[float, float, float]] = {
    "gpt-5.4-mini": (0.75, 0.075, 4.50),
    "gpt-5.5": (5.00, 0.50, 30.00),
}

# Optional: without it, commute times are skipped.
GOOGLE_MAPS_API_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "")

# How many postings the scout shortlists, and how many of them are assessed at the same time.
MAX_SHORTLIST = int(os.getenv("APP_MAX_SHORTLIST", "8"))
MAX_PARALLEL_MATCHES = int(os.getenv("APP_MAX_PARALLEL_MATCHES", "4"))

DATA_DIR = Path(os.getenv("APP_DATA_DIR", ROOT_DIR / "data"))
# Your CV, certificates, project descriptions (PDF, Markdown or text).
PROFILE_DIR = Path(os.getenv("APP_PROFILE_DIR", DATA_DIR / "profile"))
# All assessed postings - the single source of truth. The Excel file is only a view of it.
DB_PATH = DATA_DIR / "jobs.db"
EXCEL_PATH = DATA_DIR / "jobs.xlsx"
# Cover letters and search reports (.docx).
OUTPUT_DIR = DATA_DIR / "output"

# Port of the local web UI (uv run application-ui).
UI_PORT = int(os.getenv("APP_UI_PORT", "8080"))
