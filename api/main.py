import asyncio
import http.cookiejar
import json
import logging
import os
import re
import shutil
import subprocess
import time
import urllib.request
import uuid
import zipfile

if __package__:
    from . import media_quality as media, transfer
else:
    import transfer
    import media_quality as media

# Crucial: strip PM2 IPC variable so child processes (like Deno JS challenge solver) don't crash
os.environ.pop("NODE_CHANNEL_FD", None)
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Dict, List, Optional

logger = logging.getLogger("kiwiapi")

from dotenv import load_dotenv
from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# Load environment variables
ENV_FILE = Path("/opt/kiwiapi/.env")
if ENV_FILE.exists():
    load_dotenv(ENV_FILE)
else:
    load_dotenv()

API_KEYS_RAW = os.getenv("API_KEYS", "").strip()
API_KEYS = {k.strip() for k in API_KEYS_RAW.split(",") if k.strip()}
WEB_KEY = os.getenv("WEB_KEY", "").strip()
ALLOWED_ORIGINS_RAW = os.getenv("ALLOWED_ORIGINS", "https://dl.kiwiapi.net").strip()
ALLOWED_ORIGINS = [o.strip() for o in ALLOWED_ORIGINS_RAW.split(",") if o.strip()]
TMP_DIR = Path(os.getenv("TMP_DIR", "/var/lib/kiwiapi/tmp"))
MAX_SECONDS = int(os.getenv("MAX_SECONDS", "1800"))
DEV_MODE = os.getenv("DEV", "0") == "1"

# Gemini Multimodal AI Key (gemini-2.5-flash for Anime & Clip Recognition)
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip() or os.getenv("GOOGLE_API_KEY", "").strip()
try:
    from google import genai
    from google.genai import types
    GENAI_AVAILABLE = True
except ImportError:
    GENAI_AVAILABLE = False
    genai = None
    types = None

if GEMINI_API_KEY and GENAI_AVAILABLE:
    logger.info("Gemini AI API configured for Hybrid Anime Identification (gemini-2.5-flash)")
elif not GEMINI_API_KEY:
    logger.warning("GEMINI_API_KEY not configured - anime identification will use visual trace.moe pipeline")
else:
    logger.warning("google-genai package not available - anime identification will use visual trace.moe pipeline")

# Refuse startup if keys are not configured (unless DEV=1)
if not DEV_MODE and not API_KEYS and not WEB_KEY:
    raise RuntimeError("KiwiAPI startup aborted: Both API_KEYS and WEB_KEY are empty in .env")

TMP_DIR.mkdir(parents=True, exist_ok=True)


# In-memory Rate Limiting for WEB_KEY (e.g. 60 requests per minute per IP)
ip_request_timestamps: Dict[str, List[float]] = defaultdict(list)
RATE_LIMIT_WINDOW = 60.0
RATE_LIMIT_MAX = 60

# In-memory Job Store
jobs: Dict[str, dict] = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Background periodic cleanup loop (every 5 minutes, removes files > 30 minutes)
    async def cleanup_loop():
        while True:
            await asyncio.sleep(300)
            now = time.time()
            cutoff = now - MAX_SECONDS
            # 1. Clean temporary files/folders from disk
            try:
                for item in TMP_DIR.iterdir():
                    try:
                        mtime = item.stat().st_mtime
                        if mtime < cutoff:
                            if item.is_dir():
                                shutil.rmtree(item, ignore_errors=True)
                            else:
                                item.unlink(missing_ok=True)
                    except Exception:
                        pass
            except Exception:
                pass

            # 2. Clean expired entries from memory job store
            expired = [jid for jid, info in list(jobs.items()) if info.get("created_at", 0) < cutoff]
            for jid in expired:
                jobs.pop(jid, None)

    task = asyncio.create_task(cleanup_loop())
    yield
    task.cancel()


API_DESCRIPTION = """
## 🥝 KiwiAPI Developer Integration Guide

KiwiAPI is a high-speed, asynchronous media metadata, download and recognition API supporting **YouTube, Instagram, TikTok, Pinterest, Twitter/X, Facebook**, and more.

---

### 🔑 Authentication
All requests (except public static assets) require an API key passed via the header:
```http
X-API-Key: <YOUR_API_KEY>
Content-Type: application/json
```

---

### 🚀 Asynchronous Download Architecture (3 Steps)
Media downloads are handled asynchronously so long video encodings (e.g., 1080p, 4K) never time out:

1. **Get Media Information**: `POST /v1/info`
   - Send `{ "url": "..." }`
   - Returns media title, duration, author, thumbnail, and all available video/audio/image qualities.

2. **Queue Download Job**: `POST /v1/download`
   - Send `{ "url": "...", "type": "video", "quality": "720p" }`
   - Returns `{ "id": "<job_id>", "job_id": "<job_id>" }` immediately.

3. **Poll Status & Download**: `GET /v1/jobs/{job_id}`
   - Poll every 1-2 seconds until status changes from `"running"` to `"done"`.
   - When `"done"`, download the direct file stream at `GET /v1/files/{job_id}`.

---

### 🤖 Telegram Bot Integration (Python Example)
```python
import aiohttp
import asyncio

class KiwiDownloader:
    def __init__(self, api_key: str, base_url: str = "https://api.kiwiapi.net"):
        self.base_url = base_url.rstrip("/")
        self.headers = {"X-API-Key": api_key, "Content-Type": "application/json"}

    async def get_info(self, url: str) -> dict:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{self.base_url}/v1/info", json={"url": url}, headers=self.headers) as resp:
                return await resp.json()

    async def download_media(self, url: str, media_type: str = "video", quality: str = "720p") -> str:
        async with aiohttp.ClientSession() as session:
            # 1. Start Job
            async with session.post(f"{self.base_url}/v1/download", 
                                    json={"url": url, "type": media_type, "quality": quality}, 
                                    headers=self.headers) as resp:
                data = await resp.json()
                job_id = data.get("job_id") or data.get("id")

            # 2. Poll Status
            for _ in range(30):
                await asyncio.sleep(2)
                async with session.get(f"{self.base_url}/v1/jobs/{job_id}", headers=self.headers) as status_resp:
                    job = await status_resp.json()
                    if job.get("status") == "done":
                        return f"{self.base_url}/v1/files/{job_id}"
                    elif job.get("status") == "failed":
                        raise Exception(job.get("error", "Download failed"))

            raise TimeoutError("Download timed out")
```

---

### 🌐 Website / App Integration (JavaScript / Fetch)
```javascript
const KIWI_API = "https://api.kiwiapi.net";
const API_KEY = "YOUR_API_KEY";

// 1. Fetch info and available formats
async function getMediaInfo(url) {
  const res = await fetch(`${KIWI_API}/v1/info`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-API-Key": API_KEY },
    body: JSON.stringify({ url })
  });
  return await res.json();
}

// 2. Start Download and Poll
async function downloadFile(url, type = "video", quality = "720p") {
  const start = await fetch(`${KIWI_API}/v1/download`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-API-Key": API_KEY },
    body: JSON.stringify({ url, type, quality })
  });
  const { job_id } = await start.json();

  while (true) {
    await new Promise(r => setTimeout(r, 2000));
    const poll = await fetch(`${KIWI_API}/v1/jobs/${job_id}`, {
      headers: { "X-API-Key": API_KEY }
    });
    const data = await poll.json();
    if (data.status === "done") {
      window.location.href = `${KIWI_API}/v1/files/${job_id}`;
      return;
    } else if (data.status === "failed") {
      throw new Error(data.error);
    }
  }
}
```

---

### ⚡ Quick cURL Test
```bash
# 1. Fetch Info
curl -X POST https://api.kiwiapi.net/v1/info \\
     -H "X-API-Key: YOUR_API_KEY" \\
     -H "Content-Type: application/json" \\
     -d '{"url":"https://www.instagram.com/reel/DgAaOG-PGSH/"}'

# 2. Queue Download
curl -X POST https://api.kiwiapi.net/v1/download \\
     -H "X-API-Key: YOUR_API_KEY" \\
     -H "Content-Type: application/json" \\
     -d '{"url":"https://www.instagram.com/reel/DgAaOG-PGSH/","type":"video","quality":"720p"}'
```
"""

