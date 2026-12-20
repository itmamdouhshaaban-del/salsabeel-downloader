import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("APPDATA", "/tmp/sdl_appdata")

import adlibrary, direct, transcribe, utils, version  # noqa: E402

PAYLOAD = bytes(range(256)) * 20000  # ~5 MB


class RangeHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/page"):
            body = b"<html>hi</html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        rng = self.headers.get("Range")
        data = PAYLOAD
        if rng:
            m = re.match(r"bytes=(\d+)-(\d*)", rng)
            s, e = int(m.group(1)), int(m.group(2) or len(data) - 1)
            chunk = data[s:e + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {s}-{e}/{len(data)}")
        else:
            chunk = data
            self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''%D9%85%D9%84%D9%81.bin")
        self.send_header("Content-Length", str(len(chunk)))
        self.end_headers()
        self.wfile.write(chunk)


@pytest.fixture(scope="module")
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_extract_and_classify():
    text = """شوف ده https://www.facebook.com/ads/library/?id=123، وده
    https://youtu.be/abc https://youtu.be/abc
    https://vm.tiktok.com/xyz/ و https://example.com/file.zip."""
    urls = utils.extract_urls(text)
    assert urls == ["https://www.facebook.com/ads/library/?id=123", "https://youtu.be/abc",
                    "https://vm.tiktok.com/xyz/", "https://example.com/file.zip"]
    assert [utils.classify_url(u) for u in urls] == ["adlibrary", "media", "media", "direct"]
    assert utils.classify_url("https://m.facebook.com/watch/?v=1") == "media"


def test_sanitize():
    assert utils.sanitize_filename('فلاتر: "أسيوط"/ميه?') == "فلاتر أسيوط ميه"
    assert utils.sanitize_filename("CON") == "_CON"
    assert utils.sanitize_filename("...") == "بدون اسم"


def test_versions():
    assert version.is_newer("v1.0.12", "1.0.9")
    assert not version.is_newer("v1.0.9", "1.0.9")
    assert not version.is_newer("v9.9.9", "dev")


def test_direct_segmented(server, tmp_path):
    d = direct.DirectDownloader(server + "/f", tmp_path, segments=6)
    out = d.run()
    assert out.name == "ملف.bin"
    assert out.read_bytes() == PAYLOAD
    assert not any(p.name.endswith(".parts") for p in tmp_path.iterdir())


def test_direct_resume(server, tmp_path):
    parts = tmp_path / ".ملف.bin.parts"
    parts.mkdir()
    (parts / "0.part").write_bytes(PAYLOAD[:1000])  # pretend part 0 was half done
    out = direct.DirectDownloader(server + "/f", tmp_path, segments=4).run()
    assert out.read_bytes() == PAYLOAD


def test_direct_html_is_not_file(server, tmp_path):
    with pytest.raises(direct.NotAFile):
        direct.DirectDownloader(server + "/page", tmp_path).run()


GRAPHQL = 'for (;;);' + json.dumps({"data": {"ad_library_main": {"search_results_connection": {"edges": [
    {"node": {"collated_results": [
        {"ad_archive_id": "111", "page_id": "9", "page_name": "فلاتر مياه اسيوط", "is_active": True,
         "start_date": 1765000000, "end_date": 1766000000, "publisher_platform": ["FACEBOOK", "INSTAGRAM"],
         "snapshot": {"body": {"text": "فلتر 7 مراحل بالتقسيط"}, "title": "عرض الشتا",
                      "cta_text": "Send message", "link_url": "https://wa.me/1",
                      "videos": [{"video_hd_url": "http://x/v.mp4", "video_preview_image_url": "http://x/p.jpg"}],
                      "images": [], "cards": []}},
    ]}},
    {"node": {"collated_results": [
        {"ad_archive_id": "222", "page_name": "فلاتر مياه اسيوط", "is_active": False, "start_date": 1760000000,
         "snapshot": {"body": {"text": "{{product.brand}}"}, "cards": [
             {"title": "كوجين", "body": "خصم 20%", "original_image_url": "http://x/a.jpg"},
             {"title": "فلوكستك", "body": "قسط 300", "original_image_url": "http://x/b.jpg"}]}},
    ]}},
]}}}}) + "\n" + json.dumps({"extensions": {}})


def test_adlibrary_parse():
    found = {}
    for blob in adlibrary.json_blobs_from_text(GRAPHQL):
        found.update(adlibrary.find_ads(blob))
    assert set(found) == {"111", "222"}
    a = adlibrary.normalize(found["111"])
    assert a.page_name == "فلاتر مياه اسيوط" and a.videos == ["http://x/v.mp4"] and not a.images
    assert a.body == "فلتر 7 مراحل بالتقسيط" and a.platforms == ["Facebook", "Instagram"]
    b = adlibrary.normalize(found["222"])
    assert b.images == ["http://x/a.jpg", "http://x/b.jpg"]
    assert "كوجين — خصم 20%" in b.body
    html = f'<html><script type="application/json" data-x>{json.dumps({"r": found["111"]})}</script></html>'
    got = {}
    for blob in adlibrary.json_blobs_from_text(html):
        got.update(adlibrary.find_ads(blob))
    assert "111" in got
    assert adlibrary.target_ad_id("https://www.facebook.com/ads/library/?id=555") == "555"


def test_adlibrary_save(tmp_path, monkeypatch):
    found = {}
    for blob in adlibrary.json_blobs_from_text(GRAPHQL):
        found.update(adlibrary.find_ads(blob))
    ads = [adlibrary.normalize(r) for r in found.values()]

    def fake_download(client, url, dest, cancel=None):
        dest.write_bytes(b"x")
        return dest
    monkeypatch.setattr(adlibrary, "_download", fake_download)
    seen = []
    pages = adlibrary.save_ads(ads, tmp_path, on_video=seen.append)
    page = tmp_path / "Ad Library" / "فلاتر مياه اسيوط"
    assert pages == [page]
    folders = sorted(p.name for p in page.iterdir() if p.is_dir())
    assert len(folders) == 2 and folders[0].endswith("- 222")
    first = page / [f for f in folders if f.endswith("111")][0]
    assert (first / "فيديو 1.mp4").exists() and (first / "نص الإعلان.txt").exists()
    assert len(seen) == 1
    from openpyxl import load_workbook
    ws = load_workbook(page / "الإعلانات.xlsx").active
    assert ws.max_row == 3 and ws["A1"].value == "Ad ID"
    # running again upserts, not duplicates
    adlibrary.save_ads(ads, tmp_path)
    assert load_workbook(page / "الإعلانات.xlsx").active.max_row == 3


def test_transcribe_pipeline(tmp_path, monkeypatch):
    video = tmp_path / "اعلان.mp4"
    subprocess.run([utils.ffmpeg_exe(), "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                    "-f", "lavfi", "-i", "color=c=blue:s=160x120:d=3", "-shortest",
                    "-c:v", "libx264", "-c:a", "aac", str(video)], capture_output=True, check=True)

    def fake_request(client, key, model, chunk, cancel=None):
        assert chunk.stat().st_size > 0
        return {"text": "أهلاً بيكم", "segments": [{"start": 0, "end": 1.5, "text": " أهلاً"},
                                                   {"start": 1.5, "end": 3.0, "text": " بيكم"}]}
    monkeypatch.setattr(transcribe, "_request", fake_request)
    txt, srt = transcribe.transcribe(video, "gsk_test")
    assert txt.read_text(encoding="utf-8-sig") == "أهلاً\nبيكم"
    assert "00:00:01,500 --> 00:00:03,000" in srt.read_text(encoding="utf-8-sig")
    with pytest.raises(RuntimeError):
        transcribe.transcribe(video, "")


# ------------------------------------------------------------------ AI analysis
import analyze  # noqa: E402
from config import Settings  # noqa: E402


class FakeLLM(BaseHTTPRequestHandler):
    calls = []
    fail_first = True
    with_profile = False

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeLLM.calls.append(body)
        if FakeLLM.fail_first:
            FakeLLM.fail_first = False
            self.send_response(429)
            self.send_header("retry-after", "0")
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"Rate limit reached: tokens per minute"}}')
            return
        user = body["messages"][1]["content"]
        if '{"ads": [' in user:
            ads = json.loads(user.split("الإعلانات:\n", 1)[1])
            out = {"ads": [{"ad_id": a["ad_id"], "hook": f"خطاف {a['ad_id']}", "offer": "فلتر 7 مراحل",
                            "price": "قسط 300", "installments": True, "cta": "ابعت رسالة",
                            "angle": "سعر", "audience": "أسر", "strengths": ["واضح"],
                            "weaknesses": ["طويل"], "content_score": 8 if a["ad_id"] == "111" else 5,
                            "verdict": "كويس"} for a in ads]}
        else:
            assert "حقائق محسوبة" in user and ("سلسبيل" in user) == FakeLLM.with_profile
            assert "أولية جداً" in user
            FakeLLM.last_summary_prompt = user
            out = {"overview": "منافس بيركز على التقسيط.", "strategy": "عروض",
                   "opportunities": [{"competitor": "الضمان", "basis": "not_shown", "ours": "إبراز ضمان سنتين"},
                                     {"competitor": "التقسيط", "basis": "shown", "ours": "قسط أوضح"}],
                   "gap": {"competitor_wins": [{"point": "تقسيط واضح", "evidence": "إعلان 111"}],
                           "our_wins": [{"point": "ضمان سنتين", "evidence": "مميزاتنا"}],
                           "untapped": ["فيديو تجربة TDS"],
                           "test": {"idea": "إعلان الضمان", "why": "مش ظاهر عندهم", "audience": "أسر",
                                    "how": "إعلانين بنفس الميزانية", "metric": "تكلفة الرسالة"}},
                   "our_ads": [{"angle": f"زاوية {k}", "product": "فلتر 7 مراحل", "price": "4500",
                                "hook": f"خطاف {k}", "body": "نص", "cta": "كلمنا", "based_on": "الضمان"}
                               for k in range(3)],
                   "winning_patterns": ["تقسيط"], "top_hooks": ["خطاف 111"], "offers": ["قسط 300"],
                   "gaps": ["مفيش ضمان"], "recommendations": ["ركّز على الضمان"],
                   "ad_ideas": ["فكرة"], "best_ads": ["111"]}
        data = json.dumps({"choices": [{"message": {"content": json.dumps(out, ensure_ascii=False)}}]})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data.encode())


