"""Meta Ad Library downloader.

Opens the Ad Library link in Edge/Chrome (already on every Windows PC),
scrolls until all ads load, reads the ad data Meta sends to the page, then
saves every ad into:  <download dir>/Ad Library/<page name>/<date - ad id>/
plus an Excel sheet per page with all ad details.

Meta changes its page internals often, so ads are found by walking every JSON
payload for objects that have `ad_archive_id` + `snapshot`, not by relying on
one fixed path.
"""
import json
import re
from dataclasses import asdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx

from config import app_data_dir
from utils import Cancelled, sanitize_filename

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)


# ---------------------------------------------------------------- parsing
@dataclass
class AdRecord:
    ad_id: str
    page_id: str = ""
    page_name: str = ""
    is_active: bool | None = None
    start_date: str = ""
    end_date: str = ""
    platforms: list[str] = field(default_factory=list)
    title: str = ""
    body: str = ""
    caption: str = ""
    link_url: str = ""
    cta: str = ""
    videos: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)

    @property
    def library_url(self):
        return f"https://www.facebook.com/ads/library/?id={self.ad_id}"


def _text(v) -> str:
    if isinstance(v, dict):
        v = v.get("text")
    if not isinstance(v, str):
        return ""
    if re.fullmatch(r"\{\{[^}]+\}\}", v.strip()):  # dynamic-ad placeholder only
        return ""
    return v.strip()


def _date(ts) -> str:
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")
    except Exception:
        return ""


def _walk(obj, found: dict):
    if isinstance(obj, dict):
        if "ad_archive_id" in obj and isinstance(obj.get("snapshot"), dict):
            aid = str(obj["ad_archive_id"])
            found.setdefault(aid, obj)
        for v in obj.values():
            _walk(v, found)
    elif isinstance(obj, list):
        for v in obj:
            _walk(v, found)


def find_ads(obj) -> dict[str, dict]:
    found: dict[str, dict] = {}
    _walk(obj, found)
    return found


def normalize(raw: dict) -> AdRecord:
    s = raw.get("snapshot") or {}
    rec = AdRecord(ad_id=str(raw.get("ad_archive_id")))
    rec.page_id = str(raw.get("page_id") or s.get("page_id") or "")
    rec.page_name = (raw.get("page_name") or s.get("page_name")
                     or s.get("current_page_name") or "").strip()
    rec.is_active = raw.get("is_active")
    rec.start_date = _date(raw.get("start_date"))
    rec.end_date = _date(raw.get("end_date"))
    rec.platforms = [str(p).title() for p in (raw.get("publisher_platform") or [])]
    rec.title = _text(s.get("title"))
    rec.body = _text(s.get("body"))
    rec.caption = _text(s.get("caption"))
    rec.link_url = s.get("link_url") or ""
    rec.cta = s.get("cta_text") or ""

    def add_media(container):
        for v in container.get("videos") or []:
            u = v.get("video_hd_url") or v.get("video_sd_url")
            if u and u not in rec.videos:
                rec.videos.append(u)
        for im in container.get("images") or []:
            u = im.get("original_image_url") or im.get("resized_image_url")
            if u and u not in rec.images:
                rec.images.append(u)
        for key in ("video_hd_url", "video_sd_url"):
            u = container.get(key)
            if u and u not in rec.videos:
                rec.videos.append(u)
                break
        if not container.get("video_hd_url") and not container.get("video_sd_url"):
            u = container.get("original_image_url") or container.get("resized_image_url")
            if u and u not in rec.images:
                rec.images.append(u)

    add_media(s)
    card_texts = []
    for card in s.get("cards") or []:
        add_media(card)
        t = _text(card.get("body"))
        h = _text(card.get("title"))
        if t or h:
            card_texts.append(" — ".join(x for x in (h, t) if x))
    if card_texts and not rec.body:
        rec.body = "\n\n".join(card_texts)
    elif card_texts:
        rec.body += "\n\n" + "\n".join(f"• {c}" for c in card_texts if c not in rec.body)
    # a video ad also carries its thumbnail; keep images only for non-video ads
    if rec.videos:
        rec.images = []
    return rec


