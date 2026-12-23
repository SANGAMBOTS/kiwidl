"""Selection and local stream-copy muxing for downloaded media."""
import json
import re
from contextvars import copy_context
if __package__:
    from . import transfer
else:
    import transfer
import subprocess
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit


def resolution(label):
    label = str(label).lower()
    match = re.search(r"(?<!\d)(\d{3,4})p", label)
    if match:
        return int(match[1])
    if label.isdigit():
        return int(label)
    return next((v for k, v in (("8k", 4320), ("4k", 2160), ("2k", 1440)) if k in label), 0)


def dimensions(item):
    w, h = int(item.get("width") or 0), int(item.get("height") or 0)
    return min(w, h) if w and h else resolution(item.get("quality")) or h or w


def rank(item, target=0):
    size = dimensions(item)
    below = not target or size <= target
    fps = re.search(r"p(\d{2,3})", str(item.get("quality", "")))
    return (bool(size), below, size if below else -size,
            float(item.get("fps") or (fps[1] if fps else 0)),
            int(item.get("bitrate") or 0), "avc1" in item.get("mime_type", ""))


def youtube_pair(formats, label):
    videos = [x for x in formats if x.get("has_video") and x.get("url")]
    audios = [x for x in formats if x.get("has_audio") and not x.get("has_video") and x.get("url")]
    if not audios:
        videos = [x for x in videos if x.get("has_audio")]
    if not videos:
        raise ValueError("No playable video format")
    video = max(videos, key=lambda x: rank(x, resolution(label)))
    audio = max(audios, key=lambda x: ("mp4a" in x.get("mime_type", ""), x.get("bitrate") or 0), default=None)
    return video, audio


def instagram_pair(data, label):
    videos = list(data.get("video_versions") or [])
    if data.get("video_url"):
        videos.append(dict(data, url=data["video_url"]))
    audios = []
    manifest = data.get("video_dash_manifest") or (data.get("dash_info") or {}).get("video_dash_manifest") or ""
    if manifest and len(manifest) < 1000000 and "<!" not in manifest:
        try:
            root = ET.fromstring(manifest)
        except ET.ParseError:
            root = None
        if root is not None:
            for group in root.findall(".//{*}AdaptationSet"):
                for rep in group.findall("{*}Representation"):
                    attrs = {**group.attrib, **rep.attrib}
                    url = (rep.findtext("{*}BaseURL") or "").strip()
                    parsed = urlsplit(url)
                    if parsed.scheme != "https" or not (parsed.hostname or "").endswith((".cdninstagram.com", ".fbcdn.net")):
                        continue
                    if not attrs.get("bandwidth", "0").isdigit():
                        continue
                    stream = dict(url=url, bitrate=int(attrs.get("bandwidth", "0")))
                    kind = attrs.get("contentType") or attrs.get("mimeType", "").split("/")[0]
                    if kind == "audio":
                        audios.append(stream)
                    elif kind == "video" and attrs.get("width","").isdigit() and attrs.get("height","").isdigit():
                        videos.append(dict(stream, width=int(attrs["width"]), height=int(attrs["height"]), separate=True))
    audio = max(audios, key=lambda x: x["bitrate"], default=None)
    eligible = [v for v in videos if v.get("url") and (audio or not v.get("separate"))]
    best = max(eligible, key=lambda x: rank(x, resolution(label)))
    # Only borrow audio from another rendition of this same media item.
    alternatives = list(dict.fromkeys(
        x["url"] for x in sorted(eligible, key=rank, reverse=True)
        if x["url"] != best["url"] and not x.get("separate")
    ))
    return dict(best, audio_fallbacks=alternatives[:2]), audio


def probe(path):
    result = subprocess.run(["ffprobe", "-v", "error", "-protocol_whitelist", "file",
        "-show_entries", "stream=codec_type,codec_name,width,height,duration,nb_frames",
        "-of", "json", str(path)], timeout=30, capture_output=True, check=True)
    streams = json.loads(result.stdout).get("streams", [])
    return {s["codec_type"]: s for s in reversed(streams) if s.get("nb_frames") != "0"}


class MissingAudio(ValueError):
    pass


def mux(video, audio, dest):
    transfer.phase("Merging")
    v = probe(video)
    if "video" not in v:
        raise ValueError("No video stream")
    source = probe(audio) if audio else v
    if "audio" not in source:
        raise MissingAudio("No audio stream")
    vd = v["video"].get("duration")
    ad = source["audio"].get("duration")
    if vd and ad and abs(float(vd) - float(ad)) > max(1, float(vd) * .02):
        raise MissingAudio("Audio and video lengths do not match")
    args = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-protocol_whitelist", "file", "-i", str(video)]
    if audio:
        args += ["-protocol_whitelist", "file", "-i", str(audio)]
    codec = ["copy"] if source["audio"]["codec_name"] == "aac" else ["aac", "-b:a", "256k"]
    args += ["-map", "0:v:0", "-map", "1:a:0" if audio else "0:a:0",
             "-c:v", "copy", "-c:a", *codec, "-movflags", "+faststart", str(dest)]
    subprocess.run(args, timeout=240, capture_output=True, check=True)
    streams = probe(dest)
    if not {"video", "audio"} <= streams.keys():
        raise ValueError("Incomplete MP4")
    return dimensions(streams["video"])


def remux_video_only(video, dest):
    transfer.phase("Merging")
    v = probe(video)
    if "video" not in v:
        raise ValueError("No video stream")
    args = [
        "ffmpeg", "-nostdin", "-v", "error", "-y", "-protocol_whitelist", "file",
        "-i", str(video), "-map", "0:v:0", "-c:v", "copy", "-movflags", "+faststart", str(dest),
    ]
    subprocess.run(args, timeout=240, capture_output=True, check=True)
    streams = probe(dest)
    if "video" not in streams:
        raise ValueError("Incomplete MP4")
    return dimensions(streams["video"])


def fetch(url, path):
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=150) as response, path.open("wb") as out:
        transfer.copy(response, out, str(path))
        if response.headers.get("Content-Length") and out.tell() != int(response.headers["Content-Length"]):
            raise ValueError("Incomplete stream")


def download_pair(pair, dest):
    video, audio = pair
    v = dest.with_suffix(".video.tmp")
    a = dest.with_suffix(".audio.tmp")
    try:
        transfer.phase("Downloading")
        tracker = transfer.current.get()
        if tracker:
            tracker.report(str(v),0,None)
            if audio:
                tracker.report(str(a),0,None)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(copy_context().run, fetch, video["url"], v)
            second = pool.submit(copy_context().run, fetch, audio["url"], a) if audio else None
            first.result()
            if second:
                try:
                    second.result()
                except (OSError, ValueError):
                    audio = None
        if audio:
            try:
                return mux(v, a, dest)
            except (MissingAudio, subprocess.CalledProcessError):
                pass
        try:
            return mux(v, None, dest)
        except MissingAudio:
            for alternative in video.get("audio_fallbacks", []):
                try:
                    fetch(alternative, a)
                    return mux(v, a, dest)
                except (OSError, ValueError, subprocess.SubprocessError):
                    continue
            raise
    finally:
        v.unlink(missing_ok=True)
        a.unlink(missing_ok=True)


def video_options(label):
    target = resolution(label)
    return {
        "format": "bv*+ba/b",
        "format_sort": [f"res:{target}" if target else "res", "fps", "vbr", "tbr", "acodec:aac"],
        "format_sort_force": True,
        "merge_output_format": "mp4",
        "noplaylist": True,
    }
