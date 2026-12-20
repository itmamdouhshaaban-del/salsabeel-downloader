"""Background jobs. Each job runs in a thread pool and reports back to the UI
through Qt signals (never touches widgets directly)."""
import threading
import traceback
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, Signal

import adlibrary, analyze, direct, media, transcribe
from config import Settings
from utils import Cancelled, classify_url, human_size

KIND_LABEL = {"adlibrary": "مكتبة إعلانات", "media": "فيديو", "direct": "ملف",
              "transcribe": "تفريغ", "analyze": "تحليل AI"}


@dataclass
class Job:
    id: int
    url: str                 # link, or file path for transcribe jobs
    kind: str
    transcribe_after: bool = False
    analyze_after: bool = False
    status: str = "في الانتظار"
    state: str = "queued"     # queued / running / done / failed / cancelled
    outputs: list[Path] = field(default_factory=list)
    cancel: threading.Event = field(default_factory=threading.Event)


class Signals(QObject):
    progress = Signal(int, int, str)    # job id, percent (-1 = busy), detail text
    status = Signal(int, str)           # job id, status text
    finished = Signal(int, bool, list)  # job id, ok, output paths
    log = Signal(str)


def make_job(job_id: int, url: str, transcribe_after: bool, analyze_after: bool = False) -> Job:
    return Job(job_id, url, classify_url(url), transcribe_after, analyze_after)


class JobRunner(QRunnable):
    def __init__(self, job: Job, settings: Settings, signals: Signals):
        super().__init__()
        self.job = job
        self.s = settings
        self.sig = signals
        self.setAutoDelete(True)

    # ---- helpers
    def _log(self, msg):
        self.sig.log.emit(f"[{self.job.id}] {msg}")

    def _bytes_progress(self, done, total, speed):
        pct = int(done * 100 / total) if total else -1
        detail = f"{human_size(done)} / {human_size(total)}"
        if speed:
            detail += f"  •  {human_size(speed)}/ث"
        self.sig.progress.emit(self.job.id, pct, detail)

    def _transcribe(self, path: Path) -> list[Path]:
        self.sig.status.emit(self.job.id, f"بيفرّغ: {path.name}")
        self.sig.progress.emit(self.job.id, -1, "تفريغ الصوت…")
        txt, srt = transcribe.transcribe(path, self.s.groq_api_key, self.s.groq_model,
                                         self._log, self.job.cancel)
        return [p for p in (txt, srt) if p]

    # ---- job types
    def _run_direct(self) -> list[Path]:
        dest = Path(self.s.download_dir) / "ملفات"
        try:
            d = direct.DirectDownloader(self.job.url, dest, self.s.segments,
                                        self._bytes_progress, self.job.cancel)
            return [d.run()]
        except direct.NotAFile:
            self._log("اللينك صفحة مش ملف، بجرب أسحب الفيديو منها…")
            self.job.kind = "media"
            return self._run_media()

    def _run_media(self) -> list[Path]:
        files = media.download_media(self.job.url, Path(self.s.download_dir) / "فيديوهات",
                                     self.s.video_quality, self._bytes_progress,
                                     self.job.cancel, self._log)
        if not files:
            raise RuntimeError("مقدرتش ألاقي فيديو في اللينك ده")
        return files

    def _run_adlibrary(self) -> list[Path]:
        self.sig.status.emit(self.job.id, "بيجمع الإعلانات…")
        self.sig.progress.emit(self.job.id, -1, "فتح مكتبة الإعلانات")
        scraper = adlibrary.AdLibraryScraper(self._log, self.job.cancel, self.s.ad_show_browser)
        ads = scraper.fetch(self.job.url, self.s.ad_max_ads)
        if not ads:
            raise RuntimeError("مفيش إعلانات في اللينك ده (أو فيسبوك غيّر حاجة، ابعتلي اللينك)")
        pages = {a.page_name or a.page_id for a in ads}
        where = f"لصفحة «{next(iter(pages))}»" if len(pages) == 1 else f"من {len(pages)} صفحة"
        self._log(f"لقيت {len(ads)} إعلان {where}، ببدأ التحميل")
        self.sig.status.emit(self.job.id, f"بيحمّل {len(ads)} إعلان")
        videos: list[Path] = []

        def prog(i, n):
            self.sig.progress.emit(self.job.id, int(i * 100 / n), f"إعلان {i} من {n}")

        folders = adlibrary.save_ads(ads, Path(self.s.download_dir), self._log, prog,
                                     self.job.cancel, on_video=videos.append)
        if self.job.analyze_after:
            return self._analyze_folders(folders)
        if self.job.transcribe_after:
            for i, v in enumerate(videos, 1):
                if v.with_name(v.stem + " - تفريغ.txt").exists():
                    continue
                self.sig.progress.emit(self.job.id, int(i * 100 / len(videos)),
                                       f"تفريغ فيديو {i} من {len(videos)}")
                try:
                    transcribe.transcribe(v, self.s.groq_api_key, self.s.groq_model,
                                          self._log, self.job.cancel)
                except Cancelled:
                    raise
                except Exception as e:
                    self._log(f"تفريغ {v.parent.name}: {e}")
        return folders

    def _analyze_folders(self, folders) -> list[Path]:
        reports = []
        for n, page_dir in enumerate(folders, 1):
            self.sig.status.emit(self.job.id, f"بيحلّل {n} من {len(folders)}: {page_dir.name}")

            def prog(pct, text, n=n):
                total = int(((n - 1) * 100 + pct) / len(folders))
                self.sig.progress.emit(self.job.id, total, text)
            try:
                reports.append(analyze.analyze_page(page_dir, self.s, self._log, prog,
                                                    self.job.cancel))
            except (Cancelled, analyze.DailyLimit):
                raise
            except Exception as e:
                if len(folders) == 1:
                    raise
                self._log(f"تحليل {page_dir.name}: {e}")
        if not reports:
            raise RuntimeError("مفيش صفحة اتحللت")
        return reports

    def _run_analyze(self) -> list[Path]:
        pages = analyze.find_page_dirs(Path(self.job.url))
        if not pages:
            raise RuntimeError("الفولدر ده مفيهوش إعلانات محمّلة من مكتبة الإعلانات")
        return self._analyze_folders(pages)

    def run(self):
        job = self.job
        try:
            if job.cancel.is_set():
                raise Cancelled()
            job.state = "running"
            self.sig.status.emit(job.id, "بيحمّل…")
            if job.kind == "transcribe":
                outputs = self._transcribe(Path(job.url))
            elif job.kind == "analyze":
                outputs = self._run_analyze()
            elif job.kind == "adlibrary":
                outputs = self._run_adlibrary()
            elif job.kind == "media":
                outputs = self._run_media()
            else:
                outputs = self._run_direct()

            if job.transcribe_after and job.kind in ("media", "direct"):
                extra = []
                for f in outputs:
                    if f.suffix.lower() in transcribe.MEDIA_EXT:
                        extra += self._transcribe(f)
                outputs += extra
            job.outputs = outputs
            self.sig.finished.emit(job.id, True, [str(p) for p in outputs])
        except Cancelled:
            self.sig.status.emit(job.id, "اتلغى")
            self.sig.finished.emit(job.id, False, [])
        except Exception as e:
            msg = str(e) or e.__class__.__name__
            self._log(f"خطأ: {msg}")
            if not isinstance(e, RuntimeError):
                self._log(traceback.format_exc(limit=3))
            self.sig.status.emit(job.id, f"فشل: {msg[:120]}")
            self.sig.finished.emit(job.id, False, [])
