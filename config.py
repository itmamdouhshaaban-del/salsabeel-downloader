import json
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from version import APP_NAME


def app_data_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / ".config")
    d = Path(base) / APP_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


SETTINGS_FILE = app_data_dir() / "settings.json"


@dataclass
class Settings:
    download_dir: str = str(Path.home() / "Downloads" / "Salsabeel Downloader")
    groq_api_key: str = ""
    groq_model: str = "whisper-large-v3"      # الأدق في العربي
    max_parallel: int = 3                      # عدد التحميلات في نفس الوقت
    segments: int = 8                          # عدد الأجزاء للملف الواحد (زي IDM)
    video_quality: str = "best"                # best / 1080 / 720 / audio
    auto_transcribe: bool = False
    watch_clipboard: bool = True
    ad_max_ads: int = 300
    ad_show_browser: bool = False
    check_updates: bool = True
    # AI analysis (any OpenAI-compatible API; Groq by default, same key)
    auto_analyze: bool = False
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_api_key: str = ""                      # فاضي = نفس مفتاح Groq
    llm_model: str = "openai/gpt-oss-120b"
    llm_batch: int = 8                         # إعلانات في كل طلب (يوفّر حدود المجاني)
    business_name: str = ""                    # اسم نشاطك (للمقارنة بالمنافسين)
    business_strengths: str = ""               # مميزاتك الحقيقية، سطر لكل ميزة
    business_products: str = ""                # منتجاتك وأسعارك، سطر لكل منتج
    business_segment: str = ""                 # شريحة عملائك

    @classmethod
    def load(cls) -> "Settings":
        s = cls()
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            names = {f.name for f in fields(cls)}
            for k, v in data.items():
                if k in names:
                    setattr(s, k, v)
        except Exception:
            pass
        return s

    def save(self) -> None:
        SETTINGS_FILE.write_text(
            json.dumps(asdict(self), ensure_ascii=False, indent=2), encoding="utf-8"
        )