def json_blobs_from_text(text: str):
    """Yield JSON objects from a graphql response or an HTML page."""
    text = text.strip()
    if text.startswith("for (;;);"):
        text = text[9:]
    if text.startswith("<") or "<script" in text[:5000]:
        for m in re.finditer(r'<script[^>]*type="application/json"[^>]*>(.*?)</script>',
                             text, re.S):
            try:
                yield json.loads(m.group(1))
            except Exception:
                continue
        return
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            yield json.loads(line)
        except Exception:
            continue


def target_ad_id(url: str) -> str | None:
    q = parse_qs(urlparse(url).query)
    v = q.get("id", [None])[0]
    return v if v and v.isdigit() else None


# ---------------------------------------------------------------- browser
class AdLibraryScraper:
    def __init__(self, log=print, cancel=None, show_browser=False):
        self.log = log
        self.cancel = cancel
        self.show_browser = show_browser
        self.raw: dict[str, dict] = {}

    def _check(self):
        if self.cancel is not None and self.cancel.is_set():
            raise Cancelled()

    def _absorb(self, text: str):
        for blob in json_blobs_from_text(text):
            for aid, raw in find_ads(blob).items():
                self.raw.setdefault(aid, raw)

    def _launch(self, pw):
        profile = app_data_dir() / "browser_profile"
        last_err = None
        for channel in ("msedge", "chrome", None):
            try:
                kw = dict(user_data_dir=str(profile), headless=not self.show_browser,
                          locale="ar-EG", user_agent=UA, viewport={"width": 1280, "height": 900})
                if channel:
                    kw["channel"] = channel
                return pw.chromium.launch_persistent_context(**kw)
            except Exception as e:  # browser not installed → try next
                last_err = e
        raise RuntimeError(
            "مش لاقي متصفح Edge أو Chrome على الجهاز. نزّل Chrome وجرب تاني."
        ) from last_err

    def fetch(self, url: str, max_ads: int = 300) -> list[AdRecord]:
        from playwright.sync_api import sync_playwright

        pending = []
        with sync_playwright() as pw:
            ctx = self._launch(pw)
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.on("response", lambda r: pending.append(r) if "graphql" in r.url else None)
                self.log("بفتح مكتبة الإعلانات…")
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=60000)
                except Exception as e:
                    raise RuntimeError("مقدرتش أفتح فيسبوك، اتأكد من النت وجرب تاني") from e
                page.wait_for_timeout(4000)
                self._dismiss_cookies(page)
                self._absorb(page.content())

                stale, last_count = 0, -1
                while len(self.raw) < max_ads and stale < 5:
                    self._check()
                    page.mouse.wheel(0, 6000)
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    page.wait_for_timeout(1800)
                    while pending:
                        r = pending.pop(0)
                        try:
                            self._absorb(r.text())
                        except Exception:
                            pass
                    if len(self.raw) == last_count:
                        stale += 1
                    else:
                        stale, last_count = 0, len(self.raw)
                        self.log(f"لقيت {len(self.raw)} إعلان لحد دلوقتي…")
                if not self.raw:
                    self._absorb(page.content())
                if not self.raw and "login" in page.url:
                    raise RuntimeError(
                        "فيسبوك طلب تسجيل دخول. فعّل «إظهار المتصفح» من الإعدادات "
                        "وسجّل دخول مرة واحدة، وبعدها هيشتغل عادي."
                    )
            finally:
                ctx.close()

        ads = [normalize(r) for r in self.raw.values()]
        only = target_ad_id(url)
        if only:
            ads = [a for a in ads if a.ad_id == only] or ads[:1]
        return ads[:max_ads]

    @staticmethod
    def _dismiss_cookies(page):
        for label in ("Allow all cookies", "Decline optional cookies",
                      "السماح بكل ملفات تعريف الارتباط", "رفض ملفات تعريف الارتباط الاختيارية"):
            try:
                btn = page.get_by_role("button", name=label)
                if btn.count():
                    btn.first.click(timeout=2000)
                    page.wait_for_timeout(800)
                    return
            except Exception:
                pass