app = FastAPI(
    title="KiwiAPI Documentation & Endpoints",
    version="1.0.0",
    description=API_DESCRIPTION,
    lifespan=lifespan,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if DEV_MODE else ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_client_ip(request: Request) -> str:
    cf_ip = request.headers.get("cf-connecting-ip")
    if cf_ip:
        return cf_ip.strip()
    x_forwarded = request.headers.get("x-forwarded-for")
    if x_forwarded:
        return x_forwarded.split(",")[0].strip()
    if request.client:
        return request.client.host
    return "127.0.0.1"


async def verify_api_key(
    request: Request,
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
):
    if DEV_MODE and not API_KEYS and not WEB_KEY:
        return True

    if not x_api_key:
        raise HTTPException(status_code=401, detail="Missing X-API-Key header")

    key = x_api_key.strip()
    if key in API_KEYS:
        return True

    if WEB_KEY and key == WEB_KEY:
        # Verify Origin header
        origin = request.headers.get("origin") or request.headers.get("referer")
        if not DEV_MODE:
            if not origin:
                raise HTTPException(status_code=403, detail="Origin header required for Web Key")
            origin_clean = origin.rstrip("/")
            if not any(origin_clean.startswith(allowed.rstrip("/")) for allowed in ALLOWED_ORIGINS):
                raise HTTPException(status_code=403, detail="Unauthorized Origin for Web Key")

        # Rate Limit per client IP
        ip = get_client_ip(request)
        now = time.time()
        timestamps = [t for t in ip_request_timestamps[ip] if now - t < RATE_LIMIT_WINDOW]
        if len(timestamps) >= RATE_LIMIT_MAX:
            raise HTTPException(status_code=429, detail="Rate limit exceeded. Try again in a minute.")
        timestamps.append(now)
        ip_request_timestamps[ip] = timestamps
        return True

    raise HTTPException(status_code=401, detail="Invalid API key")


class InfoRequest(BaseModel):
    url: str


class DownloadRequest(BaseModel):
    url: str
    type: str  # "video", "audio", "image"
    quality: str = "best"
    album: bool = False


def format_duration(seconds: Optional[float]) -> str:
    if not seconds:
        return ""
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def find_cookies_file() -> Optional[Path]:
    cookie_paths = [
        Path(os.getenv("COOKIES_FILE", "/opt/kiwiapi/cookies.txt")),
        Path("/etc/secrets/cookies.txt"),
        Path("/app/cookies.txt"),
        Path("cookies.txt"),
        Path(__file__).resolve().parent / "cookies.txt",
        Path(__file__).resolve().parent.parent / "cookies.txt",
        Path("/opt/kiwiapi/cookies.txt"),
        Path("/opt/kiwiapi/api/cookies.txt"),
    ]
    for cp in cookie_paths:
        if cp.exists():
            return cp
    return None


def id_to_pk(shortcode: str) -> int:
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    pk = 0
    for char in shortcode:
        pk = (pk * 64) + alphabet.index(char)
    return pk


def fetch_instagram_media_info_direct(shortcode: str, cookie_file: Optional[Path] = None) -> Optional[dict]:
    try:
        media_id = id_to_pk(shortcode)
    except Exception:
        return None

    url = f"https://www.instagram.com/api/v1/media/{media_id}/info/"
    headers = {
        "X-IG-App-ID": "936619743392459",
        "X-ASBD-ID": "129477",
        "Origin": "https://www.instagram.com",
        "Referer": f"https://www.instagram.com/p/{shortcode}/",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "*/*",
    }

    try:
        if cookie_file and cookie_file.exists():
            cj = http.cookiejar.MozillaCookieJar(str(cookie_file))
            cj.load(ignore_discard=True, ignore_expires=True)
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
        else:
            opener = urllib.request.build_opener()

        req = urllib.request.Request(url, headers=headers)
        with opener.open(req, timeout=12) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            items = data.get("items", [])
            if items:
                return items[0]
    except Exception as e:
        logger.warning(f"Direct IG extraction failed for {shortcode}: {e}")
    return None


DIST_DIR = Path(__file__).resolve().parent.parent / "dist"
if (DIST_DIR / "assets").exists():
    app.mount("/assets", StaticFiles(directory=str(DIST_DIR / "assets")), name="assets")


@app.get("/og-image.png")
def og_image():
    img = DIST_DIR / "og-image.png"
    if img.exists():
        return FileResponse(img)
    raise HTTPException(status_code=404, detail="Not found")


@app.get("/sitemap.xml")
def sitemap():
    sm = DIST_DIR / "sitemap.xml"
    if sm.exists():
        return FileResponse(sm, media_type="application/xml")
    raise HTTPException(status_code=404, detail="Not found")


@app.get("/robots.txt")
def robots():
    rb = DIST_DIR / "robots.txt"
    if rb.exists():
        return FileResponse(rb, media_type="text/plain")
    raise HTTPException(status_code=404, detail="Not found")


@app.get("/")
def root(request: Request):
    host = request.headers.get("host", "").lower()
    index_file = DIST_DIR / "index.html"
    if index_file.exists() and not host.startswith("api."):
        return FileResponse(index_file)
    return {
        "service": "KiwiAPI",
        "status": "online",
        "version": "1.0.0",
        "docs": "/docs",
    }


@app.api_route("/health", methods=["GET", "HEAD"])
def health_check():
    now = time.time()
    bot = "disabled" if os.getenv("RUN_BOT") == "0" else "invalid_config"
    if os.getenv("RUN_BOT", "1") == "1":
        marker = Path(os.getenv("TEMP_DIR", "/tmp/kiwibot")) / ".bot-ready"
        try:
            bot = "online" if now - marker.stat().st_mtime < 90 else "stale"
        except OSError:
            bot = "waiting"
    return {"status": "ok", "time": now, "telegram_bot": bot}


@app.post("/v1/info")
async def get_media_info(payload: InfoRequest, authenticated: bool = Depends(verify_api_key)):
    url = payload.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="URL cannot be empty")

    loop = asyncio.get_running_loop()
    cp = find_cookies_file()

    # Check for Instagram shortcode (post, reel, tv)
    ig_shortcode = None
    if "instagram.com" in url.lower() or "instagr.am" in url.lower():
        m = re.search(r"/(?:p|reels?|tv|stories)/([A-Za-z0-9_-]+)", url)
        if m:
            ig_shortcode = m.group(1)

    # Primary Instagram Reels/Posts extractor: cookie-free Go ig-extractor (AnayaReels)
    if ig_shortcode:
        try:
            def _ig_extract():
                req = urllib.request.Request(
                    "http://127.0.0.1:8002/extract",
                    data=json.dumps({"url": url}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=20) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            ig_data = await loop.run_in_executor(None, _ig_extract)
            if ig_data.get("success") and ig_data.get("video_url"):
                return {
                    "title": (ig_data.get("title") or f"Reel by {ig_data.get('author') or 'instagram'}")[:60],
                    "author": ig_data.get("author") or "instagram",
                    "duration": "",
                    "thumbnail": ig_data.get("thumbnail") or "",
                    "video": [{"label": "Best available MP4", "size": "Source quality"}],
                    "audio": [{"label": "MP3 320 kbps", "size": "High Quality"}],
                    "images": [],
                }
        except Exception as ig_err:
            logger.warning(f"Go ig-extractor /info fallback: {ig_err}")

    # For Instagram photo/carousel posts, fetch directly from Instagram API
    if ig_shortcode:
        ig_item = await loop.run_in_executor(None, fetch_instagram_media_info_direct, ig_shortcode, cp)
        if ig_item:
            media_type = ig_item.get("media_type")  # 1 = photo, 2 = video, 8 = carousel
            user = ig_item.get("user", {})
            username = user.get("username", "instagram_user")
            caption_obj = ig_item.get("caption") or {}
            caption_text = caption_obj.get("text", "")
            title = caption_text[:60].strip() if caption_text else f"Post by {username}"

            image_options = []
            video_options = []

            if media_type == 1:
                # Single photo post
                candidates = ig_item.get("image_versions2", {}).get("candidates", [])
                best_img = candidates[0].get("url", "") if candidates else ""
                thumbnail = best_img
                if best_img:
                    w = candidates[0].get("width", 1080)
                    h = candidates[0].get("height", 1350)
                    image_options.append({
                        "label": "Original JPG Plate",
                        "size": f"{w}x{h} HD",
                        "url": best_img,
                    })
                return {
                    "title": title,
                    "author": username,
                    "duration": "",
                    "thumbnail": thumbnail,
                    "video": [],
                    "audio": [],
                    "images": image_options,
                }
            elif media_type == 8:
                # Carousel post
                carousel = ig_item.get("carousel_media", [])
                thumbnail = ""
                for idx, c in enumerate(carousel, start=1):
                    c_type = c.get("media_type")
                    if c_type == 1:
                        c_candidates = c.get("image_versions2", {}).get("candidates", [])
                        if c_candidates:
                            c_url = c_candidates[0].get("url", "")
                            if not thumbnail:
                                thumbnail = c_url
                            w = c_candidates[0].get("width", 1080)
                            h = c_candidates[0].get("height", 1350)
                            image_options.append({
                                "label": f"Plate {idx:02d}",
                                "size": f"{w}x{h} HD",
                                "url": c_url,
                            })
                    elif c_type == 2:
                        vids = c.get("video_versions", [])
                        if vids:
                            video_options.append({
                                "label": f"Video Clip {idx:02d} (720p)",
                                "size": "HD MP4",
                            })
                return {
                    "title": title,
                    "author": username,
                    "duration": "",
                    "thumbnail": thumbnail,
                    "video": video_options,
                    "audio": [],
                    "images": image_options,
                }

    # Primary extractor: Rust Innertube microservice for YouTube/Shorts
    if "youtube.com" in url.lower() or "youtu.be" in url.lower():
        try:
            def _rust_info():
                req = urllib.request.Request(
                    "http://127.0.0.1:8001/extract",
                    data=json.dumps({"url": url}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            rdata = await loop.run_in_executor(None, _rust_info)
            if rdata.get("success") and rdata.get("formats"):
                dur_sec = rdata.get("duration") or 0
                dur_str = f"{dur_sec // 60}:{dur_sec % 60:02d}" if dur_sec else ""
                seen_q = set()
                video_opts = []
                for f in sorted(rdata["formats"], key=media.rank, reverse=True):
                    if f.get("has_video"):
                        q = f"{media.dimensions(f)}p" if media.dimensions(f) else "Best available"
                        if q not in seen_q:
                            seen_q.add(q)
                            video_opts.append({"label": f"{q} MP4", "size": "High Quality"})
                return {
                    "title": rdata.get("title") or "YouTube Video",
                    "author": "YouTube",
                    "duration": dur_str,
                    "thumbnail": rdata.get("thumbnail") or "",
                    "video": video_opts[:6] or [{"label": "Best available MP4", "size": "Source quality"}],
                    "audio": [
                        {"label": "MP3 320 kbps", "size": "High Quality"},
                        {"label": "M4A 256 kbps", "size": "Original Audio"},
                    ],
                    "images": [],
                }
        except Exception as re_err:
            logger.warning(f"Rust extractor /info fallback to yt-dlp: {re_err}")

    import yt_dlp

    ydl_opts = {
        "skip_download": True,
        "quiet": True,
        "no_warnings": True,
        "extract_flat": False,
        "check_formats": False,
        "format": "all",
        "format_sort": ["res", "fps", "vbr", "tbr", "size"],
        "remote_components": ["ejs:github"],
        "extractor_args": {
            "youtube": {
                "player_client": ["tv", "mweb", "web"],
            }
        },
    }
    deno_path = shutil.which("deno") or "/usr/local/bin/deno"
    if Path(deno_path).exists():
        ydl_opts["js_runtimes"] = {"deno": {"path": str(deno_path)}}

    if cp:
        ydl_opts["cookiefile"] = str(cp)

    def _extract():
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            return ydl.extract_info(url, download=False)

    try:
        info = await loop.run_in_executor(None, _extract)
    except Exception as e:
        # Fallback for Instagram if yt-dlp threw 'No video formats found'
        if ig_shortcode:
            ig_item = await loop.run_in_executor(None, fetch_instagram_media_info_direct, ig_shortcode, cp)
            if ig_item:
                user = ig_item.get("user", {})
                username = user.get("username", "instagram_user")
                caption_obj = ig_item.get("caption") or {}
                title = caption_obj.get("text", "")[:60].strip() or f"Post by {username}"
                candidates = ig_item.get("image_versions2", {}).get("candidates", [])
                thumb = candidates[0].get("url", "") if candidates else ""
                return {
                    "title": title,
                    "author": username,
                    "duration": "",
                    "thumbnail": thumb,
                    "video": [],
                    "audio": [],
                    "images": [{"label": "Original JPG Plate", "size": "HD", "url": thumb}] if thumb else [],
                }
        raise HTTPException(status_code=400, detail=f"Could not extract info: {str(e)}")

    if not info:
        raise HTTPException(status_code=404, detail="No media found at URL")

    title = info.get("title") or "Untitled media"
    author = info.get("uploader") or info.get("channel") or "Unknown"
    duration = format_duration(info.get("duration"))
    thumbnail = info.get("thumbnail") or ""

    video_options = []
    audio_options = []
    image_options = []

    # Check for formats - group by true resolution tier and select highest bitrate stream
    formats = info.get("formats", [])
    best_by_res = {}
    for f in formats:
        h = f.get("height")
        w = f.get("width")
        vcodec = f.get("vcodec", "none")
        if vcodec != "none" and (h or w):
            # Short edge represents the resolution tier (720p for 720x1280 or 1280x720)
            res = min(h, w) if (h and w) else (h or w or 0)
            if res >= 360:
                tbr = f.get("tbr") or 0
                vbr = f.get("vbr") or 0
                size = f.get("filesize") or f.get("filesize_approx") or 0
                score = size or ((vbr or tbr) * 1000)
                if res not in best_by_res or score > best_by_res[res]["score"]:
                    best_by_res[res] = {"format": f, "score": score, "size": size, "tbr": tbr, "res": res}

    for res in sorted(best_by_res.keys(), reverse=True):
        entry = best_by_res[res]
        filesize = entry["size"]
        size_str = f"{round(filesize / (1024 * 1024), 1)} MB" if filesize else "High Bitrate"
        label = f"{res}p MP4"
        video_options.append({"label": label, "size": size_str})

    if not video_options:
        video_options = [{"label": "Best available MP4", "size": "Source quality"}]

    clean_video_options = video_options[:6]

    audio_options = [
        {"label": "MP3 320 kbps", "size": "Best Audio"},
        {"label": "M4A 256 kbps", "size": "High Quality"},
        {"label": "OPUS 160 kbps", "size": "Compact"},
    ]

    # Gallery or carousel images
    entries = info.get("entries")
    if entries and isinstance(entries, list):
        for idx, entry in enumerate(entries, start=1):
            thumb = entry.get("thumbnail") or entry.get("url") or ""
            image_options.append({
                "label": f"Plate {idx:02d} — {entry.get('title', 'Image')}",
                "size": "Original",
                "url": thumb,
            })
    elif "thumbnails" in info and isinstance(info["thumbnails"], list) and len(info["thumbnails"]) > 0:
        best_thumb = info["thumbnails"][-1].get("url", "")
        if best_thumb:
            image_options.append({
                "label": "Original JPG Plate",
                "size": "High Res",
                "url": best_thumb,
            })

    return {
        "title": title,
        "author": author,
        "duration": duration,
        "thumbnail": thumbnail,
        "video": clean_video_options,
        "audio": audio_options,
        "images": image_options[:12],
    }


def _instagram_failure(exc):
    text = str(exc).lower().replace(chr(8217), "'")
    if any(s in text for s in ("isn't available to everyone", "can't be seen by certain audiences",
                               "not available to everyone", "login required", "private account",
                               "restricted media", "login_required")):
        return "restricted"
    if "empty media response" in text or "instagram api is not granting access" in text:
        return "empty"
    return None


def _run_download_task(job_id: str, url: str, media_type: str, quality: str):
    job = jobs[job_id]
    tracker = job.setdefault("transfer", transfer.Transfer())
    token = transfer.current.set(tracker)
    try:
        tracker.check()
        _download(job_id, url, media_type, quality)
    except transfer.Cancelled:
        job["status"] = "cancelled"
    except Exception as exc:
        logger.warning("Job %s failed (%s)", job_id, type(exc).__name__)
        job.update(status="failed", error="Download failed")
    finally:
        transfer.current.reset(token)
        if tracker.cancel.is_set():
            job.update(status="cancelled", file_path=None, filename=None)
        if job["status"] in ("failed", "cancelled"):
            shutil.rmtree(TMP_DIR / job_id, ignore_errors=True)


def _fetch_slide(url, photo):
    media.fetch(url, photo)
    # Instagram can serve WebP even when the CDN URL ends in .jpg.
    with photo.open("rb") as stream:
        header = stream.read(12)
    if header.startswith(b"RIFF") and header[8:] == b"WEBP":
        raw = photo.rename(photo.with_suffix(".webp"))
        try:
            subprocess.run(["ffmpeg", "-nostdin", "-y", "-f", "webp_pipe",
                            "-i", str(raw), "-frames:v", "1", "-q:v", "2", str(photo)],
                           check=True, capture_output=True, timeout=30)
        finally:
            raw.unlink(missing_ok=True)


def _display_stem(title):
    clean = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', ' - ', str(title or ""))
    clean = " ".join(clean.split()).encode()[:160].decode("utf8","ignore").strip(" .-")
    return clean if clean.lower() not in {"kiwi","kiwi_media","youtube video","untitled media"} else ""


def _album(items, job_dir, quality, title=None):
    """Bundle mixed Instagram slides in post order without publishing CDN URLs."""
    if len(items) == 1 and items[0].get("photo"):
        photo = job_dir / "01.jpg"
        _fetch_slide(items[0]["photo"], photo)
        return photo
    dest = job_dir / "album.zip"
    if not 1 <= len(items) <= 20:
        raise ValueError("Invalid album size")
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_STORED) as archive:
        for i, item in enumerate(items, 1):
            transfer.phase(f"Slide {i}/{len(items)}")
            if item.get("video_url") or item.get("video_versions"):
                path = job_dir / f"{i:02d}.mp4"
                media.download_pair(media.instagram_pair(item, quality), path)
            else:
                path = job_dir / f"{i:02d}.jpg"
                candidates = item.get("image_versions2", {}).get("candidates", [])
                src = item.get("photo") or max(candidates, key=lambda x: x.get("width",0)*x.get("height",0))["url"]
                _fetch_slide(src, path)
            stem = _display_stem(title)
            archive.write(path, f"{stem} - {path.name}" if stem else path.name)
            path.unlink()
    return dest


def _download(job_id: str, url: str, media_type: str, quality: str):
    job_dir = TMP_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    jobs[job_id]["status"] = "running"

    cp = find_cookies_file()

    # Keep only verified candidates. A failed extractor may leave larger video-only files.
    candidates = []
    target = media.resolution(quality)

    def finish(path):
        transfer.phase("Finalising")
        for _, other in candidates:
            if other != path:
                other.unlink(missing_ok=True)
        shutil.rmtree(job_dir / "fallback", ignore_errors=True)
        jobs[job_id].update(file_path=str(path), filename=path.name, status="done")

    def consider(pair, filename):
        dest = job_dir / filename
        actual = media.download_pair(pair, dest)
        candidates.append((actual, dest))
        if (target and actual == target) or (not target and actual >= 1080):
            finish(dest)
            return True
        return False

    def finish_best():
        def score(entry):
            size = entry[0]
            return (not target or size <= target, size if not target or size <= target else -size)
        finish(max(candidates, key=score)[1])

    # Direct Instagram photo/carousel download
    ig_shortcode = None
    if "instagram.com" in url.lower() or "instagr.am" in url.lower():
        m = re.search(r"/(?:p|reels?|tv|stories)/([A-Za-z0-9_-]+)", url)
        if m:
            ig_shortcode = m.group(1)

    # Primary Instagram Reels downloader: cookie-free Go ig-extractor (AnayaReels)
    if ig_shortcode and (media_type == "video" or (media_type == "audio" and "mp3" in quality.lower())):
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:8002/extract",
                data=json.dumps({"url": url}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                ig_data = json.loads(resp.read().decode("utf-8"))

            caption = ig_data.get("title")
            user = ig_data.get("author")
            jobs[job_id]["title"] = (caption or (f"Post by {user}" if user else f"Instagram - {ig_shortcode}"))[:256]
            if jobs[job_id].get("album") and ig_data.get("album"):
                finish(_album(ig_data["album"], job_dir, quality, jobs[job_id]["title"]))
                return
            if ig_data.get("success") and (ig_data.get("video_url") or ig_data.get("video_versions") or ig_data.get("video_dash_manifest")):
                if media_type == "video":
                    if consider(media.instagram_pair(ig_data, quality), f"ig_{ig_shortcode}.mp4"):
                        return
                else:
                    video, audio = media.instagram_pair(ig_data, "best")
                    raw = job_dir / "reel.audio.tmp"
                    try:
                        media.fetch((audio or video)["url"], raw)
                        out_mp3 = job_dir / f"ig_{ig_shortcode}.mp3"
                        subprocess.run(["ffmpeg", "-nostdin", "-y", "-i", str(raw),
                            "-map", "0:a:0", "-vn", "-b:a", "320k", str(out_mp3)],
                            check=True, capture_output=True, timeout=120)
                        if "audio" in media.probe(out_mp3):
                            finish(out_mp3)
                            return
                    finally:
                        raw.unlink(missing_ok=True)
        except Exception as ig_err:
            logger.warning("Instagram fallback for %s: %s", job_id, type(ig_err).__name__)

    if ig_shortcode and not candidates:
        ig_item = fetch_instagram_media_info_direct(ig_shortcode, cp)
        if ig_item:
            caption = ig_item.get("caption") or {}
            if isinstance(caption, dict):
                caption = caption.get("text")
            user = (ig_item.get("user") or {}).get("username")
            jobs[job_id]["title"] = (caption or (f"Post by {user}" if user else f"Instagram - {ig_shortcode}"))[:256]
            if jobs[job_id].get("album") and ig_item.get("carousel_media"):
                finish(_album(ig_item["carousel_media"], job_dir, quality, jobs[job_id]["title"]))
                return
            if media_type == "video" and (ig_item.get("video_versions") or ig_item.get("video_url") or ig_item.get("video_dash_manifest")):
                try:
                    if consider(media.instagram_pair(ig_item, quality), f"reel_{ig_shortcode}.mp4"):
                        return
                except Exception as exc:
                    logger.warning("Instagram stream unavailable: %s", type(exc).__name__)
            ig_type = ig_item.get("media_type")
            # If media_type is photo (1) or carousel (8), or user requested image
            if media_type == "image" or (media_type == "video" and (ig_type == 1 or (ig_type == 8 and not any(c.get("video_versions") for c in ig_item.get("carousel_media", []))))):
                clean_user = "".join(c for c in (ig_item.get("user", {}).get("username") or "instagram") if c.isalnum() or c in " _-")[:25]
                try:
                    if ig_type == 1:
                        candidates = ig_item.get("image_versions2", {}).get("candidates", [])
                        if candidates:
                            img_url = candidates[0]["url"]
                            out_file = job_dir / f"{clean_user}_{ig_shortcode}.jpg"
                            req_img = urllib.request.Request(img_url, headers={"User-Agent": "Mozilla/5.0"})
                            with urllib.request.urlopen(req_img, timeout=25) as resp, open(out_file, "wb") as f_out:
                                transfer.copy(resp, f_out)
                            jobs[job_id]["status"] = "done"
                            jobs[job_id]["file_path"] = str(out_file)
                            jobs[job_id]["filename"] = out_file.name
                            return
                    elif ig_type == 8:
                        carousel = ig_item.get("carousel_media", [])
                        downloaded_files = []
                        for idx, c in enumerate(carousel, start=1):
                            c_candidates = c.get("image_versions2", {}).get("candidates", [])
                            if c_candidates:
                                c_url = c_candidates[0]["url"]
                                plate_file = job_dir / f"{clean_user}_{ig_shortcode}_plate_{idx:02d}.jpg"
                                req_img = urllib.request.Request(c_url, headers={"User-Agent": "Mozilla/5.0"})
                                with urllib.request.urlopen(req_img, timeout=25) as resp, open(plate_file, "wb") as f_out:
                                    transfer.copy(resp, f_out)
                                downloaded_files.append(plate_file)

                        if downloaded_files:
                            if len(downloaded_files) == 1:
                                final_file = downloaded_files[0]
                            else:
                                zip_file = job_dir / f"{clean_user}_{ig_shortcode}_photos.zip"
                                with zipfile.ZipFile(zip_file, "w", zipfile.ZIP_DEFLATED) as zf:
                                    for df in downloaded_files:
                                        zf.write(df, arcname=df.name)
                                final_file = zip_file
                            jobs[job_id]["status"] = "done"
                            jobs[job_id]["file_path"] = str(final_file)
                            jobs[job_id]["filename"] = final_file.name
                            return
                except Exception as ex:
                    logger.warning(f"Direct IG photo download fallback to yt-dlp: {ex}")

    # Primary downloader: Rust Innertube microservice for YouTube/Shorts
    if "youtube.com" in url.lower() or "youtu.be" in url.lower():
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:8001/extract",
                data=json.dumps({"url": url}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                rdata = json.loads(resp.read().decode("utf-8"))

            if rdata.get("success"):
                jobs[job_id]["title"] = (rdata.get("title") or "")[:256]
                safe_title = "".join(c for c in (rdata.get("title") or "kiwi_media") if c.isalnum() or c in " _-")[:50].strip() or "kiwi_media"
                if media_type == "audio" and rdata.get("best_audio_url"):
                    raw_audio = job_dir / f"{safe_title}.m4a"
                    req_a = urllib.request.Request(rdata["best_audio_url"], headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(req_a, timeout=120) as r_a, open(raw_audio, "wb") as f_a:
                        transfer.copy(r_a, f_a)

                    if "m4a" in quality.lower() and raw_audio.exists() and raw_audio.stat().st_size > 10_000:
                        jobs[job_id]["status"] = "done"
                        jobs[job_id]["file_path"] = str(raw_audio)
                        jobs[job_id]["filename"] = raw_audio.name
                        return

                    out_mp3 = job_dir / f"{safe_title}.mp3"
                    conv = subprocess.run(
                        ["ffmpeg", "-y", "-i", str(raw_audio), "-vn", "-ab", "320k", str(out_mp3)],
                        capture_output=True,
                        timeout=120,
                    )
                    if conv.returncode == 0 and out_mp3.exists() and out_mp3.stat().st_size > 10_000:
                        raw_audio.unlink(missing_ok=True)
                        jobs[job_id]["status"] = "done"
                        jobs[job_id]["file_path"] = str(out_mp3)
                        jobs[job_id]["filename"] = out_mp3.name
                        return
                elif media_type == "video":
                    if consider(media.youtube_pair(rdata.get("formats", []), quality), f"{safe_title}.mp4"):
                        return
        except Exception as re_err:
            logger.warning("YouTube fallback for %s: %s", job_id, type(re_err).__name__)

    import yt_dlp

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "outtmpl": str(job_dir / "%(title).50s.%(ext)s"),
        "remote_components": ["ejs:github"],
        "merge_output_format": "mp4",
        "extractor_args": {
            "youtube": {
                "player_client": ["tv", "mweb", "web"],
            }
        },
    }
    deno_path = shutil.which("deno") or "/usr/local/bin/deno"
    if Path(deno_path).exists():
        ydl_opts["js_runtimes"] = {"deno": {"path": str(deno_path)}}

    if cp:
        ydl_opts["cookiefile"] = str(cp)

    aria2_path = shutil.which("aria2c")
    if aria2_path and ("youtube" in url.lower() or "youtu.be" in url.lower()):
        ydl_opts["downloader"] = {"default": "aria2c"}
        ydl_opts["downloader_args"] = {
            "aria2c": ["-s", "8", "-x", "8", "-k", "1M", "--min-split-size=1M"]
        }

    if media_type == "audio":
        preferred_codec = "mp3"
        bitrate = "320"
        if "opus" in quality.lower():
            preferred_codec = "opus"
            bitrate = "160"
        elif "m4a" in quality.lower():
            preferred_codec = "m4a"
            bitrate = "256"

        ydl_opts.update({
            "format": "bestaudio/best/bv*+ba/b",
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": preferred_codec,
                "preferredquality": bitrate,
            }],
        })
    elif media_type == "video":
        ydl_opts.update(media.video_options(quality))
        ydl_opts["outtmpl"] = str(job_dir / "fallback" / "source.%(ext)s")
        ydl_opts["playlist_items"] = "1"
    else:  # image
        ydl_opts.update({
            "format": "best",
        })

    transfer.phase("Downloading")
    tracker = transfer.current.get()
    if tracker:
        ydl_opts["progress_hooks"] = [tracker.hook]
        ydl_opts["postprocessor_hooks"] = [lambda _: tracker.phase("Processing")]
    def remember_title(progress):
        title = (progress.get("info_dict") or {}).get("title")
        if title:
            jobs[job_id]["title"] = title[:256]

    ydl_opts.setdefault("progress_hooks", []).append(remember_title)
    logger.info("Starting fallback download for job %s", job_id)
    try:
        request_url = url
        for attempt in range(2):
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    if ydl.download([request_url]):
                        raise ValueError("Download failed")
                break
            except yt_dlp.utils.DownloadError as exc:
                if (attempt or candidates or media_type != "video" or not ig_shortcode
                        or not re.search(r"/reels?/", url) or _instagram_failure(exc) != "empty"):
                    raise
                logger.info("Retrying empty Instagram media response for job %s", job_id)
                if tracker:
                    if tracker.cancel.wait(1):
                        tracker.check()
                else:
                    time.sleep(1)
                request_url = f"https://www.instagram.com/reel/{ig_shortcode}/"

        if media_type == "video":
            source = next((p for p in (job_dir / "fallback").glob("source.*")
                           if p.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov", ".m4v"} and p.stem == "source"), None)
            if source is None:
                raise ValueError("No completed video")
            dest = job_dir / f"kiwi_{job_id}.mp4"
            try:
                actual = media.mux(source, None, dest)
            except media.MissingAudio:
                actual = media.remux_video_only(source, dest)
            candidates.append((actual, dest))
            finish_best()
            return

        # Locate downloaded file (exclude temporary or partial files)
        files = [f for f in job_dir.glob("*") if f.is_file() and f.suffix not in (".part", ".ytdl") and (media_type != "audio" or f.suffix == "." + preferred_codec)]
        if not files:
            jobs[job_id]["status"] = "failed"
            jobs[job_id]["error"] = "No media files found after download"
            return

        files.sort(key=lambda f: f.stat().st_size, reverse=True)
        final_file = files[0]
        jobs[job_id]["status"] = "done"
        jobs[job_id]["file_path"] = str(final_file)
        jobs[job_id]["filename"] = final_file.name
    except transfer.Cancelled:
        raise
    except Exception as e:
        if candidates:
            finish_best()
            return
        ig_failure = _instagram_failure(e) if ig_shortcode else None
        if ig_failure:
            message = ("Instagram restricted access to this post." if ig_failure == "restricted"
                       else "Instagram returned no media after extraction.")
            jobs[job_id].update(status="failed", error=message)
            return
        if media_type == "video":
            logger.warning("Video fallback failed for %s (%s)", job_id, type(e).__name__)
            message = "Video download failed."
            if isinstance(e, media.MissingAudio):
                message = "Could not retrieve a complete video with audio."
            jobs[job_id].update(status="failed", error=message)
            return
        import traceback
        tb = traceback.format_exc()
        logger.error(f"Download failed for job {job_id}: {tb}")
        jobs[job_id]["status"] = "failed"
        jobs[job_id]["error"] = str(e)


@app.post("/v1/download")
@app.post("/v1/jobs")
async def start_download(
    payload: DownloadRequest,
    background_tasks: BackgroundTasks,
    authenticated: bool = Depends(verify_api_key),
):
    job_id = uuid.uuid4().hex[:12]
    jobs[job_id] = {
        "status": "queued",
        "created_at": time.time(),
        "file_path": None,
        "filename": None,
    }

    cancel_key = uuid.uuid4().hex
    jobs[job_id].update(transfer=transfer.Transfer(), cancel_key=cancel_key,
                        album=payload.album and payload.type == "video")
    background_tasks.add_task(_run_download_task, job_id, payload.url, payload.type, payload.quality)
    return {"id": job_id, "job_id": job_id, "cancel_key":cancel_key}


@app.post("/v1/jobs/{job_id}/cancel")
async def cancel_download(job_id: str, key: str = Header("", alias="X-Cancel-Key"),
                          authenticated: bool = Depends(verify_api_key)):
    import secrets
    job = jobs.get(job_id)
    if not job or not key or not secrets.compare_digest(key.encode(), job.get("cancel_key","").encode()):
        raise HTTPException(status_code=404, detail="Job not found")
    if job["status"] in ("queued","running"):
        job["transfer"].cancel.set()
        job["status"] = "cancelled"
    return {"status":job["status"]}


@app.get("/v1/jobs/{job_id}")
async def get_job_status(job_id: str, authenticated: bool = Depends(verify_api_key)):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    tracker = job.get("transfer")
    result = tracker.snapshot() if tracker else {}
    if job.get("file_path") and job["status"] == "done":
        path=Path(job["file_path"])
        if path.is_file():
            result.update(size_bytes=path.stat().st_size, extension=path.suffix.lower())
            if job.get("title"):
                result["title"] = job["title"]
    result.update(status="cancelled" if tracker and tracker.cancel.is_set() else job["status"], error=job.get("error"))
    return result


def _delete_file_after_delay(file_path: str, job_id: str, delay_seconds: int = 600):
    """Delete the served file and its parent temp folder after delay_seconds (default 10 min)."""
    import threading

    def _do_delete():
        try:
            time.sleep(delay_seconds)
            p = Path(file_path)
            # Remove the file
            if p.exists():
                p.unlink(missing_ok=True)
                logger.info(f"[cleanup] Deleted served file after {delay_seconds}s: {file_path}")
            # Remove parent temp dir if empty
            parent = p.parent
            if parent.exists() and parent != TMP_DIR:
                try:
                    shutil.rmtree(parent, ignore_errors=True)
                except Exception:
                    pass
            # Remove from job store
            jobs.pop(job_id, None)
        except Exception as ex:
            logger.warning(f"[cleanup] Error deleting {file_path}: {ex}")

    t = threading.Thread(target=_do_delete, daemon=True)
    t.start()


@app.get("/v1/files/{job_id}")
@app.head("/v1/files/{job_id}")
async def get_job_file(job_id: str):
    job = jobs.get(job_id)
    if not job or job.get("status") != "done" or (job.get("transfer") and job["transfer"].cancel.is_set()):
        raise HTTPException(status_code=404, detail="File not ready or job not found")

    file_path = job.get("file_path")
    if not file_path or not Path(file_path).exists():
        raise HTTPException(status_code=404, detail="Prepared file not found on disk")

    ext = Path(file_path).suffix.lower()
    media_type = "video/mp4" if ext == ".mp4" else ("video/webm" if ext == ".webm" else ("audio/mpeg" if ext == ".mp3" else "application/octet-stream"))

    # Schedule deletion 10 minutes after file is served
    FILE_TTL_AFTER_SERVE = 600  # 10 minutes
    _delete_file_after_delay(file_path, job_id, delay_seconds=FILE_TTL_AFTER_SERVE)

    return FileResponse(
        path=file_path,
        filename=(_display_stem(job.get("title")) or f"Download - {job_id[:8]}") + ext,
        media_type=media_type,
    )


@app.post("/v1/recognize")
async def recognize_song(
    background_tasks: BackgroundTasks,
    file: Optional[UploadFile] = File(None),
    url: Optional[str] = Form(None),
    download: Optional[bool] = Form(False),
    authenticated: bool = Depends(verify_api_key),
):
    if not file and not url:
        raise HTTPException(status_code=400, detail="Provide either a file or a url")

    rec_dir = TMP_DIR / f"rec_{uuid.uuid4().hex[:8]}"
    rec_dir.mkdir(parents=True, exist_ok=True)
    audio_path = rec_dir / "sample.mp3"

    try:
        if file:
            content = await file.read()
            with open(audio_path, "wb") as f:
                f.write(content)
        elif url:
            # Download short 25s audio clip using yt-dlp in executor with Deno and cookies
            import yt_dlp

            rec_opts = {
                "quiet": True,
                "no_warnings": True,
                "outtmpl": str(rec_dir / "sample.%(ext)s"),
                "remote_components": ["ejs:github"],
                "extractor_args": {
                    "youtube": {
                        "player_client": ["web_embedded", "tv", "mweb"],
                    }
                },
                "format": "bestaudio/best",
                "postprocessors": [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }],
                "postprocessor_args": {
                    "FFmpegExtractAudio": ["-t", "25"]
                },
            }
            deno_path = shutil.which("deno") or "/usr/local/bin/deno"
            if Path(deno_path).exists():
                rec_opts["js_runtimes"] = {"deno": {"path": str(deno_path)}}
            cookie_file = Path(os.getenv("COOKIES_FILE", "/opt/kiwiapi/cookies.txt"))
            if cookie_file.exists():
                rec_opts["cookiefile"] = str(cookie_file)

            loop = asyncio.get_running_loop()

            def _extract_sample():
                try:
                    with yt_dlp.YoutubeDL(rec_opts) as ydl:
                        ydl.download([url.strip()])
                except Exception as ex:
                    logger.warning(f"Recognize audio download warning: {ex}")

            await loop.run_in_executor(None, _extract_sample)

        if not audio_path.exists():
            candidates = list(rec_dir.glob("sample.*"))
            if candidates:
                audio_path = candidates[0]
            else:
                return {"found": False}

        from shazamio import Shazam

        shazam = Shazam()
        out = await shazam.recognize(str(audio_path))
        track = out.get("track")
        if not track:
            return {"found": False}

        artist = track.get("subtitle", "Unknown Artist")
        title = track.get("title", "Unknown Title")
        cover = track.get("images", {}).get("coverart", "")
        shazam_url = track.get("url", f"https://www.shazam.com/search?q={title} {artist}")

        result = {
            "found": True,
            "artist": artist,
            "title": title,
            "cover": cover,
            "shazam_url": shazam_url,
            "query": f"{artist} - {title}",
        }

        if download:
            job_id = uuid.uuid4().hex[:12]
            jobs[job_id] = {
                "status": "queued",
                "created_at": time.time(),
                "file_path": None,
                "filename": None,
            }
            yt_search_url = f"ytsearch1:{artist} {title}"
            background_tasks.add_task(_run_download_task, job_id, yt_search_url, "audio", "MP3 320 kbps")
            result["id"] = job_id
            result["job_id"] = job_id

        return result
    except Exception as e:
        return {"found": False, "error": str(e)}
    finally:
        # Cleanup sample folder in background
        shutil.rmtree(rec_dir, ignore_errors=True)


class AnimeRequest(BaseModel):
    url: str


class GeminiAnimeDetection(BaseModel):
    animeTitle: str
    alternativeTitle: Optional[str] = ""
    episodeNumber: Optional[int] = None
    episodeConfidence: str = "estimated"  # exact | estimated | movie
    characters: List[str] = []
    sceneSummary: str = ""
    isAnime: bool = True


def _fetch_anilist_info(title: str) -> Optional[dict]:
    """
    Query AniList GraphQL API for official cover art, banner, episode count, and AniList ID.
    """
    if not title or not title.strip():
        return None
    query = """
    query ($search: String) {
      Media (search: $search, type: ANIME) {
        id
        idMal
        title {
          romaji
          english
          native
        }
        episodes
        coverImage {
          extraLarge
          large
          medium
        }
        bannerImage
        isAdult
        genres
      }
    }
    """
    try:
        import requests
        resp = requests.post(
            "https://graphql.anilist.co",
            json={"query": query, "variables": {"search": title.strip()}},
            headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "KiwiAPI/2.0"},
            timeout=10,
        )
        if resp.status_code == 200:
            return resp.json().get("data", {}).get("Media")
    except Exception as e:
        logger.warning(f"AniList query failed for '{title}': {e}")
    return None


def _extract_frame(stream_or_file: str, sec: float, out_path: Path, vf: Optional[str] = None):
    cmd = [
        "ffmpeg",
        "-ss", f"{sec:.2f}",
        "-i", str(stream_or_file),
    ]
    if vf:
        cmd.extend(["-vf", vf])
    cmd.extend([
        "-vframes", "1",
        "-q:v", "2",
        "-y", str(out_path),
    ])
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def _query_trace_moe(frame_file: Path, anilist_id: Optional[int] = None) -> List[dict]:
    import requests
    if not frame_file.exists() or frame_file.stat().st_size < 400:
        return []
    url = "https://api.trace.moe/search?cutBorders"
    if anilist_id:
        url += f"&anilistID={anilist_id}"
    else:
        url += "&anilistInfo"
    try:
        with open(frame_file, "rb") as f:
            res = requests.post(
                url,
                files={"image": ("frame.jpg", f, "image/jpeg")},
                timeout=15,
            )
        if res.status_code == 200:
            data = res.json()
            return data.get("result", [])
    except Exception as ex:
        logger.warning(f"trace.moe query error: {ex}")
    return []


def _get_stream_and_duration(target_url: str):
    import yt_dlp
    ydl_opts = {
        "skip_download": True,
        "quiet": True,
        "no_warnings": True,
        "format": "worst[ext=mp4]/worst/best",
        "remote_components": ["ejs:github"],
        "extractor_args": {
            "youtube": {
                "player_client": ["tv", "mweb", "web"],
            }
        },
    }
    cookie_file = Path(os.getenv("COOKIES_FILE", "/opt/kiwiapi/cookies.txt"))
    if not cookie_file.exists():
        cookie_file = Path("cookies.txt")
    if cookie_file.exists():
        ydl_opts["cookiefile"] = str(cookie_file)
    deno_path = shutil.which("deno") or "/usr/local/bin/deno"
    if Path(deno_path).exists():
        ydl_opts["js_runtimes"] = {"deno": {"path": str(deno_path)}}

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(target_url, download=False)
        if not info:
            return None, 0.0
        dur = float(info.get("duration") or 0.0)
        stream = info.get("url")
        if not stream:
            for f in info.get("formats", []):
                if f.get("url") and f.get("vcodec") != "none":
                    stream = f["url"]
                    break
        return stream, dur


def _download_lowres_video(target_url: str, out_file: Path, audio_only: bool = False) -> tuple[Optional[Path], float]:
    import yt_dlp
    cookie_file = Path(os.getenv("COOKIES_FILE", "/opt/kiwiapi/cookies.txt"))
    if not cookie_file.exists():
        cookie_file = Path("cookies.txt")

    if audio_only:
        fmt = "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio/best"
    else:
        fmt = "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/best[height<=480][ext=mp4]/worst[ext=mp4]/worst/best"

    ydl_opts = {
        "outtmpl": str(out_file),
        "format": fmt,
        "quiet": True,
        "no_warnings": True,
        "max_filesize": 35 * 1024 * 1024,
        "remote_components": ["ejs:github"],
        "extractor_args": {
            "youtube": {
                "player_client": ["tv", "mweb", "web"],
            }
        },
    }
    if cookie_file.exists():
        ydl_opts["cookiefile"] = str(cookie_file)
    deno_path = shutil.which("deno") or "/usr/local/bin/deno"
    if Path(deno_path).exists():
        ydl_opts["js_runtimes"] = {"deno": {"path": str(deno_path)}}

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(target_url, download=True)
            dur = float(info.get("duration") or 0.0) if info else 0.0
            if out_file.exists() and out_file.stat().st_size > 1000:
                return out_file, dur
            matches = list(out_file.parent.glob(f"{out_file.stem}*"))
            for m in matches:
                if m.is_file() and m.stat().st_size > 1000:
                    return m, dur
    except Exception as ex:
        logger.warning(f"Low-res download via yt-dlp failed: {ex}")
    return None, 0.0


def _run_gemini_multimodal(video_file: Path) -> Optional[dict]:
    if not GEMINI_API_KEY or not GENAI_AVAILABLE:
        return None
    client = genai.Client(api_key=GEMINI_API_KEY)
    file_ref = None
    try:
        logger.info(f"Uploading clip ({video_file.stat().st_size} bytes) to Gemini Files API...")
        file_ref = client.files.upload(file=str(video_file))

        # Poll until file is processed and ACTIVE
        for _ in range(40):
            f_info = client.files.get(name=file_ref.name)
            state_val = getattr(f_info.state, "name", str(f_info.state))
            if state_val == "ACTIVE":
                break
            elif state_val == "FAILED":
                raise RuntimeError("Gemini file upload processing failed")
            time.sleep(1)

        prompt = (
            "Analyze both the visuals and audio/dialogue of this anime clip. "
            "Ignore any color grading (CC filters), horizontal mirroring/flipping, background music edits, "
            "or social media meme text overlays. Identify the exact anime series, season/arc, main characters visible, "
            "the exact or estimated episode number, and what is happening in the scene."
        )

        candidate_models = ["gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-flash"]
        response = None
        last_err = None
        for model_name in candidate_models:
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=[file_ref, prompt],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=GeminiAnimeDetection,
                        temperature=0.2,
                    ),
                )
                if response and response.text:
                    logger.info(f"Gemini identification succeeded using model '{model_name}'")
                    return json.loads(response.text)
            except Exception as model_err:
                last_err = model_err
                logger.warning(f"Model '{model_name}' failed: {model_err}, trying next candidate...")

        if last_err:
            raise last_err
    except Exception as ex:
        logger.error(f"Gemini anime multimodal call failed: {ex}")
    finally:
        if file_ref:
            try:
                client.files.delete(name=file_ref.name)
            except Exception:
                pass
    return None


