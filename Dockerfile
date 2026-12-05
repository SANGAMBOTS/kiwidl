FROM rust:slim AS rust-builder
WORKDIR /build
COPY rust-extractor/Cargo.toml ./Cargo.toml
COPY rust-extractor/src ./src
RUN cargo build --release

FROM golang:1.24-alpine AS go-builder
WORKDIR /gobuild
COPY ig-extractor/go.mod ig-extractor/go.sum ./
RUN go mod download
COPY ig-extractor/ ./
RUN CGO_ENABLED=0 go build -o /ig-extractor .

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

# Copy compiled Rust & Go extractor binaries
COPY --from=rust-builder /build/target/release/rust-extractor /usr/local/bin/rust-extractor
COPY --from=go-builder /ig-extractor /usr/local/bin/ig-extractor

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
