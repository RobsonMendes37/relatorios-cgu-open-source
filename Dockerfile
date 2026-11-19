FROM python:3.13-slim

WORKDIR /app

# Install system dependencies including Tesseract for Portuguese OCR
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    tesseract-ocr \
    tesseract-ocr-por \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY src/ ./src/

RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir .

ENV CGU_DATA_DIR=/app/data
ENV CGU_DB_PATH=/app/data/cgu_lakehouse.db
ENV CGU_PDF_DIR=/app/data/pdfs

EXPOSE 8000

CMD ["python3", "-m", "cgu_lakehouse.cli", "serve", "--host", "0.0.0.0", "--port", "8000"]