def test_analyze_page(tmp_path, monkeypatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeLLM)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    found = {}
    for blob in adlibrary.json_blobs_from_text(GRAPHQL):
        found.update(adlibrary.find_ads(blob))
    ads = [adlibrary.normalize(r) for r in found.values()]
    monkeypatch.setattr(adlibrary, "_download", lambda c, u, d, cancel=None: d.write_bytes(b"x") or d)
    adlibrary.save_ads(ads, tmp_path)
    page = tmp_path / "Ad Library" / "فلاتر مياه اسيوط"
    # simulate an old download (no ad.json) to test the text-file fallback
    old = next(p for p in page.iterdir() if p.name.endswith("222"))
    (old / "ad.json").unlink()

    s = Settings(groq_api_key="gsk_x", llm_base_url=f"http://127.0.0.1:{srv.server_port}", llm_batch=8)
    monkeypatch.setattr(analyze.time, "sleep", lambda x: None)
    assert analyze.find_page_dirs(tmp_path) == [page]
    report = analyze.analyze_page(page, s, transcribe_videos=False)
    srv.shutdown()

    html_text = report.read_text(encoding="utf-8")
    assert "منافس بيركز على التقسيط" in html_text and "خطاف 111" in html_text
    from urllib.parse import quote
    assert quote("فيديو 1.mp4") in html_text
    assert (old / "analysis.json").exists() and (old / "تحليل الإعلان.txt").exists()
    from openpyxl import load_workbook
    wb = load_workbook(page / "الإعلانات.xlsx")
    assert wb.sheetnames[0] == "التحليل" and "Ads" in wb.sheetnames
    assert wb["التحليل"]["A2"].value == "111"      # highest score first
    assert len(FakeLLM.calls) == 3                 # 1 rate-limited + 1 batch + 1 summary
    # re-run uses cache: only the summary is requested again
    srv2 = ThreadingHTTPServer(("127.0.0.1", 0), FakeLLM)
    threading.Thread(target=srv2.serve_forever, daemon=True).start()
    s.llm_base_url = f"http://127.0.0.1:{srv2.server_port}"
    FakeLLM.calls.clear()
    analyze.analyze_page(page, s, transcribe_videos=False)
    srv2.shutdown()
    assert len(FakeLLM.calls) == 1