def _run_fallback_trace_pipeline(stream: str, vid_duration: float, out_dir: Path) -> List[dict]:
    # Calculate 3 frame timestamps (25%, 50%, 75% duration)
    if vid_duration and vid_duration > 1.5:
        t1 = max(0.5, vid_duration * 0.25)
        t2 = max(1.0, vid_duration * 0.50)
        t3 = max(1.5, min(vid_duration - 0.5, vid_duration * 0.75))
    else:
        t1 = 1.0
        t2 = 3.0
        t3 = 5.0

    all_results: List[dict] = []
    f_25 = out_dir / "frame_25.jpg"
    f_50 = out_dir / "frame_50.jpg"
    f_75 = out_dir / "frame_75.jpg"

    _extract_frame(stream, t1, f_25)
    _extract_frame(stream, t2, f_50)
    _extract_frame(stream, t3, f_75)

    for f in (f_50, f_25, f_75):
        res_list = _query_trace_moe(f)
        if res_list:
            all_results.extend(res_list)

    best_sim = max((r.get("similarity", 0) for r in all_results), default=0.0)

    # Pass 2: If initial similarity < 0.85, apply Meme Template Crop & Color Normalization
    if best_sim < 0.85:
        # Center-crop middle frame to strip Twitter/meme headers & watermarks
        f_crop = out_dir / "frame_crop_50.jpg"
        _extract_frame(stream, t2, f_crop, vf="crop=iw:ih*0.65:0:ih*0.25")
        res_crop = _query_trace_moe(f_crop)
        if res_crop:
            all_results.extend(res_crop)

        # Color Normalization to neutralize heavy CC filters / tints
        f_norm = out_dir / "frame_norm_50.jpg"
        _extract_frame(stream, t2, f_norm, vf="normalize=blackpt=black:whitept=white:smoothing=50")
        res_norm = _query_trace_moe(f_norm)
        if res_norm:
            all_results.extend(res_norm)

        # Crop + Color Normalization combined
        f_crop_norm = out_dir / "frame_crop_norm_50.jpg"
        _extract_frame(stream, t2, f_crop_norm, vf="crop=iw:ih*0.65:0:ih*0.25,normalize=blackpt=black:whitept=white:smoothing=50")
        res_crop_norm = _query_trace_moe(f_crop_norm)
        if res_crop_norm:
            all_results.extend(res_crop_norm)

    return all_results


