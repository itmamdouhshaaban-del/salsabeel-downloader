"""AI analysis of downloaded Ad Library pages.

For every page folder:
  1. (optional) transcribes ad videos that have no transcript yet
  2. analyzes ads in batches (hook, offer, price, angle, audience, strengths,
     weaknesses, score) — batching keeps us inside free-tier request limits
  3. writes a page-level competitor summary
  4. produces «تقرير التحليل.html» (open in browser / print to PDF),
     an «التحليل» sheet in the page Excel, and «تحليل الإعلان.txt» per ad.

Results are cached per ad (analysis.json), so re-running only does new ads.
Works with any OpenAI-compatible API (Groq by default).
"""
import html
import json
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

import httpx

import transcribe
from adlibrary import AdRecord, load_saved_ad
from config import app_data_dir
from utils import Cancelled

VIDEO_EXT = {".mp4", ".mov", ".webm", ".m4v"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
REPORT_NAME = "تقرير التحليل.html"


class DailyLimit(RuntimeError):
    pass


# ---------------------------------------------------------------- LLM client
class LLM:
    def __init__(self, base_url: str, api_key: str, model: str, log=print, cancel=None):
        if not api_key:
            raise RuntimeError("حط مفتاح Groq في الإعدادات الأول (مجاني من console.groq.com/keys)")
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.key = api_key
        self.model = model
        self.log = log
        self.cancel = cancel
        self.client = httpx.Client(timeout=httpx.Timeout(180, connect=30))

    def close(self):
        self.client.close()

    def chat_json(self, system: str, user: str, max_tokens: int = 6000) -> dict:
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "temperature": 0.3,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
        }
        if "gpt-oss" in self.model:
            body["reasoning_effort"] = "low"
        for attempt in range(7):
            if self.cancel is not None and self.cancel.is_set():
                raise Cancelled()
            try:
                r = self.client.post(self.url, json=body,
                                     headers={"Authorization": f"Bearer {self.key}"})
            except httpx.HTTPError as e:
                if attempt == 6:
                    raise RuntimeError(f"مشكلة في الاتصال: {e}")
                time.sleep(5)
                continue
            if r.status_code == 200:
                content = r.json()["choices"][0]["message"].get("content") or ""
                return _parse_json(content)
            msg = _error_text(r)
            if r.status_code == 401:
                raise RuntimeError("مفتاح الذكاء الاصطناعي غلط، راجعه في الإعدادات")
            if r.status_code == 429:
                if re.search(r"per day|RPD|TPD|daily", msg, re.I):
                    raise DailyLimit("خلصت حدود الاستخدام المجانية النهارده. كمّل بكرة "
                                     "من «حلّل بيدج محمّلة» وهيكمّل من مكان ما وقف.")
                wait = float(r.headers.get("retry-after") or 20)
                self.log(f"الحد في الدقيقة اتملى، مستني {int(min(wait, 90))} ثانية…")
                time.sleep(min(wait, 90) + 1)
                continue
            if r.status_code in (400, 404) and "model" in msg.lower() and (
                    "not" in msg.lower() or "decommission" in msg.lower()):
                raise RuntimeError(f"الموديل «{self.model}» مش متاح. غيّره من الإعدادات. ({msg[:120]})")
            if r.status_code == 400 and "json" in msg.lower() and attempt < 2:
                body.pop("response_format", None)   # some providers lack JSON mode
                continue
            if r.status_code >= 500 and attempt < 6:
                time.sleep(5 * (attempt + 1))
                continue
            raise RuntimeError(f"الذكاء الاصطناعي رد بخطأ: {msg[:200]}")
        raise RuntimeError("السيرفر مشغول، جرّب كمان شوية")


def _error_text(r) -> str:
    try:
        return r.json().get("error", {}).get("message", r.text)
    except Exception:
        return r.text


