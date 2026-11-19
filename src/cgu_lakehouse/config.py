"""Configuration for CGU Audit Lakehouse."""

import os
from pathlib import Path

# Paths
BASE_DIR = Path(__file__).resolve().parent.parent.parent
DATA_DIR = Path(os.getenv("CGU_DATA_DIR", str(BASE_DIR / "data")))
DB_PATH = Path(os.getenv("CGU_DB_PATH", str(DATA_DIR / "cgu_lakehouse.db")))
PDF_DIR = Path(os.getenv("CGU_PDF_DIR", str(DATA_DIR / "pdfs")))

# Ensure directories exist
DATA_DIR.mkdir(parents=True, exist_ok=True)
PDF_DIR.mkdir(parents=True, exist_ok=True)

# CGU e-Aud API
EAUD_SEARCH_API_URL = os.getenv(
    "EAUD_SEARCH_API_URL", "https://eaud.cgu.gov.br/api/relatorios/pesquisa"
)
EAUD_DOWNLOAD_URL_TEMPLATE = os.getenv(
    "EAUD_DOWNLOAD_URL_TEMPLATE", "https://eaud.cgu.gov.br/relatorios/download/{id}"
)

# Crawler Settings
DEFAULT_PAGE_SIZE = 50
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 CGU-Lakehouse/1.0"
)
REQUEST_TIMEOUT_SECONDS = 30
MAX_RETRIES = 3

# Gemini API / AI Settings
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
EMBEDDING_MODEL_NAME = os.getenv(
    "EMBEDDING_MODEL_NAME", "sentence-transformers/all-MiniLM-L6-v2"
)
EMBEDDING_DIM = 384
