import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("APPDATA", "/tmp/sdl_appdata")

from app import adlibrary, direct, transcribe, utils, version  # noqa: E402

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
