"""IDM-style direct file downloader: splits a file into parts and downloads
them in parallel, with resume support (re-adding the same link continues)."""
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx

from .utils import Cancelled, sanitize_filename, unique_path

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
CHUNK = 256 * 1024
MIN_SPLIT_SIZE = 2 * 1024 * 1024


class NotAFile(Exception):
    """The link is a web page, not a file (caller can fall back to yt-dlp)."""


def _filename_from_headers(headers, url: str) -> str:
    cd = headers.get("content-disposition", "")
    m = re.search(r"filename\*\s*=\s*[^']*''([^;]+)", cd, re.I)
    if m:
        return unquote(m.group(1).strip('" '))
    m = re.search(r'filename\s*=\s*"?([^";]+)"?', cd, re.I)
    if m:
        return m.group(1).strip()
    name = unquote(Path(urlparse(url).path).name)
    return name or "download"


class DirectDownloader:
    def __init__(self, url, dest_dir, segments=8, progress=None, cancel=None):
        self.url = url
        self.dest_dir = Path(dest_dir)
        self.segments = max(1, int(segments))
        self.progress = progress or (lambda done, total, speed: None)
        self.cancel = cancel or threading.Event()
        self._done = 0
        self._lock = threading.Lock()

    def _client(self):
        return httpx.Client(
            follow_redirects=True, timeout=httpx.Timeout(30, read=60),
            headers={"User-Agent": UA},
        )

    def _probe(self, client):
        """Returns (final_url, filename, total_size|None, supports_ranges)."""
        r = client.get(self.url, headers={"Range": "bytes=0-0"})
        try:
            ctype = r.headers.get("content-type", "").lower()
            name = _filename_from_headers(r.headers, str(r.url))
            if r.status_code >= 400:
                raise RuntimeError(f"السيرفر رد بخطأ {r.status_code}")
            has_attach = "attachment" in r.headers.get("content-disposition", "").lower()
            if "text/html" in ctype and not has_attach:
                raise NotAFile()
            total, ranges = None, False
            if r.status_code == 206:
                m = re.search(r"/(\d+)$", r.headers.get("content-range", ""))
                total = int(m.group(1)) if m else None
                ranges = total is not None
            elif r.headers.get("content-length"):
                total = int(r.headers["content-length"])
            if "." not in name:
                ext = {"application/pdf": ".pdf", "application/zip": ".zip",
                       "video/mp4": ".mp4", "image/jpeg": ".jpg", "image/png": ".png",
                       "audio/mpeg": ".mp3"}.get(ctype.split(";")[0], "")
                name += ext
            return str(r.url), sanitize_filename(name, 180), total, ranges
        finally:
            r.close()

    def _add(self, n):
        with self._lock:
            self._done += n

    def _fetch_range(self, client, url, start, end, part: Path):
        have = part.stat().st_size if part.exists() else 0
        self._add(have)
        if start + have > end:
            return
        headers = {"Range": f"bytes={start + have}-{end}"}
        for attempt in range(5):
            try:
                with client.stream("GET", url, headers=headers) as r:
                    if r.status_code != 206:
                        raise RuntimeError(f"تقسيم غير مدعوم ({r.status_code})")
                    with open(part, "ab") as f:
                        for chunk in r.iter_bytes(CHUNK):
                            if self.cancel.is_set():
                                raise Cancelled()
                            f.write(chunk)
                            self._add(len(chunk))
                return
            except Cancelled:
                raise
            except Exception:
                if attempt == 4:
                    raise
                time.sleep(1 + attempt * 2)
                have = part.stat().st_size if part.exists() else 0
                headers = {"Range": f"bytes={start + have}-{end}"}

    def _reporter(self, total, stop: threading.Event):
        last, last_t = self._done, time.time()
        while not stop.wait(0.5):
            now = time.time()
            speed = (self._done - last) / max(now - last_t, 1e-6)
            last, last_t = self._done, now
            self.progress(self._done, total, speed)

    def run(self) -> Path:
        self.dest_dir.mkdir(parents=True, exist_ok=True)
        with self._client() as client:
            url, name, total, ranges = self._probe(client)
            final = self.dest_dir / name
            tmp_dir = self.dest_dir / f".{name}.parts"
            tmp_dir.mkdir(exist_ok=True)
            stop = threading.Event()
            rep = threading.Thread(target=self._reporter, args=(total, stop), daemon=True)
            rep.start()
            try:
                if ranges and total and total >= MIN_SPLIT_SIZE and self.segments > 1:
                    n = self.segments
                    size = total // n
                    bounds = [(i * size, total - 1 if i == n - 1 else (i + 1) * size - 1)
                              for i in range(n)]
                    parts = [tmp_dir / f"{i}.part" for i in range(n)]
                    with ThreadPoolExecutor(n) as ex:
                        futs = [ex.submit(self._fetch_range, client, url, s, e, p)
                                for (s, e), p in zip(bounds, parts)]
                        for f in futs:
                            f.result()
                elif ranges and total:
                    parts = [tmp_dir / "0.part"]
                    self._fetch_range(client, url, 0, total - 1, parts[0])
                else:
                    parts = [tmp_dir / "0.part"]
                    if parts[0].exists():
                        parts[0].unlink()  # no resume possible
                    with client.stream("GET", url) as r:
                        r.raise_for_status()
                        with open(parts[0], "wb") as f:
                            for chunk in r.iter_bytes(CHUNK):
                                if self.cancel.is_set():
                                    raise Cancelled()
                                f.write(chunk)
                                self._add(len(chunk))
            finally:
                stop.set()
                rep.join(1)

            final = unique_path(final)
            with open(final, "wb") as out:
                for p in parts:
                    with open(p, "rb") as f:
                        while True:
                            b = f.read(4 * 1024 * 1024)
                            if not b:
                                break
                            out.write(b)
            if total and final.stat().st_size != total:
                final.unlink(missing_ok=True)
                raise RuntimeError("حجم الملف مش مطابق، جرّب تاني")
            for p in parts:
                p.unlink(missing_ok=True)
            try:
                tmp_dir.rmdir()
            except OSError:
                pass
            self.progress(final.stat().st_size, final.stat().st_size, 0)
            return final