# ---------------------------------------------------------------- saving
EXCEL_HEADERS = ["Ad ID", "الحالة", "تاريخ البداية", "تاريخ النهاية", "المنصات",
                 "العنوان", "نص الإعلان", "زرار CTA", "اللينك", "فيديوهات", "صور",
                 "رابط الإعلان", "الفولدر"]


def _ext_from_url(url: str, default: str) -> str:
    ext = Path(urlparse(url).path).suffix.lower()
    return ext if ext in (".mp4", ".jpg", ".jpeg", ".png", ".webp", ".gif", ".mov") else default


def _download(client, url, dest: Path, cancel=None):
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    tmp = dest.with_suffix(dest.suffix + ".part")
    with client.stream("GET", url) as r:
        r.raise_for_status()
        with open(tmp, "wb") as f:
            for chunk in r.iter_bytes(256 * 1024):
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                f.write(chunk)
    tmp.replace(dest)
    return dest


def ad_folder(root: Path, ad: AdRecord) -> Path:
    page = sanitize_filename(ad.page_name or ad.page_id or "صفحة غير معروفة", 80)
    name = f"{ad.start_date or 'بدون تاريخ'} - {ad.ad_id}"
    return root / "Ad Library" / page / name


def write_ad_text(folder: Path, ad: AdRecord):
    status = "شغال" if ad.is_active else ("متوقف" if ad.is_active is False else "—")
    lines = [
        f"الصفحة: {ad.page_name}",
        f"رقم الإعلان: {ad.ad_id}",
        f"الحالة: {status}",
        f"من: {ad.start_date or '—'}   إلى: {ad.end_date or '—'}",
        f"المنصات: {', '.join(ad.platforms) or '—'}",
        f"زرار CTA: {ad.cta or '—'}",
        f"اللينك: {ad.link_url or '—'}",
        f"رابط الإعلان: {ad.library_url}",
        "",
        "العنوان:",
        ad.title or "—",
        "",
        "نص الإعلان:",
        ad.body or "—",
    ]
    if ad.caption:
        lines += ["", "الكابشن:", ad.caption]
    (folder / "نص الإعلان.txt").write_text("\n".join(lines), encoding="utf-8-sig")


def update_excel(page_dir: Path, ads: list[AdRecord], log=print):
    from openpyxl import Workbook, load_workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    path = page_dir / "الإعلانات.xlsx"
    rows: dict[str, list] = {}
    if path.exists():
        try:
            wb = load_workbook(path)
            ws = wb.active
            for r in ws.iter_rows(min_row=2, values_only=True):
                if r and r[0]:
                    rows[str(r[0])] = list(r)
        except Exception:
            pass
    for ad in ads:
        status = "شغال" if ad.is_active else ("متوقف" if ad.is_active is False else "")
        rows[ad.ad_id] = [ad.ad_id, status, ad.start_date, ad.end_date, ", ".join(ad.platforms),
                          ad.title, ad.body, ad.cta, ad.link_url, len(ad.videos), len(ad.images),
                          ad.library_url, ad_folder(page_dir.parent.parent, ad).name]

    wb = Workbook()
    ws = wb.active
    ws.title = "Ads"
    ws.sheet_view.rightToLeft = True
    ws.append(EXCEL_HEADERS)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1F6FB2")
        c.alignment = Alignment(horizontal="center", vertical="center")
    for r in sorted(rows.values(), key=lambda x: str(x[2] or ""), reverse=True):
        ws.append(r)
    widths = [18, 9, 13, 13, 18, 30, 60, 14, 35, 9, 7, 40, 28]
    for i, w in enumerate(widths):
        ws.column_dimensions[chr(65 + i)].width = w
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "A2"
    try:
        wb.save(path)
    except PermissionError:
        alt = page_dir / f"الإعلانات {datetime.now():%Y-%m-%d %H-%M}.xlsx"
        wb.save(alt)
        log(f"ملف الإكسيل مفتوح، اتحفظ نسخة جديدة: {alt.name}")


