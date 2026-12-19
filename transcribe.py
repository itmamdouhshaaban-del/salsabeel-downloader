"""Arabic speech-to-text via Groq Whisper.

ffmpeg pulls a small mono mp3 out of the video, long audio is cut into
20-minute pieces (free tier limit is 25 MB per request), and the result is
saved next to the video as a .txt and a .srt subtitle file.
"""
import shutil
import tempfile
import time
from pathlib import Path

import httpx

from .utils import Cancelled, ffmpeg_exe, run_quiet

API_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
CHUNK_SECONDS = 1200
MEDIA_EXT = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".mp3", ".m4a",
             ".wav", ".ogg", ".opus", ".flac", ".aac", ".wma", ".3gp"}


def _srt_time(t: float) -> str:
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02}:{m:02}:{s:02},{ms:03}"


def build_srt(segments: list[dict]) -> str:
    out = []
    for i, seg in enumerate(segments, 1):
        out.append(f"{i}\n{_srt_time(seg['start'])} --> {_srt_time(seg['end'])}\n"
                   f"{seg['text'].strip()}\n")
    return "\n".join(out)


def _extract_chunks(src: Path, work: Path) -> list[Path]:
    pattern = work / "chunk_%03d.mp3"
    r = run_quiet([ffmpeg_exe(), "-hide_banner", "-y", "-i", str(src), "-vn",
                   "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "32k",
                   "-f", "segment", "-segment_time", str(CHUNK_SECONDS),
                   "-reset_timestamps", "1", str(pattern)])
    chunks = sorted(work.glob("chunk_*.mp3"))
    if r.returncode != 0 or not chunks:
        err = r.stderr.decode("utf-8", "ignore")[-300:]
        if "does not contain any stream" in err or "Output file #0 does not contain" in err:
            raise RuntimeError("الملف مفيهوش صوت")
        raise RuntimeError(f"مقدرتش أطلع الصوت من الملف: {err.strip()}")
    return chunks


def _request(client, api_key, model, chunk: Path, cancel=None) -> dict:
    for attempt in range(6):
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        with open(chunk, "rb") as f:
            r = client.post(
                API_URL,
                headers={"Authorization": f"Bearer {api_key}"},
                data={"model": model, "language": "ar", "response_format": "verbose_json",
                      "temperature": "0"},
                files={"file": (chunk.name, f, "audio/mpeg")},
            )
        if r.status_code == 200:
            return r.json()
        if r.status_code == 401:
            raise RuntimeError("مفتاح Groq غلط، راجعه في الإعدادات")
        if r.status_code in (429, 500, 502, 503) and attempt < 5:
            wait = float(r.headers.get("retry-after") or (5 * (attempt + 1)))
            time.sleep(min(wait, 60))
            continue
        try:
            msg = r.json().get("error", {}).get("message", r.text)
        except Exception:
            msg = r.text
        raise RuntimeError(f"Groq: {msg[:200]}")
    raise RuntimeError("Groq مشغول، جرب كمان شوية")


def transcribe(src, api_key: str, model: str = "whisper-large-v3", log=print, cancel=None):
    """Returns (txt_path, srt_path)."""
    src = Path(src)
    if not api_key:
        raise RuntimeError("حط مفتاح Groq في الإعدادات الأول (مجاني من console.groq.com/keys)")
    work = Path(tempfile.mkdtemp(prefix="sdl_tr_"))
    try:
        chunks = _extract_chunks(src, work)
        segments, texts = [], []
        with httpx.Client(timeout=httpx.Timeout(300, connect=30)) as client:
            for idx, ch in enumerate(chunks):
                if len(chunks) > 1:
                    log(f"تفريغ {src.name}: جزء {idx + 1} من {len(chunks)}")
                data = _request(client, api_key, model, ch, cancel)
                offset = idx * CHUNK_SECONDS
                for s in data.get("segments") or []:
                    segments.append({"start": s["start"] + offset, "end": s["end"] + offset,
                                     "text": s.get("text", "")})
                texts.append((data.get("text") or "").strip())
        txt = src.with_name(src.stem + " - تفريغ.txt")
        srt = src.with_suffix(".srt")
        body = "\n".join(s["text"].strip() for s in segments) if segments else "\n".join(texts)
        txt.write_text(body, encoding="utf-8-sig")
        if segments:
            srt.write_text(build_srt(segments), encoding="utf-8-sig")
        return txt, (srt if segments else None)
    finally:
        shutil.rmtree(work, ignore_errors=True)
