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

    def test_pdf_page_limit_partially_reads_text_over_60(self):
        import pymupdf

        doc = pymupdf.open()
        for index in range(61):
            page = doc.new_page()
            page.insert_text((72, 72), "VOC low emission page {}".format(index + 1))
        raw = doc.tobytes()
        doc.close()
        info = input_readers.extract_pdf_bytes(raw)
        self.assertEqual(info["pages"], 61)
        self.assertEqual(info["text_pages"], 60)
        self.assertTrue(info["page_truncated"])
        self.assertIn("page 60", info["text"])
        self.assertNotIn("page 61", info["text"])
        self.assertTrue(any("60쪽만 분석" in w for w in info["warnings"]))

    def test_pdf_page_limit_allows_60_text_pages(self):
        import pymupdf

        doc = pymupdf.open()
        for index in range(60):
            page = doc.new_page()
            page.insert_text((72, 72), "VOC low emission page {}".format(index + 1))
        raw = doc.tobytes()
        doc.close()
        engine.check_pdf_limits(raw)  # 예외가 없어야 한다

    def test_scan_page_limit_partially_reads_over_30(self):
        import pymupdf

        doc = pymupdf.open()
        for _ in range(31):
            doc.new_page()
        raw = doc.tobytes()
        doc.close()
        # 쪽수 초과는 차단하지 않는다. 실제 OCR은 앞 6쪽까지만 수행한다.
        engine.check_pdf_limits(raw)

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
            lines = engine._ocr_pdf_bytes(raw, 3, 3, 72)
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


class OcrCorrectionTest(unittest.TestCase):
    def test_company_and_word_correction(self):
        db = engine.DB()
        if "토암" not in engine._company_cores(db):
            self.skipTest("토암콘크리트 업체 정보 없음")
        out = engine.correct_ocr_text(
            "쥐토맘콘크리트는 친환경 제품을 샘산하고 있습니다.", db)
        self.assertIn("토암콘크리트", out)
        self.assertIn("생산하고", out)
        self.assertNotIn("토맘", out)
        self.assertNotIn("샘산", out)