def test_profile_section_and_guard(tmp_path, monkeypatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeLLM)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    FakeLLM.fail_first, FakeLLM.with_profile = False, True
    found = {}
    for blob in adlibrary.json_blobs_from_text(GRAPHQL):
        found.update(adlibrary.find_ads(blob))
    ads = [adlibrary.normalize(r) for r in found.values()]
    monkeypatch.setattr(adlibrary, "_download", lambda c, u, d, cancel=None: d.write_bytes(b"x") or d)
    adlibrary.save_ads(ads, tmp_path)
    page = tmp_path / "Ad Library" / "فلاتر مياه اسيوط"
    hist_dir = tmp_path / "appdata"
    hist_dir.mkdir()
    monkeypatch.setattr(analyze, "app_data_dir", lambda: hist_dir)
    s = Settings(groq_api_key="gsk_x", llm_base_url=f"http://127.0.0.1:{srv.server_port}",
                 business_name="سلسبيل", business_strengths="ضمان سنتين",
                 business_products="فلتر 7 مراحل — 4500 كاش")
    html_text = analyze.analyze_page(page, s, transcribe_videos=False).read_text(encoding="utf-8")
    srv.shutdown()
    assert "ماذا نتعلم من المنافس لصالح سلسبيل" in html_text and "إبراز ضمان سنتين" in html_text
    assert "مؤشر الفجوة التنافسية" in html_text and "مش ظاهر في إعلاناته" in html_text
    assert "درجة الثقة: أولية جداً" in html_text and html_text.count("class=\"ourad\"") == 3
    assert "4500" in html_text
    # second run must tell the AI which messages were already used
    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeLLM)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    FakeLLM.with_profile = True
    s.llm_base_url = f"http://127.0.0.1:{srv.server_port}"
    html2 = analyze.analyze_page(page, s, transcribe_videos=False).read_text(encoding="utf-8")
    srv.shutdown()
    assert "خطاف 2" in FakeLLM.last_summary_prompt
    # the model repeated the same hooks → code drops them and says why
    assert html2.count("class=\"ourad\"") == 0 and "اتقترح قبل كده" in html2
    FakeLLM.with_profile = False
    assert "المحتوى 8/10" in html_text and "مش دليل" in html_text

    # guard: no claims about videos when the page has none
    stats = {"videos": 0, "images": 3}
    g = analyze._guard_summary({"overview": "بيعتمد على التقسيط. إعلانات الفيديو بتعيش أطول.",
                                "winning_patterns": ["فيديو قصير", "قسط واضح"]}, stats)
    assert g["overview"] == "بيعتمد على التقسيط." and g["winning_patterns"] == ["قسط واضح"]


