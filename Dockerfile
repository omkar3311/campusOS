FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    APP_ENV=production \
    HOST=0.0.0.0 \
    PORT=8000 \
    RELOAD=false \
    LOG_LEVEL=INFO \
    HF_HOME=/app/.cache/huggingface

WORKDIR /app

# System libraries needed for PyMuPDF / build fallbacks
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Install CPU-only PyTorch first to avoid large CUDA wheels
RUN pip install --index-url https://download.pytorch.org/whl/cpu torch

# Install unified CampusOS Python dependencies
COPY requirements.txt .
RUN pip install -r requirements.txt

# Pre-download shared embedding and cross-encoder weights at build time
RUN python -c "from sentence_transformers import SentenceTransformer, CrossEncoder; \
    SentenceTransformer('sentence-transformers/all-MiniLM-L6-v2'); \
    CrossEncoder('cross-encoder/ms-marco-MiniLM-L-6-v2')"

# Copy application code (excludes application/, logs, uploads, .env via .dockerignore)
COPY . .

# Create runtime directories and run as a non-root user
RUN useradd -m -u 1000 campusos \
    && mkdir -p /app/helpdesk_agent/data/chroma_db \
                /app/helpdesk_agent/logs \
                /app/study_agent/data/user_sessions \
                /app/study_agent/logs \
                /app/resume_agent/data/chroma_db \
                /app/resume_agent/web/uploads \
                /app/resume_agent/logs \
    && chown -R campusos:campusos /app

USER campusos

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

# Single worker keeps shared ML models loaded once and preserves in-memory agent sessions.
CMD ["python", "main.py"]
