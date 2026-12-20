"""Per-job transfer telemetry. Percentages describe bytes in the current stage."""
from contextvars import ContextVar
from threading import Lock, Event

current = ContextVar("transfer", default=None)


class Cancelled(Exception):
    pass


class Transfer:
    def __init__(self):
        self.lock = Lock()
        self.cancel = Event()
        self.phase("Preparing")

    def check(self):
        if self.cancel.is_set():
            raise Cancelled()

    def phase(self, stage):
        self.check()
        with self.lock:
            self.stage = stage
            self.parts = {}

    def report(self, part, done, total):
        self.check()
        with self.lock:
            self.parts[part] = (done, total)

    def snapshot(self):
        with self.lock:
            done = sum(d for d, _ in self.parts.values())
            sizes = [s for _, s in self.parts.values()]
            total = sum(sizes) if sizes and all(sizes) else None
            return dict(stage=self.stage, downloaded_bytes=done, total_bytes=total)

    def hook(self, data):
        self.check()
        if data.get("status") in ("downloading", "finished"):
            self.report("source", data.get("downloaded_bytes") or 0, data.get("total_bytes"))


def phase(name):
    tracker = current.get()
    if tracker:
        tracker.phase(name)


def copy(src, dest, part="source"):
    tracker = current.get()
    total = int(src.headers.get("Content-Length") or 0)
    if tracker:
        tracker.report(part, 0, total)
    while True:
        if tracker:
            tracker.check()
        chunk = src.read(128 * 1024)
        if not chunk:
            break
        dest.write(chunk)
        if tracker:
            tracker.report(part, dest.tell(), total)
    if total and dest.tell() != total:
        raise ValueError("Incomplete media transfer")