@app.post("/v1/identify-anime")
@app.post("/api/identify-anime")
async def identify_anime_endpoint(
    request: Request,
    authenticated: bool = Depends(verify_api_key),
):
    """
    Hybrid Anime Identification Pipeline:
    1. Google Gemini Multimodal (Visual + Audio) for accurate anime series, characters, episode & scene.
    2. AniList GraphQL API for official metadata, banner & cover art.
    3. trace.moe scoped to anilistID for exact timestamp and scene preview clip.
    4. Resilient fallback to multi-frame FFmpeg color normalization & crop if Gemini is unconfigured or unavailable.
    """
    url = ""
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            body = await request.json()
            url = body.get("url", "").strip()
        except Exception:
            pass
    else:
        form = await request.form()
        url = str(form.get("url", "")).strip()

    if not url or not (url.startswith("http://") or url.startswith("https://")):
        raise HTTPException(
            status_code=400,
            detail="A valid video URL (http/https) is required for anime identification",
        )

    loop = asyncio.get_running_loop()
    frame_dir = TMP_DIR / f"anime_batch_{uuid.uuid4().hex[:8]}_{int(time.time() * 1000)}"
    frame_dir.mkdir(parents=True, exist_ok=True)

    try:
        # Step 1: Attempt fast low-res clip download (with audio) for Gemini Multimodal Analysis
        temp_video_path = frame_dir / f"clip_{uuid.uuid4().hex[:6]}.mp4"
        downloaded_clip, duration = await loop.run_in_executor(None, _download_lowres_video, url, temp_video_path)

        stream_url = ""
        if not downloaded_clip:
            # Fall back to extracting direct stream URL
            try:
                stream_url, duration = await loop.run_in_executor(None, _get_stream_and_duration, url)
            except Exception as e:
                raise HTTPException(status_code=400, detail=f"Could not extract video stream: {str(e)}")

        # Step 2: If Gemini AI is configured, run Gemini Multimodal Identification
        ai_data: Optional[dict] = None
        if GEMINI_API_KEY and GENAI_AVAILABLE and downloaded_clip and downloaded_clip.exists():
            ai_data = await loop.run_in_executor(None, _run_gemini_multimodal, downloaded_clip)

        if ai_data:
            if not ai_data.get("isAnime", True):
                return {
                    "found": False,
                    "message": "This video does not appear to be an anime clip.",
                }

            anime_title = ai_data.get("animeTitle", "").strip()
            alt_title = ai_data.get("alternativeTitle", "").strip()

            # Query AniList GraphQL for metadata & AniList ID
            anilist = await loop.run_in_executor(None, _fetch_anilist_info, anime_title)
            if not anilist and alt_title:
                anilist = await loop.run_in_executor(None, _fetch_anilist_info, alt_title)

            anilist_id = anilist.get("id") if anilist else None
            title_obj = (anilist.get("title", {}) or {}) if anilist else {}
            english_title = title_obj.get("english") or anime_title
            romaji_title = title_obj.get("romaji") or alt_title or anime_title
            native_title = title_obj.get("native") or ""
            cover_image = (
                (anilist.get("coverImage", {}) or {}).get("extraLarge")
                or (anilist.get("coverImage", {}) or {}).get("large")
                or ""
            ) if anilist else ""
            banner_image = anilist.get("bannerImage") or "" if anilist else ""
            is_adult = bool(anilist.get("isAdult", False)) if anilist else False

            # Extract 1 middle frame for trace.moe exact timestamp verification
            mid_sec = max(1.0, duration * 0.50) if duration > 1.5 else 1.5
            mid_frame = frame_dir / "mid_frame.jpg"
            _extract_frame(str(downloaded_clip), mid_sec, mid_frame)

            trace_matches: List[dict] = []
            if anilist_id:
                trace_matches = await loop.run_in_executor(None, _query_trace_moe, mid_frame, anilist_id)

            timestamp_verified = False
            from_sec = 0.0
            to_sec = 0.0
            timestamp_str = "Scene from clip"
            preview_video = ""
            preview_image = cover_image
            similarity = 96.0

            if trace_matches and trace_matches[0].get("similarity", 0) >= 0.78:
                top_trace = trace_matches[0]
                timestamp_verified = True
                similarity = round(top_trace.get("similarity", 0.96) * 100, 1)
                from_sec = float(top_trace.get("from", 0.0))
                to_sec = float(top_trace.get("to", 0.0))
                m, s = divmod(int(from_sec), 60)
                timestamp_str = f"{m:02d}:{s:02d}"
                preview_video = top_trace.get("video") or ""
                preview_image = top_trace.get("image") or cover_image
                if top_trace.get("episode") is not None:
                    ep_val = top_trace["episode"]
                    episode_str = f"Episode {ep_val}"
                else:
                    episode_str = f"Episode {ai_data.get('episodeNumber')}" if ai_data.get("episodeNumber") else "Movie / Special / OVA"
            else:
                ep_num = ai_data.get("episodeNumber")
                if ep_num:
                    episode_str = f"Episode {ep_num}"
                else:
                    episode_str = "Movie / Special / OVA"

            primary_res = {
                "title": english_title,
                "romajiTitle": romaji_title,
                "nativeTitle": native_title,
                "episode": episode_str,
                "episodeNumber": ai_data.get("episodeNumber"),
                "episodeConfidence": ai_data.get("episodeConfidence", "estimated"),
                "timestampVerified": timestamp_verified,
                "timestamp": timestamp_str,
                "fromSeconds": from_sec,
                "toSeconds": to_sec,
                "similarity": similarity,
                "previewVideo": preview_video,
                "previewImage": preview_image,
                "coverImage": cover_image,
                "bannerImage": banner_image,
                "characters": ai_data.get("characters", []),
                "sceneSummary": ai_data.get("sceneSummary", ""),
                "isAdult": is_adult,
                "confidenceWarning": False,
            }

            matches_list = [primary_res]
            if len(trace_matches) > 1:
                for extra in trace_matches[1:3]:
                    if extra.get("similarity", 0) >= 0.75:
                        efrom = float(extra.get("from", 0.0))
                        em, es = divmod(int(efrom), 60)
                        matches_list.append({
                            "title": english_title,
                            "romajiTitle": romaji_title,
                            "nativeTitle": native_title,
                            "episode": f"Episode {extra.get('episode')}" if extra.get("episode") is not None else episode_str,
                            "timestamp": f"{em:02d}:{es:02d}",
                            "fromSeconds": efrom,
                            "toSeconds": float(extra.get("to", 0.0)),
                            "similarity": round(extra.get("similarity", 0) * 100, 1),
                            "previewVideo": extra.get("video") or "",
                            "previewImage": extra.get("image") or cover_image,
                            "coverImage": cover_image,
                            "bannerImage": banner_image,
                            "characters": ai_data.get("characters", []),
                            "sceneSummary": ai_data.get("sceneSummary", ""),
                            "isAdult": is_adult,
                            "confidenceWarning": False,
                        })

            return {
                "found": True,
                **primary_res,
                "matches": matches_list,
            }

        # Step 3: Resilient Visual Trace.moe Pipeline (Multi-Frame + Normalization + Meme Crop)
        source_target = str(downloaded_clip) if (downloaded_clip and downloaded_clip.exists()) else stream_url
        if not source_target:
            raise HTTPException(status_code=404, detail="No playable video stream found at this URL")

        raw_results = await loop.run_in_executor(None, _run_fallback_trace_pipeline, source_target, duration, frame_dir)
        if not raw_results:
            return {
                "found": False,
                "message": "No matching anime scene identified in this video clip.",
            }

        # Deduplicate results across all frames by anilist.id
        unique_matches: Dict[str, dict] = {}
        for r in raw_results:
            anilist = r.get("anilist")
            if isinstance(anilist, dict) and anilist.get("id"):
                key = str(anilist["id"])
            elif anilist and not isinstance(anilist, dict):
                key = str(anilist)
            else:
                key = r.get("filename") or str(uuid.uuid4())

            sim = r.get("similarity", 0)
            if key not in unique_matches or sim > unique_matches[key].get("similarity", 0):
                unique_matches[key] = r

        sorted_results = sorted(unique_matches.values(), key=lambda x: x.get("similarity", 0), reverse=True)
        if not sorted_results:
            return {
                "found": False,
                "message": "No matching anime scene identified in this video clip.",
            }

        top_3 = sorted_results[:3]
        formatted_matches = []
        for top in top_3:
            sim_raw = top.get("similarity", 0)
            similarity = round(sim_raw * 100, 1)

            anilist = top.get("anilist") or {}
            title_obj = anilist.get("title", {}) if isinstance(anilist, dict) else {}

            title = (
                title_obj.get("english")
                or title_obj.get("romaji")
                or title_obj.get("native")
                or (top.get("filename") or "Unknown Anime").split("] ")[-1].split(" - ")[0]
            )
            romaji_title = title_obj.get("romaji") or ""
            native_title = title_obj.get("native") or ""

            ep_raw = top.get("episode")
            episode = f"Episode {ep_raw}" if ep_raw is not None else "Movie / Special / OVA"

            from_sec = float(top.get("from", 0.0))
            to_sec = float(top.get("to", 0.0))
            m, s = divmod(int(from_sec), 60)
            timestamp = f"{m:02d}:{s:02d}"

            preview_video = top.get("video") or ""
            preview_image = top.get("image") or ""
            is_adult = bool(anilist.get("isAdult", False)) if isinstance(anilist, dict) else False

            formatted_matches.append({
                "title": title,
                "romajiTitle": romaji_title,
                "nativeTitle": native_title,
                "episode": episode,
                "timestamp": timestamp,
                "fromSeconds": from_sec,
                "toSeconds": to_sec,
                "similarity": similarity,
                "previewVideo": preview_video,
                "previewImage": preview_image,
                "coverImage": "",
                "bannerImage": "",
                "isAdult": is_adult,
                "confidenceWarning": similarity < 85.0,
            })

        # Enrich primary match with AniList coverImage and bannerImage if available
        if formatted_matches:
            primary_info = await loop.run_in_executor(None, _fetch_anilist_info, formatted_matches[0]["title"])
            if primary_info:
                cov = (
                    (primary_info.get("coverImage", {}) or {}).get("extraLarge")
                    or (primary_info.get("coverImage", {}) or {}).get("large")
                    or ""
                )
                ban = primary_info.get("bannerImage") or ""
                formatted_matches[0]["coverImage"] = cov
                formatted_matches[0]["bannerImage"] = ban

        primary = formatted_matches[0]
        return {
            "found": True,
            "title": primary["title"],
            "romajiTitle": primary["romajiTitle"],
            "nativeTitle": primary["nativeTitle"],
            "episode": primary["episode"],
            "timestamp": primary["timestamp"],
            "fromSeconds": primary["fromSeconds"],
            "toSeconds": primary["toSeconds"],
            "similarity": primary["similarity"],
            "previewVideo": primary["previewVideo"],
            "previewImage": primary["previewImage"],
            "coverImage": primary.get("coverImage", ""),
            "bannerImage": primary.get("bannerImage", ""),
            "isAdult": primary["isAdult"],
            "confidenceWarning": primary["confidenceWarning"],
            "matches": formatted_matches,
        }
    finally:
        try:
            shutil.rmtree(frame_dir, ignore_errors=True)
        except Exception:
            pass


