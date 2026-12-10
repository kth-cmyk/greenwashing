# -*- coding: utf-8 -*-
"""입력 추출·URL 읽기 단위 테스트. 외부 인터넷을 쓰지 않는다."""

import io
import os
import sys
import threading
import time
import unittest
import unittest.mock
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import engine
import input_readers
import ocr_runner
import web_fetch

import api


HTML = """<!doctype html><html><head><title>테스트 카탈로그</title></head>
<body><nav>메뉴</nav>
<h1>친환경 페인트</h1>
<p>VOCs와 폼알데하이드를 줄였습니다.</p>
<table><tr><th>항목</th><th>결과</th></tr>
<tr><td>VOCs</td><td>10.8 g/L</td></tr></table>
<a href="/next">다음 페이지</a>
<script>var x = 1;</script></body></html>"""


class HtmlTest(unittest.TestCase):
    def test_extract_text_and_table(self):
        info = input_readers.extract_html_bytes(HTML.encode("utf-8"))
        self.assertEqual(info["method"], "html")
        self.assertIn("친환경 페인트", info["text"])
        self.assertIn("VOCs", info["text"])
        self.assertIn("10.8 g/L", info["text"])
        self.assertIn("항목 | 결과", info["text"])
        self.assertNotIn("메뉴", info["text"])
        self.assertEqual(info["title"], "테스트 카탈로그")

    def test_euc_kr(self):
        raw = HTML.encode("euc-kr")
        info = input_readers.extract_html_bytes(raw)
        self.assertIn("친환경", info["text"])


class OfficeTest(unittest.TestCase):
    def test_docx(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as book:
            book.writestr(
                "word/document.xml",
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                "<w:body><w:p><w:r><w:t>재활용 원료 30%</w:t></w:r></w:p>"
                "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>VOCs</w:t></w:r></w:p></w:tc>"
                "<w:tc><w:p><w:r><w:t>불검출</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
                "</w:body></w:document>")
        info = input_readers.extract_docx_bytes(buffer.getvalue())
        self.assertIn("재활용 원료 30%", info["text"])
        self.assertIn("VOCs | 불검출", info["text"])

    def test_pdf_page_limit_blocks_text_over_60(self):
        import pymupdf

        doc = pymupdf.open()
        for index in range(61):
            page = doc.new_page()
            page.insert_text((72, 72), "VOC low emission page {}".format(index + 1))
        raw = doc.tobytes()
        doc.close()
        with self.assertRaises(input_readers.InputError) as ctx:
            input_readers.extract_pdf_bytes(raw)
        self.assertEqual(ctx.exception.code, "pdf_too_many_pages")
        self.assertIn("60", ctx.exception.message)

    def test_pdf_page_limit_allows_60_text_pages(self):
        import pymupdf

        doc = pymupdf.open()
        for index in range(60):
            page = doc.new_page()
            page.insert_text((72, 72), "VOC low emission page {}".format(index + 1))
        raw = doc.tobytes()
        doc.close()
        engine.check_pdf_limits(raw)  # 예외가 없어야 한다

    def test_scan_page_limit_blocks_over_6(self):
        import pymupdf

        doc = pymupdf.open()
        for _ in range(7):
            doc.new_page()
        raw = doc.tobytes()
        doc.close()
        with self.assertRaises(input_readers.InputError) as ctx:
            input_readers.extract_pdf_bytes(raw)
        self.assertEqual(ctx.exception.code, "scan_pdf_too_many_pages")
        self.assertIn("6", ctx.exception.message)

    def test_scan_page_limit_allows_6(self):
        import pymupdf

        doc = pymupdf.open()
        for _ in range(6):
            doc.new_page()
        raw = doc.tobytes()
        doc.close()
        engine.check_pdf_limits(raw)  # 예외가 없어야 한다

    def test_pdf_size_limit_blocks_over_50mb(self):
        raw = b"%PDF-1.4\n" + b"0" * (engine.MAX_PDF_BYTES + 1)
        with self.assertRaises(engine.PdfLimitError) as ctx:
            engine.check_pdf_limits(raw)
        self.assertEqual(ctx.exception.code, "pdf_too_large")
        self.assertIn("50MB", ctx.exception.message)

    def test_scan_size_limit_code(self):
        error = engine.pdf_size_error(False, engine.MAX_SCAN_BYTES + 1)
        self.assertEqual(error.code, "scan_pdf_too_large")
        self.assertIn("30MB", error.message)

    def test_ocr_workers_env(self):
        with unittest.mock.patch.dict(os.environ, {"GREENWASH_OCR_WORKERS": "3"}):
            self.assertEqual(engine.ocr_workers(), 3)
        with unittest.mock.patch.dict(os.environ, {"GREENWASH_OCR_WORKERS": "99"}):
            self.assertEqual(engine.ocr_workers(), 4)
        with unittest.mock.patch.dict(os.environ, {"GREENWASH_OCR_WORKERS": "bad"}):
            self.assertEqual(engine.ocr_workers(), 2)

    def test_ocr_parallel_preserves_page_order(self):
        import pymupdf
        from PIL import Image

        doc = pymupdf.open()
        widths = [595, 610, 625]
        for width in widths:
            doc.new_page(width=width, height=842)
        raw = doc.tobytes()
        doc.close()

        def fake_run(image_bytes, tessdata_dir=None, poll_seconds=0.15, job_id=None):
            with Image.open(io.BytesIO(image_bytes)) as img:
                width = img.width
            # 앞 페이지가 늦게 끝나도록 해 완료 순서와 입력 순서를 다르게 한다.
            time.sleep(max(0.0, (1700 - width) / 1000.0))
            return "W{}".format(width)

        with unittest.mock.patch.dict(os.environ, {"GREENWASH_OCR_WORKERS": "3"}), \
                unittest.mock.patch.object(ocr_runner, "run", fake_run):
            text = engine._ocr_pdf_bytes(raw, 3, 3, 72)
        lines = text.split("\n")
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].endswith("W1653") or lines[0].startswith("W"))
        widths_px = [int(line[1:]) for line in lines]
        self.assertEqual(widths_px, sorted(widths_px))

    def test_image_ocr(self):
        from PIL import Image, ImageDraw

        img = Image.new("RGB", (600, 160), "white")
        draw = ImageDraw.Draw(img)
        draw.text((20, 40), "VOC 10.8 g/L", fill="black")
        buffer = io.BytesIO()
        img.save(buffer, format="PNG")
        info = input_readers.extract_image_bytes(buffer.getvalue())
        self.assertEqual(info["method"], "image_ocr")
        self.assertGreater(info["chars"], 0)

    def test_xlsx(self):
        from openpyxl import Workbook

        book = Workbook()
        sheet = book.active
        sheet.title = "제품"
        sheet.append(["제품명", "인증"])
        sheet.append(["친환경 패널", "HB마크"])
        buffer = io.BytesIO()
        book.save(buffer)
        info = input_readers.extract_xlsx_bytes(buffer.getvalue())
        self.assertIn("[시트] 제품", info["text"])
        self.assertIn("친환경 패널 | HB마크", info["text"])