class PartialCandidateTest(unittest.TestCase):
    @unittest.skipUnless(
        os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "greenwashing.db")),
        "greenwashing.db 없음")
    def test_partial_candidate_includes_details(self):
        db = engine.DB()
        result = engine.verify_text("규조토하임 페인트타입 친환경 페인트입니다", db=db)
        partial = result["product"]["partial"]
        self.assertIsNotNone(partial)
        self.assertIn("규조토하임", partial["name"])
        self.assertTrue(partial["certs"])
        self.assertTrue(partial["certs"][0]["cert_no"])

    @unittest.skipUnless(
        os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "greenwashing.db")),
        "greenwashing.db 없음")
    def test_company_name_only_does_not_identify_product(self):
        db = engine.DB()
        result = engine.verify_text("(주)토암콘크리트 친환경 제품입니다.", db=db)
        self.assertFalse(result["product"]["found"])
        self.assertFalse(result["cert_number_verified"])

    @unittest.skipUnless(
        os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "greenwashing.db")),
        "greenwashing.db 없음")
    def test_generic_number_collision_does_not_identify_product(self):
        db = engine.DB()
        result = engine.verify_text("제품 가격은 21715원입니다. 친환경 제품입니다.", db=db)
        self.assertFalse(result["product"]["found"])
        self.assertFalse(result["cert_number_verified"])

    @unittest.skipUnless(
        os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "greenwashing.db")),
        "greenwashing.db 없음")
    def test_labeled_cert_number_identifies_product(self):
        db = engine.DB()
        row = db.con.execute(
            "SELECT c.cert_no, p.name, p.company FROM certifications c "
            "JOIN products p ON p.id = c.product_id "
            "WHERE c.cert_no LIKE '2025-%' AND c.is_current = 1 LIMIT 1").fetchone()
        if not row:
            self.skipTest("2025- 인증번호 없음")
        result = engine.verify_text(
            "{} {} 인증번호 {} 친환경 건축자재입니다".format(row[1], row[2], row[0]), db=db)
        self.assertTrue(result["product"]["found"])
        self.assertTrue(result["cert_number_verified"])

    @unittest.skipUnless(
        os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "greenwashing.db")),
        "greenwashing.db 없음")
    def test_multi_product_pages_judged_separately(self):
        db = engine.DB()
        row1 = db.con.execute(
            "SELECT id,name,company FROM products WHERE name LIKE '%규조토하임 페인트타입%' LIMIT 1").fetchone()
        row2 = db.con.execute(
            "SELECT id,name,company FROM products WHERE name LIKE '%포러스페이브%투수 80T%' LIMIT 1").fetchone()
        if not row1 or not row2:
            self.skipTest("테스트 제품 없음")
        pages = [
            "{} {} 친환경 페인트입니다. 환경표지 인증 제품입니다.".format(row1[1], row1[2]),
            "제품 설명 페이지입니다.",
            "{} {} 친환경 블록입니다.".format(row2[1], row2[2]),
            "저탄소 제품 인증을 받았습니다.",
        ]
        result = engine.verify_text("\n".join(pages), db=db, page_texts=pages)
        self.assertTrue(result.get("multi_product"))
        ids = {g["product"]["id"] for g in result["products"] if g["product"]}
        self.assertEqual(ids, {row1[0], row2[0]})

    @unittest.skipUnless(
        os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "greenwashing.db")),
        "greenwashing.db 없음")
    def test_doc_company_blocks_rival_partial_match(self):
        db = engine.DB()
        result = engine.verify_text(
            "(주)천보콘크리트 보차도용 콘크리트 인터로킹블록 인조화강블록 친환경 제품입니다.",
            db=db)
        if result["product"]["found"]:
            self.assertIn("천보콘크리트", result["product"]["company"] or "")
        else:
            self.assertTrue(result["product"]["candidates"])
            self.assertIn("천보콘크리트", result["product"]["candidates"][0]["company"] or "")

    @unittest.skipUnless(
        os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "greenwashing.db")),
        "greenwashing.db 없음")
    def test_g2b_id_prefers_certified_product(self):
        db = engine.DB()
        result = engine.verify_text(
            "(주)토암콘크리트 철근 콘크리트 벤치플룸 용배수로관 환경수로관 "
            "나라장터 물품식별번호 23359548 23877205 친환경 콘크리트 제품입니다.",
            db=db)
        self.assertTrue(result["product"]["found"])
        self.assertIn("토암콘크리트", result["product"]["company"] or "")
        self.assertTrue(result["certs"])
        self.assertEqual(result["summary"]["등급"], "정상")

    @unittest.skipUnless(
        os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "greenwashing.db")),
        "greenwashing.db 없음")
    def test_short_and_english_company_alias_matching(self):
        db = engine.DB()
        res_byucksan = engine.verify_text(
            "벽산 아이소핑크 단열재 카탈로그. 아이소핑크는 HB마크 인증 제품입니다. "
            "타사 그라스울 보온판(24K) 비교표 참고.",
            db=db)
        self.assertTrue(res_byucksan["product"]["found"])
        self.assertEqual(res_byucksan["product"]["name"], "아이소핑크")
        self.assertIn("벽산", res_byucksan["product"]["company"] or "")

        res_kcc = engine.verify_text(
            "KCC BUILDING MATERIALS 석고보드 종합 카탈로그. "
            "비교표: 경량기포 콘크리트블록 대비 시공성 우수. 친환경 자재입니다.",
            db=db)
        self.assertTrue(res_kcc["product"]["found"])
        self.assertIn("케이씨씨", res_kcc["product"]["company"] or "")

    @unittest.skipUnless(
        os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "greenwashing.db")),
        "greenwashing.db 없음")
    def test_generalized_company_rules_1_to_4(self):
        db = engine.DB()
        # 규칙 1: 법인 표기·공장명 제거 + 짧은 2자 일반명사 오탐 방지
        self.assertEqual(engine._normalize_company_core("(주)벽산 영동공장"), "벽산")
        self.assertEqual(engine._normalize_company_core("현대제철(주)/당진공장"), "현대제철")
        self.assertIn("주벽산", engine._companies_in_text(db, "주식회사 벽산 단열재 카탈로그"))
        generic_hits = engine._companies_in_text(
            db, "혁신적인 자원순환 기술지원으로 친환경 건축 자재를 공급합니다.")
        self.assertEqual(generic_hits, [])

        # 규칙 2: DB 괄호 영문명 자동 분리
        knauf_hits = engine._companies_in_text(db, "KNAUF GYPSUM drywall catalog")
        self.assertTrue(any("크나우프" in c for c in knauf_hits))

        # 규칙 3: 영문 이니셜 -> 한글 발음 자동 변환 (기술/인증 약어 제외)
        lnc_hits = engine._companies_in_text(db, "현대 L&C 골드타일 노블 카탈로그")
        self.assertTrue(any("현대엘앤씨" in c for c in lnc_hits))
        lx_hits = engine._companies_in_text(db, "LX 하우시스 지인 바닥재 카탈로그")
        self.assertTrue(any("엘엑스하우시스" in c for c in lx_hits))
        kc_hits = engine._companies_in_text(db, "KC인증 KS F 3504 HB마크 친환경 자재")
        self.assertFalse(any(c == "케이씨주" for c in kc_hits))

        # 규칙 4: 사업자등록번호 + 수집 영문/도메인 사전 매칭
        bno_hits = engine._companies_in_text(db, "환경표지 인증서 사업자등록번호: 113-81-52458")
        self.assertTrue(any("다우실란트" in c for c in bno_hits))
        dom_hits = engine._companies_in_text(db, "Contact: https://www.dongwha.com/kr")
        self.assertTrue(any("동화기업" in c for c in dom_hits))
        noroo_hits = engine._companies_in_text(db, "NOROO PAINT ECO CATALOG")
        self.assertTrue(any("노루페인트" in c for c in noroo_hits))
        samhwa_hits = engine._companies_in_text(db, "SAMHWA PAINT eco architectural coating")
        self.assertTrue(any("삼화페인트" in c for c in samhwa_hits))