# ==========================================
# Transcript / Subtitles & Speech-to-Text API
# ==========================================

class TranscriptRequest(BaseModel):
    url: str
    format: Optional[str] = "timestamped"


class TranscriptSegmentItem(BaseModel):
    start: str
    end: str
    text: str


class GeminiTranscriptDetection(BaseModel):
    language: str
    summary: str
    segments: List[TranscriptSegmentItem]
    fullText: str


def _segments_to_srt(segments: List[dict]) -> str:
    lines = []
    for idx, seg in enumerate(segments, 1):
        s = seg.get("start", "00:00")
        e = seg.get("end", "00:05")

        def to_srt_time(t_str):
            parts = str(t_str).split(":")
            if len(parts) == 2:
                try:
                    return f"00:{int(parts[0]):02d}:{int(parts[1]):02d},000"
                except Exception:
                    return f"00:{parts[0]}:{parts[1]},000"
            elif len(parts) == 3:
                try:
                    return f"{int(parts[0]):02d}:{int(parts[1]):02d}:{int(parts[2]):02d},000"
                except Exception:
                    return f"{parts[0]}:{parts[1]}:{parts[2]},000"
            return "00:00:00,000"

        lines.append(str(idx))
        lines.append(f"{to_srt_time(s)} --> {to_srt_time(e)}")
        lines.append(seg.get("text", "").strip())
        lines.append("")
    return "\n".join(lines)