def _parse_json(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            return json.loads(m.group(0))
        raise RuntimeError("رد الذكاء الاصطناعي مش مفهوم، جرّب تاني")


# ---------------------------------------------------------------- page data
@dataclass
class PageAd:
    folder: Path
    ad: AdRecord
    videos: list[Path] = field(default_factory=list)
    images: list[Path] = field(default_factory=list)
    transcript: str = ""
    analysis: dict = field(default_factory=dict)

    @property
    def run_days(self) -> int | None:
        try:
            start = datetime.strptime(self.ad.start_date, "%Y-%m-%d").date()
        except Exception:
            return None
        end = date.today()
        if self.ad.is_active is False and self.ad.end_date:
            try:
                end = datetime.strptime(self.ad.end_date, "%Y-%m-%d").date()
            except Exception:
                pass
        return max(1, (end - start).days + 1)

    @property
    def content_score(self) -> float:
        a = self.analysis
        return _num(a.get("content_score", a.get("score")))

    @property
    def longevity(self) -> tuple[str, str]:
        """(label, css class). Signal that the advertiser keeps paying — NOT proof of sales."""
        d = self.run_days
        if not d:
            return "غير معروف", "mid"
        if self.ad.is_active and d < 14:
            return "جديد", "new"
        if d >= 60:
            return "قوي", "good"
        if d >= 30:
            return "متوسط", "mid"
        return "ضعيف", "bad"

    @property
    def missing_media(self) -> bool:
        return bool(self.ad.videos or self.ad.images) and not (self.videos or self.images)

    @property
    def fmt(self) -> str:
        if self.videos or self.ad.videos:
            return "فيديو"
        n = len(self.images) or len(self.ad.images)
        return "كاروسيل" if n > 1 else "صورة"


def _transcript_files(folder: Path) -> list[Path]:
    return sorted(folder.glob("* - تفريغ.txt"))


def load_page(page_dir: Path) -> list[PageAd]:
    items = []
    for folder in sorted(p for p in page_dir.iterdir() if p.is_dir()):
        ad = load_saved_ad(folder)
        if not ad:
            continue
        files = sorted(folder.iterdir())
        it = PageAd(folder, ad,
                    videos=[f for f in files if f.suffix.lower() in VIDEO_EXT],
                    images=[f for f in files if f.suffix.lower() in IMAGE_EXT])
        it.transcript = "\n".join(t.read_text(encoding="utf-8-sig").strip()
                                  for t in _transcript_files(folder))
        cache = folder / "analysis.json"
        if cache.exists():
            try:
                it.analysis = json.loads(cache.read_text(encoding="utf-8"))
            except Exception:
                pass
        items.append(it)
    return items


def find_page_dirs(path: Path) -> list[Path]:
    """Accepts a page folder, the «Ad Library» folder, or the downloads root."""
    path = Path(path)
    if (path / "Ad Library").is_dir():
        path = path / "Ad Library"

    def is_page(p: Path) -> bool:
        return any(load_saved_ad(c) for c in p.iterdir() if c.is_dir())

    if is_page(path):
        return [path]
    return [p for p in sorted(path.iterdir()) if p.is_dir() and is_page(p)]


# ---------------------------------------------------------------- prompts
SYSTEM = (
    "أنت ميديا باير وخبير تسويق محترف في السوق المصري. بتحلل إعلانات فيسبوك وإنستجرام "
    "بتاعة منافس عشان صاحب بيزنس يتعلم منها ويعمل إعلانات أقوى. "
    "اكتب بالعربي المصري البسيط، جمل قصيرة ومحددة، من غير كلام عام. "
    "رد بـ JSON بس من غير أي كلام قبله أو بعده."
)

AD_SCHEMA = """{"ads": [{
  "ad_id": "نفس رقم الإعلان",
  "hook": "أول جملة أو الفكرة اللي بتشد الانتباه في أول ٣ ثواني",
  "offer": "العرض أو الميزة الأساسية اللي بيبيعها",
  "price": "أي سعر أو خصم أو قسط مذكور، أو فاضي",
  "installments": true,
  "cta": "المطلوب من العميل يعمله",
  "angle": "زاوية البيع: سعر / جودة / صحة / ثقة وضمان / عرض محدود / مشكلة وحل / غيره",
  "audience": "مين الجمهور اللي الإعلان بيكلمه",
  "strengths": ["نقطة قوة", "..."],
  "weaknesses": ["نقطة ضعف", "..."],
  "content_score": 7,
  "verdict": "جملة واحدة: المحتوى ده قوي أو ضعيف وليه"
}]}"""

SUMMARY_SCHEMA = """{
  "overview": "٣-٤ جمل: المنافس ده بيعلن إزاي وبيركّز على إيه",
  "strategy": "استراتيجيته الواضحة في الإعلانات",
  "winning_patterns": ["حاجة متكررة في إعلاناته اللي شغالة من بدري", "..."],
  "top_hooks": ["أقوى جمل افتتاحية استخدمها", "..."],
  "offers": ["العروض والأسعار اللي بيقدمها", "..."],
  "gaps": ["نقطة ضعف أو فرصة ممكن تستغلها ضده", "..."],
  "recommendations": ["خطوة عملية تعملها في إعلاناتك عشان تكسبه", "..."],
  "ad_ideas": ["فكرة إعلان جاهزة: الخطاف + العرض + الـ CTA", "..."],
  "best_ads": ["رقم إعلان", "..."],
  "opportunities": [{"competitor": "اللي ظاهر أو مش ظاهر في إعلانات المنافس",
                     "basis": "shown أو not_shown",
                     "ours": "الفرصة لنشاطنا"}],
  "gap": {
    "competitor_wins": [{"point": "حاجة المنافس متفوق فيها في إعلاناته", "evidence": "الدليل من الإعلانات"}],
    "our_wins": [{"point": "ميزة عندنا مش ظاهرة في إعلاناته", "evidence": "من مميزاتنا المكتوبة"}],
    "untapped": ["زاوية مفيش حد فينا بيستغلها تسويقياً", "..."],
    "test": {"idea": "أهم فرصة تستاهل تتجرب بإعلان مدفوع", "why": "ليه",
             "audience": "الجمهور", "how": "إزاي تختبرها (مثلاً إعلانين بنفس الميزانية)",
             "metric": "هتقيس النجاح بإيه"}
  },
  "our_ads": [{"angle": "زاوية مختلفة عن الباقيين", "product": "المنتج من قايمتنا",
               "price": "السعر من قايمتنا أو فاضي", "hook": "...", "body": "نص الإعلان كامل",
               "cta": "...", "based_on": "الفجوة أو الميزة اللي الإعلان مبني عليها"}]
}"""


def _clip(s: str, n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[:n] + "…"


def _ad_payload(it: PageAd) -> dict:
    a = it.ad
    return {
        "ad_id": a.ad_id, "format": it.fmt, "title": _clip(a.title, 200),
        "text": _clip(a.body, 1200), "cta_button": a.cta, "link": a.link_url,
        "video_speech": _clip(it.transcript, 1500),
    }


def _batch_prompt(batch: list[PageAd]) -> str:
    ads = json.dumps([_ad_payload(i) for i in batch], ensure_ascii=False)
    return (
        "حلّل كل إعلان من الإعلانات دي لوحده.\n"
        "content_score من 1 لـ 10 = جودة المحتوى الإعلاني بس: قوة الخطاف، ووضوح العرض، "
        "ووضوح المطلوب من العميل، ومناسبته للجمهور. متخمّنش المبيعات أو النتائج.\n"
        "video_speech = الكلام اللي اتقال في الفيديو (لو موجود)، وهو أهم من نص الإعلان في تحديد الـ hook.\n"
        "متكتبش أي معلومة مش موجودة في بيانات الإعلان.\n"
        f"ارجع JSON بالشكل ده بالظبط:\n{AD_SCHEMA}\n\nالإعلانات:\n{ads}"
    )


def sample_confidence(n: int) -> tuple[str, str]:
    """(label, explanation) for how much the page-level conclusions can be trusted."""
    if n < 10:
        return "أولية جداً", f"العينة {n} إعلان بس، فالاستنتاجات مؤشرات أولية ومينفعش نحكم بيها على استراتيجية المنافس كلها."
    if n < 30:
        return "أولية", f"العينة {n} إعلان، كويسة كبداية لكن الاستنتاجات لسه محتاجة تأكيد."
    return "معقولة", f"العينة {n} إعلان، كافية نسبياً لفهم اتجاه المنافس."


HISTORY_FILE = "our_ads_history.json"


def _load_history() -> list[dict]:
    try:
        return json.loads((app_data_dir() / HISTORY_FILE).read_text(encoding="utf-8"))[-20:]
    except Exception:
        return []


def _save_history(ads: list[dict]):
    hist = _load_history()
    for a in ads:
        if any(_similar(a.get("hook"), h.get("hook")) for h in hist):
            continue  # same idea already recorded (e.g. re-running the analysis)
        hist.append({"angle": a.get("angle"), "hook": a.get("hook"), "product": a.get("product")})
    (app_data_dir() / HISTORY_FILE).write_text(json.dumps(hist[-20:], ensure_ascii=False, indent=1),
                                               encoding="utf-8")


# ---------------------------------------------------------------- code-level checks
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
_NUM_RE = re.compile(r"\d[\d,٬.]*")
MONEY_MIN = 50          # numbers below this are counts (7 مراحل، سنتين…), not prices


def _norm(t) -> str:
    t = re.sub(r"[\u064B-\u0652\u0670\u0640]", "", str(t or ""))   # tashkeel + tatweel
    t = t.translate(_AR_DIGITS).lower()
    t = re.sub(r"[إأآا]", "ا", t)
    t = t.replace("ة", "ه").replace("ى", "ي")
    t = re.sub(r"[^\w\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _similar(a, b, threshold: float = 0.9) -> bool:
    """Same idea = same words (≥80% overlap) or near-identical spelling."""
    from difflib import SequenceMatcher
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return False
    if a == b:
        return True
    wa, wb = set(a.split()), set(b.split())
    jaccard = len(wa & wb) / len(wa | wb)
    short, long_ = (wa, wb) if len(wa) <= len(wb) else (wb, wa)
    if len(short) >= 3 and short <= long_:      # one hook is the other plus extra words
        return True
    return jaccard >= 0.8 or SequenceMatcher(None, a, b).ratio() >= threshold


def _numbers(text) -> set[int]:
    out = set()
    for m in _NUM_RE.findall(str(text or "").translate(_AR_DIGITS)):
        digits = re.sub(r"[,٬]", "", m).split(".")[0]
        if digits.isdigit():
            out.add(int(digits))
    return out


def parse_catalog(text: str) -> list[dict]:
    """«فلتر 7 مراحل — 4,500 كاش أو مقدم 500» → name + every number on the line."""
    items = []
    for line in (text or "").splitlines():
        line = line.strip(" -•\t")
        if not line:
            continue
        name = re.split(r"\s[—–:-]\s|[—–:]", line, maxsplit=1)[0].strip()
        items.append({"line": line, "name": name or line, "numbers": _numbers(line)})
    return items


def _match_product(product: str, catalog: list[dict]) -> dict | None:
    p = _norm(product)
    if not p:
        return None
    best, best_score = None, 0.0
    for c in catalog:
        n = _norm(c["name"])
        if not n:
            continue
        if _numbers(p) != _numbers(n):     # «فلتر 10 مراحل» is not «فلتر 7 مراحل»
            continue
        if p in n or n in p:
            return c
        pt, nt = set(p.split()), set(n.split())
        score = len(pt & nt) / max(len(nt), 1)
        if score > best_score:
            best, best_score = c, score
    return best if best_score >= 0.6 else None


def _scrub_prices(text: str, allowed: set[int]) -> tuple[str, list[int]]:
    """Replace money-sized numbers that aren't in the catalog."""
    removed = []

    def sub(m):
        digits = re.sub(r"[,٬]", "", m.group(0).translate(_AR_DIGITS)).split(".")[0]
        if len(digits) >= 8:          # phone numbers, not prices
            return m.group(0)
        if digits.isdigit() and int(digits) >= MONEY_MIN and int(digits) not in allowed:
            removed.append(int(digits))
            return "[راجع السعر]"
        return m.group(0)
    return re.sub(r"[\d٠-٩][\d٠-٩,٬.]*", sub, str(text or "")), removed


def validate_our_ads(ads: list, catalog_text: str, history: list[dict]) -> tuple[list[dict], list[str]]:
    """Checks done in code, not trusted to the model:
    product must be in our list, prices must match that product's line,
    the 3 ads must differ from each other and from ideas already used."""
    catalog = parse_catalog(catalog_text)
    all_numbers = set().union(*(c["numbers"] for c in catalog)) if catalog else set()
    clean, notes = [], []
    for a in ads:
        if not isinstance(a, dict) or not a.get("body"):
            continue
        a = dict(a)
        label = a.get("angle") or a.get("hook") or "إعلان"
        # 1) distinct from the other proposed ads
        if any(_similar(a.get("hook"), b.get("hook")) or _similar(a.get("angle"), b.get("angle"))
               for b in clean):
            notes.append(f"اتشال إعلان «{label}» لأنه شبه إعلان تاني في نفس التقرير.")
            continue
        # 2) not a repeat of an earlier idea
        if any(_similar(a.get("hook"), h.get("hook")) for h in history):
            notes.append(f"اتشال إعلان «{label}» لأن نفس الخطاف اتقترح قبل كده.")
            continue
        # 3) product + price must come from our list
        match = _match_product(a.get("product"), catalog) if catalog else None
        if a.get("product") and catalog and not match:
            notes.append(f"المنتج «{a['product']}» مش في قايمة منتجاتك، اتشال هو وسعره.")
            a["product"], a["price"] = "", ""
        allowed = match["numbers"] if match else set()
        if a.get("price"):
            bad = [n for n in _numbers(a["price"]) if n >= MONEY_MIN and n not in allowed]
            if bad or not match:
                notes.append(f"سعر «{a['price']}» في إعلان «{label}» مش مطابق لقايمتك، اتشال.")
                a["price"] = ""
        if match:
            a["product"] = match["name"]
        for key in ("hook", "body", "cta"):
            a[key], removed = _scrub_prices(a.get(key), allowed or all_numbers)
            if removed:
                notes.append(f"رقم {', '.join(map(str, removed))} في إعلان «{label}» مش في قايمتك، "
                             "اتحط مكانه [راجع السعر].")
        clean.append(a)
    if not catalog and any(x.get("price") for x in ads if isinstance(x, dict)):
        notes.append("مفيش قايمة منتجات وأسعار في الإعدادات، فكل الأسعار اتشالت.")
    return clean, notes


def _profile_block(s) -> str:
    name = getattr(s, "business_name", "") or ""
    strengths = getattr(s, "business_strengths", "") or ""
    products = getattr(s, "business_products", "") or ""
    segment = getattr(s, "business_segment", "") or ""
    if not (name or strengths):
        return ("\nبيانات نشاطنا مش متسجلة: رجّع opportunities = [] و our_ads = [] "
                "و gap فيه competitor_wins و untapped بس.\n")
    hist = _load_history()
    used = "\n".join(f"- {h.get('angle')}: {h.get('hook')}" for h in hist) or "—"
    return (
        f"\nنشاطنا: «{name or 'نشاطنا'}».\n"
        f"مميزاتنا الحقيقية:\n{strengths or '—'}\n"
        f"منتجاتنا وأسعارنا الحقيقية:\n{products or '— (مش متسجلة: متكتبش أسعار)'}\n"
        f"شريحة عملائنا: {segment or '—'}\n"
        "- opportunities (٤-٨ صفوف): basis = shown لو الحاجة ظاهرة فعلاً في إعلاناته، "
        "و not_shown لو مش ظاهرة. في حالة not_shown اكتب «مش ظاهر في إعلاناته» ومتقولش "
        "«مفيش» أو «مش بيقدّم»، لأن عدم ذكرها مش معناه إنها مش موجودة عنده.\n"
        "- gap.competitor_wins: بالدليل من إعلاناته. gap.our_wins: من مميزاتنا المكتوبة بس "
        "واللي مش ظاهرة في إعلاناته. gap.untapped: زوايا محدش فينا بيستغلها. "
        "gap.test: فرصة واحدة بس، الأقوى، مع طريقة اختبار ومقياس واضح (زي تكلفة الرسالة).\n"
        "- our_ads: ٣ إعلانات، كل واحد بزاوية مختلفة ولمنتج مناسب للشريحة. استخدم المنتجات "
        "والأسعار المكتوبة بس، ولو السعر مش مكتوب سيبه فاضي ومتألفش رقم. استخدم مميزاتنا "
        "المكتوبة بس، ولو فرصة محتاجة ميزة مش عندنا اكتبها كاقتراح «لو تقدر تقدّم…». "
        "متقلدش كلام المنافس.\n"
        f"- رسايل استخدمناها قبل كده (متكررهاش، ولا نفس الزاوية بنفس الخطاف):\n{used}\n"
    )


def _summary_prompt(page: str, items: list[PageAd], stats: dict, facts: list[str], s=None) -> str:
    rows = []
    for it in sorted(items, key=lambda i: -(i.run_days or 0))[:60]:
        a = it.analysis
        rows.append({"ad_id": it.ad.ad_id, "format": it.fmt, "run_days": it.run_days,
                     "longevity": it.longevity[0], "active": it.ad.is_active,
                     "hook": a.get("hook"), "offer": a.get("offer"), "price": a.get("price"),
                     "installments": a.get("installments"), "angle": a.get("angle"),
                     "content_score": it.content_score})
    ours = _profile_block(s)
    conf, conf_text = sample_confidence(len(items))
    return (
        f"دي تحليلات إعلانات صفحة «{page}».\n"
        f"حقائق محسوبة من البيانات (دي الأرقام الصحيحة الوحيدة):\n- " + "\n- ".join(facts) + "\n"
        "قواعد مهمة:\n"
        "- كل استنتاج لازم يكون مبني على الحقائق دي أو على تحليلات الإعلانات. ممنوع تقارن بين "
        "الفيديو والصور أو تتكلم عن نوع عدده صفر.\n"
        "- مدة التشغيل معناها إن المعلن مكمّل يصرف، مش دليل على المبيعات. متقولش إن إعلان «بيبيع» أو «ناجح في المبيعات».\n"
        "- best_ads: لحد ٥ إعلانات تستحق الدراسة (محتوى قوي و/أو مستمر مدة طويلة).\n"
        f"- درجة الثقة في العينة: {conf}. {conf_text} اكتب الاستنتاجات بلغة تناسب الدرجة دي "
        "(«في الإعلانات اللي ظهرت…» بدل «المنافس دايماً…»).\n"
        + ours +
        f"ارجع JSON بالشكل ده بالظبط:\n{SUMMARY_SCHEMA}\n\nالإعلانات:\n"
        f"{json.dumps(rows, ensure_ascii=False)}"
    )


def page_facts(items: list[PageAd], stats: dict) -> list[str]:
    """Plain facts computed in code — the report and the AI both rely on these."""
    facts = [f"عدد الإعلانات {stats['total']}، الشغال منها دلوقتي {stats['active']}",
             f"فيديو: {stats['videos']} — صور/كاروسيل: {stats['images']}"]
    for fmt in ("فيديو", "صورة", "كاروسيل"):
        days = [i.run_days for i in items if i.fmt == fmt and i.run_days]
        if days:
            facts.append(f"متوسط مدة تشغيل إعلانات «{fmt}»: {round(sum(days) / len(days))} يوم "
                         f"({len(days)} إعلان)")
    long_ = sum(1 for i in items if (i.run_days or 0) >= 60)
    facts.append(f"إعلانات مستمرة ٦٠ يوم أو أكتر: {long_}")
    analyzed = [i for i in items if i.analysis]
    if analyzed:
        inst = sum(1 for i in analyzed if i.analysis.get("installments"))
        facts.append(f"إعلانات بتذكر التقسيط: {inst} من {len(analyzed)}")
    return facts


def _guard_summary(summary: dict, stats: dict) -> dict:
    """Drop statements about a media type the page has none of."""
    banned = []
    if stats["videos"] == 0:
        banned.append("فيديو")
    if stats["images"] == 0:
        banned += ["صور", "صورة"]
    if not banned:
        return summary

    def ok(t) -> bool:
        return not any(b in str(t) for b in banned)

    out = dict(summary)
    for k in ("winning_patterns", "top_hooks", "offers", "gaps", "recommendations", "ad_ideas"):
        out[k] = [x for x in summary.get(k) or [] if ok(x)]
    for k in ("overview", "strategy"):
        parts = re.split(r"(?<=[.،!؟])\s+", str(summary.get(k) or ""))
        out[k] = " ".join(p for p in parts if ok(p))
    return out


# ---------------------------------------------------------------- main flow
def page_stats(items: list[PageAd]) -> dict:
    days = [i.run_days for i in items if i.run_days]
    return {
        "total": len(items),
        "active": sum(1 for i in items if i.ad.is_active),
        "videos": sum(1 for i in items if i.fmt == "فيديو"),
        "images": sum(1 for i in items if i.fmt != "فيديو"),
        "avg_days": round(sum(days) / len(days)) if days else 0,
        "max_days": max(days) if days else 0,
        "over_30_days": sum(1 for d in days if d >= 30),
    }


def analyze_page(page_dir: Path, s, log=print, progress=None, cancel=None,
                 transcribe_videos=True) -> Path:
    """Analyze one page folder. `s` is Settings. Returns the report path."""
    progress = progress or (lambda pct, text: None)
    page_dir = Path(page_dir)
    items = load_page(page_dir)
    if not items:
        raise RuntimeError("الفولدر ده مفيهوش إعلانات محمّلة")
    page = items[0].ad.page_name or page_dir.name
    log(f"تحليل «{page}»: {len(items)} إعلان")

    # 1) transcripts for videos (speech is the real hook in video ads)
    if transcribe_videos and s.groq_api_key:
        todo = [i for i in items if i.videos and not i.transcript and not i.analysis]
        for n, it in enumerate(todo, 1):
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            progress(int(n * 30 / len(todo)), f"تفريغ فيديو {n} من {len(todo)}")
            try:
                txt, _ = transcribe.transcribe(it.videos[0], s.groq_api_key, s.groq_model,
                                               log, cancel)
                it.transcript = txt.read_text(encoding="utf-8-sig")
            except Cancelled:
                raise
            except Exception as e:
                log(f"تفريغ {it.folder.name}: {e}")
                if "حدود" in str(e) or "per day" in str(e).lower():
                    break

    llm = LLM(s.llm_base_url, s.llm_api_key or s.groq_api_key, s.llm_model, log, cancel)
    try:
        # 2) per-ad analysis in batches
        todo = [i for i in items if not i.analysis]
        size = max(1, int(s.llm_batch))
        batches = [todo[k:k + size] for k in range(0, len(todo), size)]
        stopped = None
        for b, batch in enumerate(batches, 1):
            progress(30 + int(b * 55 / max(len(batches), 1)),
                     f"تحليل مجموعة {b} من {len(batches)}")
            try:
                data = llm.chat_json(SYSTEM, _batch_prompt(batch))
            except DailyLimit as e:
                stopped = str(e)
                break
            by_id = {str(x.get("ad_id")): x for x in (data.get("ads") or []) if isinstance(x, dict)}
            for it in batch:
                res = by_id.get(it.ad.ad_id)
                if not res:
                    continue
                res["model"] = s.llm_model
                it.analysis = res
                (it.folder / "analysis.json").write_text(
                    json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
                write_ad_analysis_txt(it)

        analyzed = [i for i in items if i.analysis]
        if not analyzed:
            raise RuntimeError(stopped or "مقدرتش أحلل الإعلانات، جرّب تاني")

        # 3) page summary
        stats = page_stats(items)
        progress(90, "بيكتب الملخص التنافسي")
        summary_file = page_dir / "summary.json"
        try:
            facts = page_facts(items, stats)
            summary = llm.chat_json(SYSTEM, _summary_prompt(page, analyzed, stats, facts, s), 8000)
            summary = _guard_summary(summary, stats)
            raw_ads = summary.get("our_ads") or (
                [summary["our_ad"]] if isinstance(summary.get("our_ad"), dict) else [])
            summary["our_ads"], summary["checks"] = validate_our_ads(
                raw_ads, getattr(s, "business_products", ""), _load_history())
            summary.pop("our_ad", None)
            if summary["our_ads"]:
                _save_history(summary["our_ads"])
            summary_file.write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                                    encoding="utf-8")
        except DailyLimit as e:
            stopped = stopped or str(e)
            summary = (json.loads(summary_file.read_text(encoding="utf-8"))
                       if summary_file.exists() else {})
    finally:
        llm.close()

    # 4) outputs
    report = page_dir / REPORT_NAME
    report.write_text(build_report(page, items, summary, stats, s.llm_model,
                                   getattr(s, "business_name", "")), encoding="utf-8")
    update_excel_analysis(page_dir, items, log)
    progress(100, f"تم: {len(analyzed)} من {len(items)} إعلان")
    if stopped:
        log(stopped)
    return report


# ---------------------------------------------------------------- outputs
def write_ad_analysis_txt(it: PageAd):
    a = it.analysis
    lines = [
        f"تقييم المحتوى: {it.content_score:g}/10  —  {a.get('verdict', '')}",
        f"مؤشر الاستمرار: {it.longevity[0]} ({it.run_days or '—'} يوم) "
        "— ده معناه إن المعلن مكمّل يصرف، مش دليل على المبيعات",
        "",
        f"الخطاف: {a.get('hook', '')}",
        f"العرض: {a.get('offer', '')}",
        f"السعر/الخصم: {a.get('price') or '—'}",
        f"تقسيط: {'أيوه' if a.get('installments') else 'لأ'}",
        f"المطلوب من العميل: {a.get('cta', '')}",
        f"زاوية البيع: {a.get('angle', '')}",
        f"الجمهور: {a.get('audience', '')}",
        "",
        "نقط القوة:", *[f"• {x}" for x in a.get("strengths") or []],
        "",
        "نقط الضعف:", *[f"• {x}" for x in a.get("weaknesses") or []],
    ]
    (it.folder / "تحليل الإعلان.txt").write_text("\n".join(lines), encoding="utf-8-sig")


ANALYSIS_HEADERS = ["Ad ID", "تقييم المحتوى", "مؤشر الاستمرار", "أيام التشغيل", "الحالة", "الشكل", "الخطاف", "العرض",
                    "السعر/الخصم", "تقسيط", "CTA", "زاوية البيع", "الجمهور",
                    "نقط القوة", "نقط الضعف", "الحكم"]


def update_excel_analysis(page_dir: Path, items: list[PageAd], log=print):
    from openpyxl import Workbook, load_workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    path = page_dir / "الإعلانات.xlsx"
    try:
        wb = load_workbook(path) if path.exists() else Workbook()
    except Exception:
        wb = Workbook()
    if "التحليل" in wb.sheetnames:
        del wb["التحليل"]
    ws = wb.create_sheet("التحليل", 0)
    ws.sheet_view.rightToLeft = True
    ws.append(ANALYSIS_HEADERS)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="2E7D4F")
        c.alignment = Alignment(horizontal="center", vertical="center")
    rows = sorted((i for i in items if i.analysis),
                  key=lambda i: (-i.content_score, -(i.run_days or 0)))
    for it in rows:
        a = it.analysis
        ws.append([it.ad.ad_id, it.content_score, it.longevity[0], it.run_days,
                   "شغال" if it.ad.is_active else "متوقف", it.fmt, a.get("hook"), a.get("offer"),
                   a.get("price"), "أيوه" if a.get("installments") else "لأ", a.get("cta"),
                   a.get("angle"), a.get("audience"), "\n".join(a.get("strengths") or []),
                   "\n".join(a.get("weaknesses") or []), a.get("verdict")])
    for i, w in enumerate([18, 9, 10, 9, 8, 9, 40, 35, 18, 7, 18, 18, 25, 40, 40, 40]):
        ws.column_dimensions[chr(65 + i)].width = w
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "A2"
    if "Sheet" in wb.sheetnames and wb["Sheet"].max_row <= 1:
        del wb["Sheet"]
    try:
        wb.save(path)
    except PermissionError:
        alt = page_dir / f"الإعلانات - تحليل {datetime.now():%H-%M}.xlsx"
        wb.save(alt)
        log(f"ملف الإكسيل مفتوح، التحليل اتحفظ في: {alt.name}")


def _num(v) -> float:
    try:
        return float(v)
    except Exception:
        return 0.0


def _e(v) -> str:
    return html.escape(str(v or ""))


def _li(items) -> str:
    return "".join(f"<li>{_e(x)}</li>" for x in items or [] if x)


def _rel(p: Path, base: Path) -> str:
    from urllib.parse import quote
    return "/".join(quote(part) for part in p.relative_to(base).parts)


def build_report(page: str, items: list[PageAd], summary: dict, stats: dict, model: str,
                 business: str = "") -> str:
    base = items[0].folder.parent
    ranked = sorted(items, key=lambda i: (-i.content_score, -(i.run_days or 0)))
    best_ids = [str(x) for x in summary.get("best_ads") or []]
    best = [i for i in ranked if i.ad.ad_id in best_ids] or [i for i in ranked if i.analysis][:5]

    def media(it: PageAd) -> str:
        if it.videos:
            return (f'<video controls preload="none" src="{_e(_rel(it.videos[0], base))}"'
                    + (f' poster="{_e(_rel(it.images[0], base))}"' if it.images else "")
                    + "></video>")
        if it.images:
            return f'<img loading="lazy" src="{_e(_rel(it.images[0], base))}">'
        if it.missing_media:
            return ('<div class="nomedia warn">الميديا ماتحمّلتش<br>'
                    f'<a href="{_e(it.ad.library_url)}" target="_blank">شوفها في مكتبة الإعلانات</a></div>')
        return '<div class="nomedia">إعلان نصي بدون ميديا</div>'

    def card(it: PageAd) -> str:
        a = it.analysis
        score = it.content_score
        cls = "good" if score >= 7 else ("mid" if score >= 5 else "bad")
        lon, lon_cls = it.longevity
        status = "شغال" if it.ad.is_active else "متوقف"
        body = f"""
        <div class="row"><b>الخطاف</b><span>{_e(a.get('hook'))}</span></div>
        <div class="row"><b>العرض</b><span>{_e(a.get('offer'))}</span></div>
        <div class="row"><b>السعر</b><span>{_e(a.get('price') or '—')}{' • تقسيط' if a.get('installments') else ''}</span></div>
        <div class="row"><b>الزاوية</b><span>{_e(a.get('angle'))}</span></div>
        <div class="row"><b>الجمهور</b><span>{_e(a.get('audience'))}</span></div>
        <div class="row"><b>CTA</b><span>{_e(a.get('cta') or it.ad.cta)}</span></div>
        <div class="two"><div><h4>نقط القوة</h4><ul>{_li(a.get('strengths'))}</ul></div>
        <div><h4>نقط الضعف</h4><ul>{_li(a.get('weaknesses'))}</ul></div></div>
        <p class="verdict">{_e(a.get('verdict'))}</p>""" if a else '<p class="muted">لسه ماتحللش</p>'
        extra = ""
        if it.ad.body:
            extra += f"<details><summary>نص الإعلان</summary><p>{_e(it.ad.body)}</p></details>"
        if it.transcript:
            extra += f"<details><summary>الكلام في الفيديو</summary><p>{_e(it.transcript)}</p></details>"
        return f"""
        <article class="card">
          <div class="media">{media(it)}</div>
          <div class="info">
            <div class="top">
              <span class="score {cls}" title="جودة المحتوى الإعلاني">المحتوى {score:g}/10</span>
              <span class="score {lon_cls}" title="المعلن مكمّل يصرف قد إيه — مش دليل على المبيعات">الاستمرار: {_e(lon)} • {_e(it.run_days or '—')} يوم</span>
              <span class="tag">{_e(it.fmt)}</span>
              <span class="tag">{_e(status)}</span>
              <a class="lnk" href="{_e(it.ad.library_url)}" target="_blank">فتح الإعلان</a>
            </div>
            {body}{extra}
          </div>
        </article>"""

    def section(title, key):
        vals = summary.get(key) or []
        return f"<section class='box'><h3>{title}</h3><ul>{_li(vals)}</ul></section>" if vals else ""

    facts_html = "<section class='box facts'><h3>حقائق من الأرقام</h3><ul>" + _li(
        page_facts(items, stats)) + "</ul></section>"

    n_done = sum(1 for i in items if i.analysis)
    conf, conf_text = sample_confidence(n_done)
    if n_done < len(items):
        conf_text += (f" التحليل ناقص: اتحلل {n_done} من {len(items)} إعلان، "
                      "والأرقام والاستنتاجات مبنية على اللي اتحلل بس. كمّل التحليل بعدين من «حلّل بيدج محمّلة».")
    else:
        conf_text += f" (اتحلل {n_done} من {len(items)} إعلان)"
    who = business or "نشاطك"

    # competitive gap indicator
    gap = summary.get("gap") if isinstance(summary.get("gap"), dict) else {}

    def gap_list(key):
        out = []
        for x in gap.get(key) or []:
            if isinstance(x, dict):
                ev = f"<small>{_e(x.get('evidence'))}</small>" if x.get("evidence") else ""
                out.append(f"<li>{_e(x.get('point'))}{ev}</li>")
            elif x:
                out.append(f"<li>{_e(x)}</li>")
        return "".join(out) or "<li class='muted'>—</li>"
    test = gap.get("test") if isinstance(gap.get("test"), dict) else {}
    gap_html = ""
    if gap:
        gap_html = f"""<section class="box gapbox"><h3>مؤشر الفجوة التنافسية</h3>
        <div class="gapgrid">
          <div class="q them"><h4>المنافس متفوق في</h4><ul>{gap_list('competitor_wins')}</ul></div>
          <div class="q us"><h4>{_e(who)} متفوق في</h4><ul>{gap_list('our_wins')}</ul></div>
          <div class="q none"><h4>محدش بيستغله تسويقياً</h4><ul>{gap_list('untapped')}</ul></div>
          <div class="q test"><h4>تستاهل تتجرب بإعلان مدفوع</h4>{f"""
            <p><b>{_e(test.get('idea'))}</b></p><p>{_e(test.get('why'))}</p>
            <p><b>الجمهور:</b> {_e(test.get('audience'))}</p>
            <p><b>إزاي تختبرها:</b> {_e(test.get('how'))}</p>
            <p><b>المقياس:</b> {_e(test.get('metric'))}</p>""" if test.get('idea') else "<p class='muted'>—</p>"}</div>
        </div></section>"""

    opp = [o for o in summary.get("opportunities") or [] if isinstance(o, dict)]
    ours_ads = summary.get("our_ads") or ([summary["our_ad"]] if isinstance(summary.get("our_ad"), dict) else [])
    ours_ads = [a for a in ours_ads if isinstance(a, dict) and a.get("body")]

    def basis(o):
        if o.get("basis") == "shown":
            return "<span class='bs shown'>ظاهر في إعلاناته</span>"
        if o.get("basis") == "not_shown":
            return "<span class='bs notshown' title='عدم ذكرها في الإعلانات مش معناه إنها مش موجودة عنده'>مش ظاهر في إعلاناته</span>"
        return ""

    def our_ad_html(a, n):
        meta = " • ".join(x for x in (a.get("product"), a.get("price")) if x)
        return f"""<div class="ourad"><h4>إعلان {n}: {_e(a.get('angle') or '')}</h4>
          {f'<p class="muted">{_e(meta)}</p>' if meta else ''}
          <p><b>الخطاف:</b> {_e(a.get('hook'))}</p>
          <p class="adbody">{_e(a.get('body'))}</p>
          <p><b>المطلوب من العميل:</b> {_e(a.get('cta'))}</p>
          <p class="muted">مبني على: {_e(a.get('based_on'))}</p></div>"""

    if opp or ours_ads or gap:
        rows = "".join(f"<tr><td>{_e(o.get('competitor'))} {basis(o)}</td><td>{_e(o.get('ours'))}</td></tr>"
                       for o in opp)
        learn = f"""<section class="box learn"><h3>ماذا نتعلم من المنافس لصالح {_e(who)}؟</h3>
        {gap_html}
        {f'<table><tr><th>في إعلانات المنافس</th><th>فرصة {_e(who)}</th></tr>{rows}</table>' if rows else ''}
        {f'<p class="muted">«مش ظاهر في إعلاناته» معناه إن الحاجة دي ماظهرتش في الإعلانات اللي اتحللت، مش إن المنافس مش بيقدّمها.</p>' if rows else ''}
        {''.join(our_ad_html(a, n) for n, a in enumerate(ours_ads, 1))}
        {f"<div class='checks'><h4>مراجعة آلية قبل ما تستخدم الإعلانات</h4><ul>{_li(summary.get('checks'))}</ul></div>" if summary.get('checks') else ''}
        </section>"""
    else:
        learn = ("<section class='box learn'><h3>ماذا نتعلم من المنافس لصالحك؟</h3><p class='muted'>"
                 "سجّل اسم نشاطك ومميزاته في الإعدادات (بيانات نشاطك) وحلّل تاني، "
                 "وهيطلعلك جدول الفرص وإعلان جاهز مبني عليها.</p></section>")

    tiles = [("إجمالي الإعلانات", stats["total"]), ("شغال دلوقتي", stats["active"]),
             ("فيديو", stats["videos"]), ("صور", stats["images"]),
             ("متوسط أيام التشغيل", stats["avg_days"]), ("أطول إعلان (يوم)", stats["max_days"]),
             ("شغال +30 يوم", stats["over_30_days"])]
    tiles_html = "".join(f"<div class='tile'><b>{v}</b><span>{t}</span></div>" for t, v in tiles)

    return f"""<!DOCTYPE html>
<html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>تحليل إعلانات {_e(page)}</title>
<style>
:root{{--ink:#1b2430;--mut:#667085;--line:#e4e8ee;--brand:#1f6fb2;--bg:#f5f7fa}}
*{{box-sizing:border-box}} body{{margin:0;font-family:'Segoe UI',Tahoma,sans-serif;color:var(--ink);background:var(--bg);line-height:1.7}}
.wrap{{max-width:1100px;margin:auto;padding:28px 20px 60px}}
header h1{{margin:0;font-size:28px}} header p{{margin:4px 0 0;color:var(--mut)}}
.tiles{{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px;margin:22px 0}}
.tile{{background:#fff;border:1px solid var(--line);border-radius:12px;padding:14px;text-align:center}}
.tile b{{display:block;font-size:26px;color:var(--brand)}} .tile span{{color:var(--mut);font-size:13px}}
.box{{background:#fff;border:1px solid var(--line);border-radius:12px;padding:14px 20px;margin:12px 0}}
.box h3,h2{{margin:6px 0}} h2{{margin-top:34px}}
.grid2{{display:grid;grid-template-columns:1fr 1fr;gap:12px}} .grid2 .box{{margin:0}}
.card{{display:grid;grid-template-columns:260px 1fr;gap:16px;background:#fff;border:1px solid var(--line);border-radius:12px;padding:14px;margin:12px 0;break-inside:avoid}}
.media video,.media img{{width:100%;max-height:420px;object-fit:contain;border-radius:8px;background:#000}}
.nomedia{{height:120px;display:grid;place-items:center;background:#eef1f5;border-radius:8px;color:var(--mut)}}
.top{{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:8px}}
.score{{font-weight:700;padding:2px 10px;border-radius:20px;color:#fff;font-size:13px}} .good{{background:#2e9d5b}} .mid{{background:#d99a1e}} .bad{{background:#c0453b}} .new{{background:#5b6b80}}
.note{{background:#fff8e6;border:1px solid #f2dca5;border-radius:10px;padding:10px 14px;margin:14px 0;font-size:14px}}
.facts{{background:#f7fbf8;border-color:#cfe6d7}}
.learn{{border:2px solid var(--brand)}} .learn table{{width:100%;border-collapse:collapse;margin:8px 0}}
.learn th,.learn td{{border:1px solid var(--line);padding:8px 10px;text-align:right;vertical-align:top}} .learn th{{background:#eef4fb}}
.ourad{{background:#f3f8fd;border-radius:10px;padding:10px 16px;margin-top:12px}} .adbody{{white-space:pre-wrap}}
.warn{{color:#a4532a;text-align:center}}
.conf{{background:#eef4fb;border-color:#c9dcf0}}
.checks{{background:#fff4f2;border:1px solid #f1cfc8;border-radius:10px;padding:8px 14px;margin-top:12px;font-size:14px}}
.bs{{display:inline-block;font-size:12px;border-radius:12px;padding:0 8px;margin-inline-start:4px}} .shown{{background:#e3f3e9;color:#226b40}} .notshown{{background:#fdf1e3;color:#9a5a12}}
.gapbox{{border:none;padding:0;background:transparent}} .gapgrid{{display:grid;grid-template-columns:1fr 1fr;gap:10px}}
.q{{border-radius:10px;padding:10px 14px;border:1px solid var(--line)}} .q h4{{margin:0 0 4px}} .q small{{display:block;color:var(--mut)}}
.them{{background:#fdf3f2}} .us{{background:#f0f9f3}} .none{{background:#f6f4fc}} .test{{background:#fff8e6}} .q p{{margin:4px 0}}
.tag{{background:#eef2f7;border-radius:20px;padding:2px 10px;font-size:13px}}
.lnk{{margin-inline-start:auto;font-size:13px;color:var(--brand)}}
.row{{display:grid;grid-template-columns:80px 1fr;gap:8px;padding:3px 0;border-bottom:1px dashed var(--line)}} .row b{{color:var(--mut);font-weight:600}}
.two{{display:grid;grid-template-columns:1fr 1fr;gap:12px}} h4{{margin:10px 0 2px}} ul{{margin:4px 0;padding-inline-start:20px}}
.verdict{{background:#f3f8fd;border-radius:8px;padding:8px 12px;margin:10px 0 4px}} .muted{{color:var(--mut)}}
details{{margin-top:6px;font-size:14px}} summary{{cursor:pointer;color:var(--brand)}}
footer{{color:var(--mut);font-size:12px;margin-top:30px;text-align:center}}
@media (max-width:760px){{.card,.grid2,.two{{grid-template-columns:1fr}}}}
@media print{{body{{background:#fff}} video{{display:none}} .card{{grid-template-columns:1fr}} details{{display:none}}}}
</style></head><body><div class="wrap">
<header><h1>تحليل إعلانات: {_e(page)}</h1>
<p>تاريخ التقرير: {date.today():%Y-%m-%d} • مصدر البيانات: مكتبة إعلانات Meta</p></header>
<div class="tiles">{tiles_html}</div>
<div class="note conf"><b>درجة الثقة: {_e(conf)}.</b> {_e(conf_text)}</div>
<div class="note"><b>مهم:</b> مكتبة إعلانات Meta مفيهاش أرقام مبيعات أو نتائج. «مؤشر الاستمرار» معناه إن المعلن مكمّل يصرف على الإعلان، وده يستاهل الدراسة، لكنه مش دليل إن الإعلان بيبيع. و«تقييم المحتوى» رأي في جودة الإعلان نفسه (الخطاف والعرض والوضوح).</div>
{facts_html}
{f"<section class='box'><h3>الملخص</h3><p>{_e(summary.get('overview'))}</p><p>{_e(summary.get('strategy'))}</p></section>" if summary.get('overview') else ""}
<div class="grid2">{section("اللي بيشتغل عندهم", "winning_patterns")}{section("أقوى جمل افتتاحية", "top_hooks")}
{section("العروض والأسعار", "offers")}{section("نقط ضعف وفرص ليك", "gaps")}</div>
{section("توصيات عملية", "recommendations")}
{section("أفكار إعلانات جاهزة", "ad_ideas")}
{learn}
<h2>إعلانات تستحق الدراسة</h2>{"".join(card(i) for i in best)}
<h2>كل الإعلانات ({len(items)})</h2>{"".join(card(i) for i in ranked if i not in best)}
<footer>اتعمل بـ سلسبيل داونلودر • {_e(model)}</footer>
</div></body></html>"""