def save_ads(ads: list[AdRecord], root: Path, log=print, progress=None, cancel=None,
             on_video=None) -> list[Path]:
    """Download media + text for each ad. Returns the page folders."""
    progress = progress or (lambda i, n: None)
    root = Path(root)
    pages: dict[Path, list[AdRecord]] = {}
    with httpx.Client(follow_redirects=True, timeout=httpx.Timeout(30, read=120),
                      headers={"User-Agent": UA}) as client:
        for i, ad in enumerate(ads, 1):
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            folder = ad_folder(root, ad)
            folder.mkdir(parents=True, exist_ok=True)
            pages.setdefault(folder.parent, []).append(ad)
            write_ad_text(folder, ad)
            (folder / "ad.json").write_text(json.dumps(asdict(ad), ensure_ascii=False, indent=1),
                                            encoding="utf-8")
            for n, u in enumerate(ad.videos, 1):
                dest = folder / (f"فيديو {n}" + _ext_from_url(u, ".mp4"))
                try:
                    _download(client, u, dest, cancel)
                    if on_video:
                        on_video(dest)
                except Cancelled:
                    raise
                except Exception as e:
                    log(f"إعلان {ad.ad_id}: فشل تحميل فيديو ({e})")
            for n, u in enumerate(ad.images, 1):
                dest = folder / (f"صورة {n}" + _ext_from_url(u, ".jpg"))
                try:
                    _download(client, u, dest, cancel)
                except Cancelled:
                    raise
                except Exception as e:
                    log(f"إعلان {ad.ad_id}: فشل تحميل صورة ({e})")
            progress(i, len(ads))
    for page_dir, page_ads in pages.items():
        update_excel(page_dir, page_ads, log)
    return list(pages)


# ---------------------------------------------------------------- loading saved ads
_TXT_FIELDS = {"الصفحة": "page_name", "رقم الإعلان": "ad_id", "زرار CTA": "cta",
               "اللينك": "link_url"}


def _parse_ad_text(text: str) -> AdRecord | None:
    """Rebuild an AdRecord from «نص الإعلان.txt» (for folders saved before ad.json existed)."""
    lines = text.lstrip("\ufeff").splitlines()
    data: dict = {}
    i = 0
    while i < len(lines) and lines[i].strip():
        line = lines[i]
        if line.startswith("من:"):
            m = re.match(r"من:\s*(\S+)\s+إلى:\s*(\S+)", line)
            if m:
                data["start_date"] = "" if m.group(1) == "—" else m.group(1)
                data["end_date"] = "" if m.group(2) == "—" else m.group(2)
        elif line.startswith("الحالة:"):
            v = line.split(":", 1)[1].strip()
            data["is_active"] = True if v == "شغال" else (False if v == "متوقف" else None)
        elif line.startswith("المنصات:"):
            v = line.split(":", 1)[1].strip()
            data["platforms"] = [] if v == "—" else [x.strip() for x in v.split(",")]
        else:
            key, _, val = line.partition(":")
            if key.strip() in _TXT_FIELDS:
                val = val.strip()
                data[_TXT_FIELDS[key.strip()]] = "" if val == "—" else val
        i += 1
    rest = "\n".join(lines[i:])
    m = re.search(r"العنوان:\n(.*?)\n\nنص الإعلان:\n(.*?)(?:\n\nالكابشن:\n(.*))?$", rest, re.S)
    if m:
        data["title"] = "" if m.group(1).strip() == "—" else m.group(1).strip()
        data["body"] = "" if m.group(2).strip() == "—" else m.group(2).strip()
        data["caption"] = (m.group(3) or "").strip()
    if not data.get("ad_id"):
        return None
    return AdRecord(**data)


def load_saved_ad(folder: Path) -> AdRecord | None:
    j = folder / "ad.json"
    if j.exists():
        try:
            d = json.loads(j.read_text(encoding="utf-8"))
            return AdRecord(**{k: v for k, v in d.items() if k in AdRecord.__dataclass_fields__})
        except Exception:
            pass
    t = folder / "نص الإعلان.txt"
    if t.exists():
        return _parse_ad_text(t.read_text(encoding="utf-8-sig"))
    return None