def _extract_native_subtitles(url: str) -> Optional[dict]:
    """
    Extract native subtitles or automatic captions via yt-dlp without downloading entire media.
    """
    import yt_dlp
    import requests

    cookie_file = Path(os.getenv("COOKIES_FILE", "/opt/kiwiapi/cookies.txt"))
    if not cookie_file.exists():
        cookie_file = Path("cookies.txt")

    ydl_opts = {
        "skip_download": True,
        "quiet": True,
        "no_warnings": True,
        "remote_components": ["ejs:github"],
        "extractor_args": {
            "youtube": {
                "player_client": ["tv", "mweb", "web"],
            }
        },
    }
    if cookie_file.exists():
        ydl_opts["cookiefile"] = str(cookie_file)
    deno_path = shutil.which("deno") or "/usr/local/bin/deno"
    if Path(deno_path).exists():
        ydl_opts["js_runtimes"] = {"deno": {"path": str(deno_path)}}

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                return None

            title = info.get("title") or "Video Transcript"
            duration = float(info.get("duration") or 0.0)

            subs_dict = info.get("subtitles") or {}
            auto_dict = info.get("automatic_captions") or {}

            pref_langs = ["en", "hi", "en-US", "en-GB", "en-orig", "hi-Latn", "es", "ja"]
            target_track = None
            lang_code = "en"

            for lang in pref_langs:
                if lang in subs_dict:
                    target_track = subs_dict[lang]
                    lang_code = lang
                    break
                if lang in auto_dict:
                    target_track = auto_dict[lang]
                    lang_code = lang
                    break

            if not target_track:
                if subs_dict:
                    lang_code = next(iter(subs_dict))
                    target_track = subs_dict[lang_code]
                elif auto_dict:
                    lang_code = next(iter(auto_dict))
                    target_track = auto_dict[lang_code]

            if not target_track:
                return None

            json3_entry = next((s for s in target_track if s.get("ext") == "json3"), None)
            vtt_entry = next((s for s in target_track if s.get("ext") == "vtt"), None)
            srt_entry = next((s for s in target_track if s.get("ext") == "srt"), None)

            segments = []
            full_text_list = []

            if json3_entry and json3_entry.get("url"):
                r = requests.get(json3_entry["url"], timeout=10)
                if r.status_code == 200:
                    events = r.json().get("events", [])
                    for e in events:
                        start_ms = e.get("tStartMs", 0)
                        dur_ms = e.get("dDurationMs", 2000)
                        segs = e.get("segs", [])
                        text = "".join(s.get("utf8", "") for s in segs).strip()
                        if text and text != "\n":
                            start_sec = start_ms // 1000
                            end_sec = (start_ms + dur_ms) // 1000
                            sm, ss = divmod(start_sec, 60)
                            em, es = divmod(end_sec, 60)
                            clean_t = text.replace("\n", " ").strip()
                            if clean_t:
                                segments.append({
                                    "start": f"{sm:02d}:{ss:02d}",
                                    "end": f"{em:02d}:{es:02d}",
                                    "text": clean_t
                                })
                                full_text_list.append(clean_t)

            elif (vtt_entry or srt_entry) and (vtt_entry or srt_entry).get("url"):
                sub_url = (vtt_entry or srt_entry)["url"]
                r = requests.get(sub_url, timeout=10)
                if r.status_code == 200:
                    sub_raw = r.text
                    blocks = re.split(r"\n\s*\n", sub_raw)
                    for block in blocks:
                        lines = [line.strip() for line in block.strip().splitlines() if line.strip()]
                        for i, line in enumerate(lines):
                            if "-->" in line:
                                times = line.split("-->")
                                s_time = times[0].strip().split(".")[0].split(",")[0]
                                e_time = times[1].strip().split(".")[0].split(",")[0]
                                text_lines = lines[i + 1:]
                                text = " ".join(re.sub(r"<[^>]+>", "", tl) for tl in text_lines).strip()
                                if text:
                                    parts = s_time.split(":")
                                    start_formatted = ":".join(parts[-2:]) if len(parts) >= 2 else s_time
                                    parts_e = e_time.split(":")
                                    end_formatted = ":".join(parts_e[-2:]) if len(parts_e) >= 2 else e_time
                                    segments.append({
                                        "start": start_formatted,
                                        "end": end_formatted,
                                        "text": text
                                    })
                                    full_text_list.append(text)
                                break

            if segments:
                full_text = " ".join(full_text_list)
                return {
                    "title": title,
                    "duration": duration,
                    "language": lang_code,
                    "source": "native_subtitles",
                    "summary": f"Directly extracted from official video captions ({len(segments)} timestamps).",
                    "text": full_text,
                    "segments": segments,
                    "srt": _segments_to_srt(segments),
                }
    except Exception as ex:
        logger.warning(f"Native subtitles extraction failed: {ex}")
    return None


