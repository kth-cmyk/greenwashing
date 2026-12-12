# -*- coding: utf-8 -*-
import io
import os
import sys
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pymupdf

import web_fetch


def make_pdf_bytes(text="Eco Catalog Sample"):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


def make_zip_bytes():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("catalog.pdf", make_pdf_bytes())
    return buf.getvalue()


PAGE_URL = "https://example.com/e-catalog/"
ZIP_URL = "https://example.com/files/catalog.zip"
HTML = (
    "<html><head><title>e-catalog</title></head><body>"
    "<h1>e-catalog</h1><p>intro only</p>"
    '<a class="btn" href="/files/catalog.zip" download>다운로드</a>'
    '<a href="https://other.example.net/x.pdf">external</a>'
    "</body></html>"
).encode("utf-8")


class TestWebFetchCatalog(unittest.TestCase):
    def test_download_candidates_same_host_only(self):
        found = web_fetch._download_candidates(
            HTML.decode("utf-8"), PAGE_URL)
        self.assertEqual(found, [ZIP_URL])

    def test_extract_zip_pdfs(self):
        info = web_fetch._extract_zip_pdfs(make_zip_bytes())
        self.assertIn("Eco Catalog Sample", info["text"])
        self.assertEqual(info["method"], "zip-pdf")

    def test_fetch_url_follows_catalog_zip(self):
        zip_bytes = make_zip_bytes()
        with mock.patch.object(web_fetch, "_check_robots", return_value=[]), \
                mock.patch.object(web_fetch, "_open_url", side_effect=[
                    (HTML, PAGE_URL, "text/html"),
                    (zip_bytes, ZIP_URL, "application/zip"),
                ]):
            result = web_fetch.fetch_url(PAGE_URL, allow_private=True)
        self.assertIn("Eco Catalog Sample", result["text"])
        self.assertTrue(result["method"].startswith("html+"))
        self.assertEqual(len(result["sources"]), 2)
        self.assertEqual(result["sources"][1]["url"], ZIP_URL)

    def test_fetch_url_direct_zip(self):
        zip_bytes = make_zip_bytes()
        with mock.patch.object(web_fetch, "_check_robots", return_value=[]), \
                mock.patch.object(web_fetch, "_open_url", return_value=(
                    zip_bytes, ZIP_URL, "application/zip")):
            result = web_fetch.fetch_url(ZIP_URL, allow_private=True)
        self.assertIn("Eco Catalog Sample", result["text"])
        self.assertEqual(result["method"], "zip-pdf")


VIEWER_HTML = (
    "<html><head><title>viewer</title></head><body><p>intro</p>"
    '<div class="bp-book" data-pages="[&quot;https://example.com/p1.jpg&quot;,'
    "&quot;https://example.com/p2.jpg&quot;,&quot;https://other.net/p3.jpg&quot;]\">"
    "</div></body></html>"
).encode("utf-8")


