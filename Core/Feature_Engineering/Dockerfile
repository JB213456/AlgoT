FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 FEATURE_CACHE_PATH=/tmp/algot-features.sqlite3
WORKDIR /app
RUN apt-get update && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock
COPY pyproject.toml ./
COPY feature_engineering ./feature_engineering
RUN pip install --no-cache-dir --no-deps . && useradd --uid 10001 --create-home algot
USER 10001
EXPOSE 8080
CMD ["uvicorn", "feature_engineering.api:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