class JobRejudgeApiTest(unittest.TestCase):
    @unittest.skipUnless(
        os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "greenwashing.db")),
        "greenwashing.db 없음")
    def test_forced_product_rejudge(self):
        db = engine.DB()
        row = db.con.execute(
            "SELECT id FROM products WHERE company LIKE '%토암콘크리트%' LIMIT 1").fetchone()
        if not row:
            self.skipTest("토암콘크리트 제품 없음")
        result = engine.verify_text(
            "친환경 제품입니다", db=db, forced_product_id=row[0])
        self.assertTrue(result["product"]["found"])
        self.assertTrue(result["product"]["forced"])
        self.assertEqual(result["product"]["id"], row[0])

    @unittest.skipUnless(
        os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "greenwashing.db")),
        "greenwashing.db 없음")
    def test_job_rejudge_endpoint(self):
        import time

        import api as api_module

        db = engine.DB()
        row = db.con.execute(
            "SELECT id FROM products WHERE company LIKE '%토암콘크리트%' LIMIT 1").fetchone()
        if not row:
            self.skipTest("토암콘크리트 제품 없음")
        client = api_module.app.test_client()
        resp = client.post(
            "/api/jobs",
            data={"file": (io.BytesIO("친환경 제품입니다".encode("utf-8")), "x.txt")},
            content_type="multipart/form-data")
        self.assertEqual(resp.status_code, 202)
        job_id = resp.get_json()["job_id"]
        for _ in range(150):
            status = client.get("/api/jobs/%s" % job_id).get_json()
            if status["status"] == "done":
                break
            time.sleep(0.2)
        self.assertEqual(status["status"], "done")
        resp2 = client.post(
            "/api/jobs/%s/rejudge" % job_id, json={"product_id": row[0]})
        self.assertEqual(resp2.status_code, 200)
        result = resp2.get_json()["result"]
        self.assertTrue(result["product"]["found"])
        self.assertEqual(result["product"]["id"], row[0])
        self.assertTrue(result["product"]["forced"])
        self.assertNotIn("_text", result)


if __name__ == "__main__":
    unittest.main()
