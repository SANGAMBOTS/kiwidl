import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yt_dlp
from api import media_quality as media


class MediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.root = Path(cls.temp.name)
        with patch.dict(os.environ, {"DEV": "1", "TMP_DIR": str(cls.root)}):
            from api import main
        cls.main = main
        cls.video = cls.root / "input.mp4"
        cls.audio = cls.root / "input.m4a"
        for spec, codec, output in [
            ("testsrc2=size=720x1280:rate=30", "libx264", cls.video),
            ("sine=frequency=440", "aac", cls.audio),
        ]:
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", spec,
                            "-t", "1", "-c", codec, str(output)], check=True)

    def test_instagram_failure_labels(self):
        main = self.main
        for key, exc, expected in [
            ("restricted", yt_dlp.utils.DownloadError("This content isn't available to everyone: It can't be seen by certain audiences."), "Instagram restricted access"),
            ("offline", OSError("network unavailable"), "Video download failed"),
            ("noaudio", media.MissingAudio("No audio stream"), "complete video with audio"),
        ]:
            main.jobs[key] = {}
            with patch.object(main, "TMP_DIR", self.root), patch.object(main, "find_cookies_file", return_value=None), patch("urllib.request.urlopen", side_effect=OSError), patch.object(main,"fetch_instagram_media_info_direct",return_value=None), patch.object(yt_dlp.YoutubeDL,"download",side_effect=exc):
                main._run_download_task(key, "https://www.instagram.com/reel/example/", "video", "best")
            self.assertIn(expected,main.jobs[key]["error"])

    def test_empty_instagram_retry(self):
        main = self.main
        url = "https://www.instagram.com/reel/example/"
        empty = yt_dlp.utils.DownloadError("Instagram sent an empty media response.")
        for key, retry in [("recover", True), ("still_empty", False)]:
            main.jobs[key] = {}
            def recover(urls):
                self.assertEqual(urls, [url])
                if not retry:
                    raise empty
                folder = self.root / key / "fallback"
                folder.mkdir()
                media.mux(self.video, self.audio, folder / "source.mp4")
                return 0
            calls = []
            def download(urls):
                calls.append(urls)
                if len(calls) == 1:
                    raise empty
                return recover(urls)
            with patch.object(main, "TMP_DIR", self.root), patch.object(main, "find_cookies_file",return_value=None), patch("urllib.request.urlopen",side_effect=OSError), patch.object(main,"fetch_instagram_media_info_direct",return_value=None), patch.object(yt_dlp.YoutubeDL,"download",side_effect=download):
                main._run_download_task(key,url+"?cnvx=sample","video","best")
            self.assertEqual(len(calls),2)
            job = main.jobs[key]
            if retry:
                self.assertEqual(job["status"],"done")
                self.assertIn("audio",media.probe(job["file_path"]))
            else:
                self.assertIn("Instagram returned no media",job["error"])

    def test_resolution(self):
        formats = [
            dict(quality="720p60", has_video=True, bitrate=5000, url="a"),
            dict(quality="1080p", has_video=True, bitrate=4000, url="b"),
            dict(quality="2160p", has_video=True, bitrate=3000, url="c"),
            dict(has_audio=True, bitrate=192, url="d"),
        ]
        for label, expected in [("best", "c"), ("720p", "a"), ("1080p MP4", "b"), ("4K", "c")]:
            video, audio = media.youtube_pair(formats, label)
            self.assertEqual((video["url"], audio["url"]), (expected, "d"))

    def test_vertical_fallback_selection(self):
        formats = [dict(url="https://example.com/test.mp4", ext="mp4", format_id=str(w),
                        height=h, width=w, vcodec="h264", acodec="none")
                   for w, h in [(360, 640), (720, 1280), (1080, 1920)]]
        formats.append(dict(url="https://example.com/test.m4a", ext="m4a", format_id="audio",
                            acodec="aac", vcodec="none"))
        with yt_dlp.YoutubeDL(dict(media.video_options("720p"), quiet=True)) as ydl:
            info = ydl.process_ie_result(dict(id="sample", title="Sample", formats=formats), download=False)
            self.assertEqual(info["width"], 720)

    def test_no_silent_result(self):
        with self.assertRaises(ValueError):
            media.mux(self.video, None, self.root / "silent.mp4")

    def test_split_reel(self):
        data = dict(success=True, video_url="low", width=360, height=640,
                    video_dash_manifest="""<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"><Period>
                    <AdaptationSet mimeType="video/mp4"><Representation width="720" height="1280" bandwidth="500000">
                    <BaseURL>https://test.cdninstagram.com/v</BaseURL></Representation></AdaptationSet>
                    <AdaptationSet mimeType="audio/mp4"><Representation bandwidth="128000">
                    <BaseURL>https://test.cdninstagram.com/a</BaseURL></Representation></AdaptationSet>
                    </Period></MPD>""")
        def fetch(url, path):
            shutil.copyfile({"https://test.cdninstagram.com/v": self.video,
                             "https://test.cdninstagram.com/a": self.audio}[url], path)
        main = self.main
        main.jobs["test"] = {}
        with patch.object(main, "TMP_DIR", self.root), patch.object(main, "find_cookies_file", return_value=None), \
                patch.object(media, "fetch", fetch), patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(data).encode())):
            main._run_download_task("test", "https://www.instagram.com/reel/mock/", "video", "720p")
        self.assertEqual(main.jobs["test"]["status"], "done")
        output = main.jobs["test"]["file_path"]
        self.assertEqual(media.probe(output)["audio"]["codec_name"], "aac")
        def digest(path, stream):
            raw = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path),
                    "-map", "0:" + stream, "-c", "copy", "-f", "data", "-"])
            self.assertTrue(raw)
            return hashlib.sha256(raw).digest()
        self.assertEqual(digest(self.video, "v"), digest(output, "v"))
        self.assertEqual(digest(self.audio, "a"), digest(output, "a"))

    def test_recover_audio_from_other_rendition(self):
        low = self.root / "low.mp4"
        subprocess.run(["ffmpeg","-v","error","-i",str(self.video),"-i",str(self.audio),
                        "-vf","scale=360:640","-c:a","copy",str(low)],check=True)
        pair = media.instagram_pair({"video_versions":[
            {"width":360,"height":640,"url":"low"},
            {"width":720,"height":1280,"url":"high"},
        ]}, "best")
        def fetch(url, path):
            shutil.copyfile({"high": self.video, "low": low}[url], path)
        with patch.object(media, "fetch", fetch):
            output = self.root / "recovered.mp4"
            self.assertEqual(media.download_pair(pair, output), 720)
            self.assertEqual(media.probe(output)["audio"]["codec_name"], "aac")

    def test_fallback_does_not_return_stale_raw_video(self):
        main = self.main
        main.jobs["retry"] = {}
        url = "https://www.youtube.com/watch?v=example"
        def download(urls):
            folder = self.root / "retry"
            (folder / "v_raw.mp4").write_bytes(b"x" * 2000000)
            (folder / "fallback").mkdir()
            media.mux(self.video, self.audio, folder / "fallback/source.mp4")
            return 0
        with patch.object(main, "TMP_DIR", self.root), patch.object(main, "find_cookies_file", return_value=None), \
                patch("urllib.request.urlopen", side_effect=OSError), patch.object(yt_dlp.YoutubeDL,"download",side_effect=download):
            main._run_download_task("retry", url, "video", "720p")
        job = main.jobs["retry"]
        self.assertEqual(job["status"], "done")
        self.assertIn("audio", media.probe(job["file_path"]))
        self.assertNotEqual(job["filename"], "v_raw.mp4")
