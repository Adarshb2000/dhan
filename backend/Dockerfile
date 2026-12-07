FROM python:3.12-slim

WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    cmake \
    libpq-dev \
    poppler-utils \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for better caching
COPY requirements.txt requirements-ai.txt ./

# Install Python dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Heavy AI libraries (llama-cpp-python compiles from source: slow, needs g++/cmake)
RUN pip install --no-cache-dir -r requirements-ai.txt

# Copy application code
COPY . .

# Create non-root user
# /data is the shared volume (receipts, OCR output, GGUF models). Create it owned by
# appuser so a fresh named volume inherits that ownership on first mount.
RUN useradd -m -u 1000 appuser \
    && mkdir -p /data/receipts /data/ocr_outputs /data/models \
    && chown -R appuser:appuser /app /data
USER appuser

EXPOSE 8000