def test_legacy_text_parse():
    ad = adlibrary.AdRecord(ad_id="9", page_name="X", is_active=True, start_date="2026-12-01",
                            platforms=["Facebook"], title="عنوان", body="سطر1\n\nسطر2", cta="Call")
    import tempfile
    d = Path(tempfile.mkdtemp())
    adlibrary.write_ad_text(d, ad)
    back = adlibrary._parse_ad_text((d / "نص الإعلان.txt").read_text(encoding="utf-8-sig"))
    assert (back.ad_id, back.page_name, back.is_active, back.start_date, back.title, back.body, back.cta) == \
        ("9", "X", True, "2026-12-01", "عنوان", "سطر1\n\nسطر2", "Call")


def test_validate_our_ads():
    catalog = "فلتر 7 مراحل — 4,500 كاش أو مقدم 500 وقسط 350\nشمعات غيار - 150"
    ads = [
        {"angle": "الضمان", "product": "فلتر ٧ مراحل", "price": "مقدم 500 وقسط 350",
         "hook": "فلتر بضمان سنتين", "body": "بـ 4500 كاش أو 3999 عرض. كلمنا 01012345678", "cta": "كلمنا"},
        {"angle": "الضمان", "product": "فلتر 7 مراحل", "price": "", "hook": "فلتر بضمان سنتين!",
         "body": "نسخة مكررة", "cta": "x"},                                   # duplicate of #1
        {"angle": "السعر", "product": "فلتر 10 مراحل", "price": "6000", "hook": "أرخص فلتر",
         "body": "نص", "cta": "x"},                                           # not in catalog
        {"angle": "قديم", "product": "شمعات غيار", "price": "150", "hook": "غيّر الشمعات كل ٦ شهور",
         "body": "نص", "cta": "x"},                                           # used before
        {"angle": "الصيانة", "product": "شمعات", "price": "٢٠٠", "hook": "صيانة دورية",
         "body": "الشمعة بـ 150", "cta": "x"},                                # wrong price
    ]
    history = [{"angle": "قديم", "hook": "غير الشمعات كل 6 شهور"}]
    clean, notes = analyze.validate_our_ads(ads, catalog, history)
    hooks = [a["hook"] for a in clean]
    assert hooks == ["فلتر بضمان سنتين", "أرخص فلتر", "صيانة دورية"]
    first, third, fifth = clean
    assert first["price"] == "مقدم 500 وقسط 350" and first["product"] == "فلتر 7 مراحل"
    assert "4500" in first["body"] and "3999" not in first["body"] and "[راجع السعر]" in first["body"]
    assert "01012345678" in first["body"]                                   # phone untouched
    assert third["product"] == "" and third["price"] == ""
    assert fifth["price"] == "" and fifth["product"] == "شمعات غيار" and "150" in fifth["body"]
    assert len(notes) >= 5
    # no catalog → every price removed
    clean, notes = analyze.validate_our_ads([ads[0]], "", [])
    assert clean[0]["price"] == "" and "4500" not in clean[0]["body"]