def _run_gemini_audio_transcription(audio_file: Path) -> Optional[dict]:
    """
    Transcribe spoken words using Gemini Multimodal Audio-to-Text.
    """
    if not GEMINI_API_KEY or not GENAI_AVAILABLE:
        return None
    client = genai.Client(api_key=GEMINI_API_KEY)
    file_ref = None
    try:
        logger.info(f"Uploading audio/clip ({audio_file.stat().st_size} bytes) to Gemini for transcription...")
        file_ref = client.files.upload(file=str(audio_file))

        for _ in range(40):
            f_info = client.files.get(name=file_ref.name)
            state_val = getattr(f_info.state, "name", str(f_info.state))
            if state_val == "ACTIVE":
                break
            elif state_val == "FAILED":
                raise RuntimeError("Gemini file upload processing failed")
            time.sleep(1)

        prompt = (
            "Listen to this audio clip and generate a complete, clean, and highly accurate transcript of all spoken words. "
            "Identify the spoken language, provide a 2-sentence summary of the discussion, "
            "and segment the speech with accurate start and end timestamps ([MM:SS]). "
            "Preserve Hinglish/regional vocabulary accurately."
        )

        candidate_models = ["gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-flash"]
        for model_name in candidate_models:
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=[file_ref, prompt],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=GeminiTranscriptDetection,
                        temperature=0.2,
                    ),
                )
                if response and response.text:
                    logger.info(f"Gemini transcription succeeded using model '{model_name}'")
                    data = json.loads(response.text)
                    segments = data.get("segments", [])
                    return {
                        "language": data.get("language", "auto"),
                        "summary": data.get("summary", ""),
                        "text": data.get("fullText", ""),
                        "segments": segments,
                        "srt": _segments_to_srt(segments),
                        "source": "gemini_ai",
                    }
            except Exception as model_err:
                logger.warning(f"Model '{model_name}' transcription failed: {model_err}, trying next...")
    except Exception as ex:
        logger.error(f"Gemini audio transcription failed: {ex}")
    finally:
        if file_ref:
            try:
                client.files.delete(name=file_ref.name)
            except Exception:
                pass
    return None