class UrlTest(unittest.TestCase):
    def test_private_blocked(self):
        with self.assertRaises(web_fetch.WebFetchError) as ctx:
            web_fetch.validate_url("http://127.0.0.1/test")
        self.assertEqual(ctx.exception.code, "url_blocked")

    def test_file_scheme_blocked(self):
        with self.assertRaises(web_fetch.WebFetchError) as ctx:
            web_fetch.validate_url("file:///etc/passwd")
        self.assertEqual(ctx.exception.code, "url_invalid")

    def test_public_allowed(self):
        web_fetch.validate_url("http://www.geosanwood.com/interior.asp?location=002")

    def test_fetch_single_page(self):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                if self.path == "/robots.txt":
                    self.send_response(404)
                    self.end_headers()
                    return
                if self.path == "/next":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"<html><body>next</body></html>")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(HTML.encode("utf-8"))

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = "http://127.0.0.1:{}/catalog".format(server.server_port)
            result = web_fetch.fetch_url(url, allow_private=True)
            self.assertIn("친환경 페인트", result["text"])
            self.assertIn("10.8 g/L", result["text"])
            self.assertEqual(result["method"], "html")
            self.assertNotIn("/next", requests)
            self.assertEqual(len([p for p in requests if p != "/robots.txt"]), 1)
        finally:
            server.shutdown()
            server.server_close()

    def test_fetch_pdf_url(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "0_SUPRO FLEX.pdf")
        if not os.path.isfile(path):
            self.skipTest("PDF sample missing")
        with open(path, "rb") as handle:
            pdf = handle.read()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/robots.txt":
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.end_headers()
                self.wfile.write(pdf)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = "http://127.0.0.1:{}/catalog.pdf".format(server.server_port)
            result = web_fetch.fetch_url(url, allow_private=True)
            self.assertIn(result["method"], ("text", "ocr"))
            self.assertGreater(result["chars"], 0)
            self.assertTrue(result["sources"][0]["url"].endswith("/catalog.pdf"))
        finally:
            server.shutdown()
            server.server_close()

    def test_robots_block(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/robots.txt":
                    body = b"User-agent: *\nDisallow: /private\n"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(HTML.encode("utf-8"))

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = "http://127.0.0.1:{}/private".format(server.server_port)
            with self.assertRaises(web_fetch.WebFetchError) as ctx:
                web_fetch.fetch_url(url, allow_private=True)
            self.assertEqual(ctx.exception.code, "url_blocked")
        finally:
            server.shutdown()
            server.server_close()

    def test_js_only_page(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/robots.txt":
                    self.send_response(404)
                    self.end_headers()
                    return
                body = b"<html><body><script>document.write('hello')</script></body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = "http://127.0.0.1:{}/app".format(server.server_port)
            with self.assertRaises(web_fetch.WebFetchError) as ctx:
                web_fetch.fetch_url(url, allow_private=True)
            self.assertEqual(ctx.exception.code, "url_js_required")
        finally:
            server.shutdown()
            server.server_close()


DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "greenwashing.db")


class ApiInputTest(unittest.TestCase):
    def setUp(self):
        self.client = api.app.test_client()

    @unittest.skipUnless(os.path.exists(DB_PATH), "greenwashing.db 없음 (업로드 검증 테스트는 DB 필요)")
    def test_html_upload(self):
        result = self.client.post(
            "/api/verify",
            data={"file": (io.BytesIO(HTML.encode("utf-8")), "catalog.html")},
            content_type="multipart/form-data")
        self.assertEqual(result.status_code, 200)
        body = result.get_json()
        self.assertIn("claims", body)
        self.assertRegex(body.get("as_of", ""), r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual(body.get("extract", {}).get("method"), "html")

    def test_unsupported_upload(self):
        result = self.client.post(
            "/api/verify",
            data={"file": (io.BytesIO(b"MZ..."), "program.exe")},
            content_type="multipart/form-data")
        self.assertEqual(result.status_code, 400)
        self.assertEqual(result.get_json().get("code"), "unsupported_type")

    @unittest.skipUnless(os.path.exists(DB_PATH), "greenwashing.db 없음 (업로드 검증 테스트는 DB 필요)")
    def test_docx_upload(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as book:
            book.writestr(
                "word/document.xml",
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                "<w:body><w:p><w:r><w:t>VOCs 저감 친환경 제품</w:t></w:r></w:p>"
                "</w:body></w:document>")
        result = self.client.post(
            "/api/verify",
            data={"file": (io.BytesIO(buffer.getvalue()), "catalog.docx")},
            content_type="multipart/form-data")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.get_json().get("extract", {}).get("method"), "docx")

    @unittest.skipUnless(os.path.exists(DB_PATH), "greenwashing.db 없음 (업로드 검증 테스트는 DB 필요)")
    def test_xlsx_upload(self):
        from openpyxl import Workbook

        book = Workbook()
        book.active.append(["제품", "인증"])
        book.active.append(["친환경 패널", "HB마크"])
        buffer = io.BytesIO()
        book.save(buffer)
        result = self.client.post(
            "/api/verify",
            data={"file": (io.BytesIO(buffer.getvalue()), "catalog.xlsx")},
            content_type="multipart/form-data")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.get_json().get("extract", {}).get("method"), "xlsx")

    def test_fetch_url_private_blocked(self):
        result = self.client.post("/api/fetch-url", json={"url": "http://127.0.0.1/"})
        self.assertEqual(result.status_code, 400)
        self.assertEqual(result.get_json().get("code"), "url_blocked")

    def test_fetch_url_missing(self):
        result = self.client.post("/api/fetch-url", json={})
        self.assertEqual(result.status_code, 400)
        self.assertEqual(result.get_json().get("code"), "url_invalid")

    @unittest.skipUnless(os.path.exists(DB_PATH), "greenwashing.db 없음 (업로드 검증 테스트는 DB 필요)")
    def test_pdf_upload(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "0_SUPRO FLEX.pdf")
        if not os.path.isfile(path):
            self.skipTest("PDF sample missing")
        with open(path, "rb") as handle:
            result = self.client.post(
                "/api/verify",
                data={"file": (io.BytesIO(handle.read()), "0_SUPRO FLEX.pdf")},
                content_type="multipart/form-data")
        self.assertEqual(result.status_code, 200)
        body = result.get_json()
        self.assertIn("claims", body)
        self.assertEqual(body.get("extract", {}).get("method"), "text")


if __name__ == "__main__":
    unittest.main()
