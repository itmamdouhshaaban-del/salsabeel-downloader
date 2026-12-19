import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

URL_RE = re.compile(r"https?://[^\s<>\"'،]+", re.IGNORECASE)

MEDIA_DOMAINS = (
    "facebook.com", "fb.watch", "fb.com", "instagram.com",
    "youtube.com", "youtu.be", "tiktok.com",
    "twitter.com", "x.com", "threads.net", "snapchat.com",
)

_WIN_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

# subprocess flag so ffmpeg doesn't flash a black window on Windows
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def extract_urls(text: str) -> list[str]:
    """All links in pasted text, cleaned and de-duplicated, order kept."""
    seen, out = set(), []
    for m in URL_RE.findall(text or ""):
        url = m.rstrip(".,;:!?)]}»")
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


def classify_url(url: str) -> str:
    """'adlibrary' | 'media' | 'direct'"""
    u = url.lower()
    if "/ads/library" in u and ("facebook.com" in u or "meta.com" in u):
        return "adlibrary"
    host = (urlparse(u).hostname or "").removeprefix("www.").removeprefix("m.")
    if any(host == d or host.endswith("." + d) for d in MEDIA_DOMAINS):
        return "media"
    return "direct"


def sanitize_filename(name: str, max_len: int = 120) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", str(name or ""))
    name = re.sub(r"\s+", " ", name).strip().rstrip(". ")
    if not name:
        name = "بدون اسم"
    if name.split(".")[0].upper() in _WIN_RESERVED:
        name = "_" + name
    if len(name) > max_len:
        name = name[:max_len].rstrip(". ")
    return name


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem, suffix, i = path.stem, path.suffix, 1
    while True:
        p = path.with_name(f"{stem} ({i}){suffix}")
        if not p.exists():
            return p
        i += 1


def human_size(n: float | None) -> str:
    if not n:
        return "—"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} PB"


def ffmpeg_exe() -> str:
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg") or "ffmpeg"


def run_quiet(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=NO_WINDOW, check=False,
    )


def open_folder(path: str | Path) -> None:
    p = Path(path)
    target = p if p.is_dir() else p.parent
    if sys.platform == "win32":
        if p.is_file():
            subprocess.Popen(["explorer", "/select,", str(p)])
        else:
            os.startfile(str(target))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])


class Cancelled(Exception):
    pass
