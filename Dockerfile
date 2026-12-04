# syntax=docker/dockerfile:1

FROM node:22-slim AS node-runtime

FROM python:3.11-slim

# yt-dlp uses Node to solve YouTube's JavaScript challenges.
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node

# FFmpeg is required at runtime for audio streaming
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install dependencies first to leverage Docker layer caching
COPY requirements.txt .
RUN pip install --no-cache-dir -U pip \
    && pip install --no-cache-dir -r requirements.txt

COPY . .

# Run as a non-root user
RUN useradd --create-home --shell /bin/bash appuser \
    && chown -R appuser:appuser /app
USER appuser

CMD ["python3", "main.py"]
