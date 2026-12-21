import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from api import transfer


class TransferTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        with patch.dict(os.environ, {"DEV": "1", "TMP_DIR": temp.name}):
            from api import main
        self.api = main

    async def test_status_cancel(self):
        t = transfer.Transfer()
        t.report("video", 30, 60)
        t.report("audio", 2, None)
        self.assertIsNone(t.snapshot()["total_bytes"])
        t.report("audio", 2, 4)
        with patch.dict(self.api.jobs, {"test": dict(transfer=t, status="running", cancel_key="token")}):
            status = await self.api.get_job_status("test")
            self.assertEqual(status["downloaded_bytes"], 32)
            self.assertEqual(status["total_bytes"], 64)
            self.assertNotIn("cancel_key", status)
            with self.assertRaises(self.api.HTTPException):
                await self.api.cancel_download("test", "bad")
            self.assertFalse(t.cancel.is_set())
            await self.api.cancel_download("test", "token")
            with self.assertRaises(transfer.Cancelled):
                t.check()

    async def test_single_instagram_photo(self):
        with patch.object(self.api.media, "fetch", side_effect=lambda url,path: path.write_bytes(b"photo")):
            path = self.api._album([{"photo":"x"}], self.root, "best")
            self.assertEqual(path.suffix, ".jpg")
            self.assertEqual(path.read_bytes(), b"photo")

    async def test_album(self):
        def write(url, path):
            path.write_bytes(b"media")
        media = self.api.media
        with patch.object(media, "fetch", write), patch.object(media, "instagram_pair", return_value="video"), patch.object(media, "download_pair", write):
            path = self.api._album([{"photo":"x"}, {"video_url":"y"}], self.root, "best")
            with zipfile.ZipFile(path) as z:
                self.assertEqual(z.namelist(), ["01.jpg", "02.mp4"])

    async def test_album_title(self):
        with patch.object(self.api.media,"fetch",side_effect=lambda url,path: path.write_bytes(b"x")):
            path=self.api._album([{"photo":"a"},{"photo":"b"}],self.root,"best","Road / Trip")
            with zipfile.ZipFile(path) as archive:
                self.assertEqual(archive.namelist(),["Road - Trip - 01.jpg","Road - Trip - 02.jpg"])