class TestWebFetchViewer(unittest.TestCase):
    def test_viewer_image_urls(self):
        found = web_fetch._viewer_image_urls(
            VIEWER_HTML.decode("utf-8"), PAGE_URL)
        self.assertEqual(found, ["https://example.com/p1.jpg",
                                 "https://example.com/p2.jpg"])

    def test_fetch_url_viewer_ocr_fallback(self):
        def fake_extract(raw, filename="", content_type="", allow_ocr=True):
            return {"text": "OCR 본문 " + filename, "warnings": []}

        with mock.patch.object(web_fetch, "_check_robots", return_value=[]), \
                mock.patch.object(web_fetch, "_robots_lines", return_value=([], "")), \
                mock.patch.object(web_fetch, "_open_url", side_effect=[
                    (VIEWER_HTML, PAGE_URL, "text/html"),
                    (b"\xff\xd8fakejpeg1", "https://example.com/p1.jpg", "image/jpeg"),
                    (b"\xff\xd8fakejpeg2", "https://example.com/p2.jpg", "image/jpeg"),
                ]), \
                mock.patch.object(web_fetch.input_readers, "extract_any",
                                  side_effect=fake_extract):
            result = web_fetch.fetch_url(PAGE_URL, allow_private=True)
        self.assertIn("OCR 본문 p1.jpg", result["text"])
        self.assertIn("OCR 본문 p2.jpg", result["text"])
        self.assertTrue(result["method"].startswith("html+viewer-images-ocr"))
        self.assertEqual(result["sources"][1]["bytes"], 22)


    def test_viewer_time_budget_warning_and_cap(self):
        imgs = "".join(
            "&quot;https://example.com/p%d.jpg&quot;%s" % (i, "," if i < 5 else "")
            for i in range(1, 6))
        html = (
            "<html><head><title>viewer</title></head><body>"
            '<div data-pages="[%s]"></div></body></html>' % imgs
        ).encode("utf-8")

        def fake_extract(raw, filename="", content_type="", allow_ocr=True):
            return {"text": "OCR " + filename, "warnings": []}

        side = [(html, PAGE_URL, "text/html")]
        side += [(b"\xff\xd8img%d" % i, "https://example.com/p%d.jpg" % i, "image/jpeg")
                 for i in range(1, 6)]
        with mock.patch.dict(os.environ, {"GREENWASH_OCR_WORKERS": "1"}), \
                mock.patch.object(web_fetch, "_check_robots", return_value=[]), \
                mock.patch.object(web_fetch, "_robots_lines", return_value=([], "")), \
                mock.patch.object(web_fetch, "_open_url", side_effect=side), \
                mock.patch.object(web_fetch.input_readers, "extract_any",
                                  side_effect=fake_extract):
            result = web_fetch.fetch_url(PAGE_URL, allow_private=True)
        # workers=1이면 예산상 앞 3쪽만 읽는다.
        self.assertIn("OCR p1.jpg", result["text"])
        self.assertIn("OCR p3.jpg", result["text"])
        self.assertNotIn("p4.jpg", result["text"])
        self.assertTrue(result["truncated"])
        self.assertTrue(any("2분" in w for w in result["warnings"]), result["warnings"])


class FetchApiControlTest(unittest.TestCase):
    def setUp(self):
        import api
        self.api = api
        api._FETCH_TIMES.clear()
        self.client = api.app.test_client()

    def tearDown(self):
        self.api._FETCH_TIMES.clear()

    def test_busy_returns_429(self):
        acquired = self.api._FETCH_SEMAPHORE.acquire(blocking=False)
        self.assertTrue(acquired)
        try:
            resp = self.client.post("/api/fetch-url", json={"url": "https://example.com/"})
        finally:
            self.api._FETCH_SEMAPHORE.release()
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp.get_json()["code"], "url_busy")

    def test_rate_limited_after_10_per_minute(self):
        fake = {"url": "https://example.com/", "final_url": "https://example.com/",
                "title": "t", "text": "x", "method": "html",
                "content_type": "text/html", "bytes": 1, "chars": 1,
                "truncated": False, "warnings": [], "sources": [], "fetched_at": ""}
        with mock.patch.object(self.api.web_fetch, "fetch_url", return_value=fake):
            for _ in range(10):
                resp = self.client.post("/api/fetch-url", json={"url": "https://example.com/"})
                self.assertEqual(resp.status_code, 200)
            resp = self.client.post("/api/fetch-url", json={"url": "https://example.com/"})
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp.get_json()["code"], "url_rate_limited")

    def test_cancel_returns_499(self):
        import job_control

        def fake(url):
            job_control.cancel("test-cancel-1")
            job_control.raise_if_cancelled()
            return {}

        with mock.patch.object(self.api.web_fetch, "fetch_url", side_effect=fake):
            resp = self.client.post(
                "/api/fetch-url", json={"url": "https://example.com/"},
                headers={"X-Job-Id": "test-cancel-1"})
        self.assertEqual(resp.status_code, 499)


if __name__ == "__main__":
    unittest.main()
