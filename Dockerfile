FROM python:3.12-slim

# Install system deps: ffmpeg, aria2, curl
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    aria2 \
    curl \
    unzip \
    && rm -rf /var/lib/apt/lists/*

# Install Deno (for yt-dlp YouTube JS challenge solver)
RUN curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh

WORKDIR /app

# Copy requirements and install Python deps
COPY api/requirements.txt ./api/requirements.txt
COPY bot/requirements.txt ./bot/requirements.txt
RUN pip install --no-cache-dir -r api/requirements.txt \
    && pip install --no-cache-dir -r bot/requirements.txt \
    && pip install --no-cache-dir -U yt-dlp

# Copy source code
COPY api/ ./api/
COPY bot/ ./bot/
COPY dist/ ./dist/
# cookies.txt is injected via Render Secret Files at /app/cookies.txt
# (not committed to git for security)
COPY start.sh ./start.sh
RUN chmod +x start.sh

EXPOSE 8000

CMD ["bash", "start.sh"]
