"""Auto-update from GitHub Releases.

On start the app asks GitHub for the latest release. If it's newer, the
zip is downloaded, and a small .bat waits for the app to close, copies the new
files over the old ones and reopens the app.
"""
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import httpx

from .version import GITHUB_REPO, VERSION, is_newer


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def check_latest(timeout=15) -> dict | None:
    """Returns {'version','url','notes','size'} if an update exists, else None."""
    if not GITHUB_REPO or VERSION == "dev":
        return None
    r = httpx.get(f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
                  timeout=timeout, headers={"Accept": "application/vnd.github+json"},
                  follow_redirects=True)
    if r.status_code != 200:
        return None
    data = r.json()
    tag = data.get("tag_name", "")
    if not is_newer(tag, VERSION):
        return None
    for a in data.get("assets") or []:
        if a.get("name", "").endswith("-win64.zip"):
            return {"version": tag.lstrip("v"), "url": a["browser_download_url"],
                    "notes": data.get("body") or "", "size": a.get("size") or 0}
    return None


def download_and_install(info: dict, progress=None) -> None:
    """Downloads the update and launches the replace script.
    The caller must quit the app right after this returns."""
    if not is_frozen():
        raise RuntimeError("التحديث التلقائي بيشتغل في النسخة المبنية بس")
    progress = progress or (lambda d, t: None)
    tmp = Path(tempfile.mkdtemp(prefix="sdl_update_"))
    zpath = tmp / "update.zip"
    with httpx.stream("GET", info["url"], follow_redirects=True, timeout=60) as r:
        r.raise_for_status()
        total = int(r.headers.get("content-length") or info.get("size") or 0)
        done = 0
        with open(zpath, "wb") as f:
            for chunk in r.iter_bytes(512 * 1024):
                f.write(chunk)
                done += len(chunk)
                progress(done, total)
    extract = tmp / "new"
    with zipfile.ZipFile(zpath) as z:
        z.extractall(extract)
    # zip contains one top folder (SalsabeelDownloader/)
    subdirs = [p for p in extract.iterdir() if p.is_dir()]
    new_dir = subdirs[0] if len(subdirs) == 1 and not any(extract.glob("*.exe")) else extract

    exe = Path(sys.executable)
    app_dir = exe.parent
    bat = tmp / "update.bat"
    bat.write_text(
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        ":wait\r\n"
        f'tasklist /FI "PID eq {os.getpid()}" 2>nul | find "{os.getpid()}" >nul\r\n'
        "if not errorlevel 1 (timeout /t 1 /nobreak >nul & goto wait)\r\n"
        f'robocopy "{new_dir}" "{app_dir}" /E /R:5 /W:1 /NFL /NDL /NJH /NJS /NP >nul\r\n'
        f'start "" "{exe}"\r\n'
        f'rmdir /s /q "{tmp}" >nul 2>&1\r\n',
        encoding="utf-8",
    )
    subprocess.Popen(["cmd", "/c", str(bat)], cwd=str(tmp),
                     creationflags=0x00000008 | 0x08000000)  # DETACHED | NO_WINDOW
