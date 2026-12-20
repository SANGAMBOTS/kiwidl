FROM python:3.12-slim
ENV BOT_HTTP_ENABLED=1 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt yt-dlp
COPY bot.py config.py api_client.py panel.py delivery.py language.py storage.py ./
CMD ["python", "bot.py"]