@app.post("/v1/transcript")
@app.post("/api/transcript")
async def transcript_endpoint(
    request: Request,
    authenticated: bool = Depends(verify_api_key),
):
    """
    Extract or transcribe video speech into timestamped transcript, plain text, and SRT.
    1. Checks native subtitles / YouTube captions first (near-instant).
    2. Falls back to Gemini Multimodal Audio Transcription for Reels, Shorts, and TikTok.
    """
    url = ""
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            body = await request.json()
            url = body.get("url", "").strip()
        except Exception:
            pass
    else:
        form = await request.form()
        url = str(form.get("url", "")).strip()

    if not url or not (url.startswith("http://") or url.startswith("https://")):
        raise HTTPException(
            status_code=400,
            detail="A valid video URL (http/https) is required for transcript extraction",
        )

    loop = asyncio.get_running_loop()

    # Step 1: Fast native subtitles extraction
    native_result = await loop.run_in_executor(None, _extract_native_subtitles, url)
    if native_result and native_result.get("segments"):
        return {
            "success": True,
            **native_result,
        }

    # Step 2: Gemini Audio AI Transcription Fallback
    temp_dir = TMP_DIR / f"tr_{uuid.uuid4().hex[:8]}_{int(time.time() * 1000)}"
    temp_dir.mkdir(parents=True, exist_ok=True)
    try:
        temp_audio = temp_dir / f"clip_{uuid.uuid4().hex[:6]}.m4a"
        downloaded_clip, dur = await loop.run_in_executor(None, _download_lowres_video, url, temp_audio, True)

        if downloaded_clip and downloaded_clip.exists():
            gemini_result = await loop.run_in_executor(None, _run_gemini_audio_transcription, downloaded_clip)
            if gemini_result and gemini_result.get("segments"):
                return {
                    "success": True,
                    "title": "Audio Transcript",
                    "duration": dur,
                    **gemini_result,
                }

        # If neither native captions nor speech detection succeeded
        return {
            "success": False,
            "message": "No spoken words, captions, or dialogue were detected in this video.",
            "segments": [],
            "text": "",
        }
    finally:
        try:
            shutil.rmtree(temp_dir, ignore_errors=True)
        except Exception:
            pass


