"""Facebook / Instagram / YouTube / TikTok downloads through yt-dlp.
Each video is saved inside a folder named after the page/channel."""
from pathlib import Path

import yt_dlp

from .utils import Cancelled, ffmpeg_exe

FORMATS = {
    "best": "bv*+ba/b",
    "1080": "bv*[height<=1080]+ba/b[height<=1080]/b",
    "720": "bv*[height<=720]+ba/b[height<=720]/b",
    "audio": "ba/b",
}


class _Logger:
    def __init__(self, log):
        self.log = log

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        if "ffmpeg" not in msg.lower():
            self.log(f"تحذير: {msg}")

    def error(self, msg):
        pass  # reported once through the raised exception


def download_media(url, dest_dir, quality="best", progress=None, cancel=None, log=print):
    progress = progress or (lambda d, t, s: None)
    files: list[Path] = []

    def hook(d):
        if cancel is not None and cancel.is_set():
            raise yt_dlp.utils.DownloadCancelled()
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            progress(d.get("downloaded_bytes") or 0, total, d.get("speed") or 0)

    def pp_hook(d):
        if d["status"] == "finished" and d.get("postprocessor") in ("MoveFiles", "FFmpegExtractAudio"):
            fp = d.get("info_dict", {}).get("filepath")
            if fp:
                files.append(Path(fp))

    opts = {
        "outtmpl": str(Path(dest_dir) / "%(uploader,channel,extractor_key)s" /
                       "%(title).120B [%(id)s].%(ext)s"),
        "format": FORMATS.get(quality, FORMATS["best"]),
        "merge_output_format": "mp4",
        "ffmpeg_location": ffmpeg_exe(),
        "windowsfilenames": True,
        "concurrent_fragment_downloads": 4,
        "retries": 5,
        "fragment_retries": 5,
        "continuedl": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "logger": _Logger(log),
        "progress_hooks": [hook],
        "postprocessor_hooks": [pp_hook],
    }
    if quality == "audio":
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                                   "preferredquality": "192"}]
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except yt_dlp.utils.DownloadCancelled:
        raise Cancelled()
    except yt_dlp.utils.DownloadError as e:
        msg = str(e).replace("ERROR: ", "")
        if "login" in msg.lower() or "private" in msg.lower():
            msg = "الفيديو خاص أو محتاج تسجيل دخول"
        elif "unsupported url" in msg.lower():
            msg = "اللينك ده مش مدعوم أو مفيهوش فيديو"
        raise RuntimeError(msg) from None

    if not files and info:
        entries = info.get("entries") or [info]
        for e in entries:
            for rd in (e or {}).get("requested_downloads") or []:
                if rd.get("filepath"):
                    files.append(Path(rd["filepath"]))
    return [f for f in dict.fromkeys(files) if f.exists()]
