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
RUN useradd -m -u 1000 appuser && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000