def test_history_dedupe_and_partial_confidence(tmp_path, monkeypatch):
    monkeypatch.setattr(analyze, "app_data_dir", lambda: tmp_path)
    analyze._save_history([{"angle": "a", "hook": "فلتر بضمان سنتين"}])
    analyze._save_history([{"angle": "a", "hook": "فلتر بضمان سنتين!"}, {"angle": "b", "hook": "جديد"}])
    assert [h["hook"] for h in analyze._load_history()] == ["فلتر بضمان سنتين", "جديد"]
    assert analyze._similar("فلتر بضمان سنتين مكتوب", "فلتر بضمان سنتين مكتوب… مش كلام وخلاص")
    assert not analyze._similar("خطاف 0", "خطاف 1")
    assert not analyze._similar("مقدم 500 جنيه بس", "يعني إيه 7 مراحل")

    items = []
    for k in range(50):
        f = tmp_path / f"ad{k}"
        f.mkdir()
        it = analyze.PageAd(f, adlibrary.AdRecord(ad_id=str(k), page_name="P", start_date="2026-01-01"))
        if k < 8:
            it.analysis = {"content_score": 6, "hook": "h"}
        items.append(it)
    html_text = analyze.build_report("P", items, {}, analyze.page_stats(items), "m")
    assert "درجة الثقة: أولية جداً" in html_text and "اتحلل 8 من 50" in html_text
