# -*- coding: utf-8 -*-
"""에코스퀘어 수집·파싱·취소 판정 단위 테스트.

외부 네트워크와 실제 DB를 쓰지 않는다. 임시 엑셀 파일만 만든다.
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import engine
import ecosq_parse as ep

try:
    import openpyxl
except ImportError:  # CI에 openpyxl이 없으면 엑셀 테스트만 건너뛴다.
    openpyxl = None


class DateTest(unittest.TestCase):
    def test_norm_date(self):
        self.assertEqual(ep.norm_date("2026.6.25."), "2026-06-25")
        self.assertEqual(ep.norm_date("2023-11-02"), "2023-11-02")
        self.assertEqual(ep.norm_date("2021년 1월 8일"), "2021-01-08")
        self.assertEqual(ep.norm_date(""), "")

    def test_snapshot_date_from_title(self):
        self.assertEqual(
            ep.snapshot_date_from_title("환경표지(마크) 인증제품 현황(2026.11.30.기준)"),
            "2026-11-30")
        self.assertEqual(
            ep.snapshot_date_from_title("환경성적표지 유효인증현황(2026.5.31.)"),
            "2026-05-31")


class CancelTableTest(unittest.TestCase):
    def test_label_cancel_table(self):
        table = [
            ["대상제품군", "기업명[인증번호]", "기본상표명[파생상표명]",
             "인증취소 사유", "인증 취소일"],
            ["EL223. 대변기", "더존바스 [제25770호]", "DZC-1200-1",
             "사후 관리 거부", "2023.11.02"],
            ["", "", "DZC-1300", "", ""],
        ]
        rows = ep._parse_cancel_table(table, "x.pdf", 4573, 1, 1)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["cert_no"], "25770")
        self.assertEqual(rows[0]["company"], "더존바스")
        self.assertEqual(rows[0]["reason"], "사후 관리 거부")
        self.assertEqual(rows[0]["cancel_date"], "2023-11-02")
        self.assertEqual(rows[1]["cert_no"], "25770")
        self.assertEqual(rows[1]["product_name"], "DZC-1300")

    def test_extract_cert_no(self):
        self.assertEqual(ep._extract_cert_no("[EL5770호]"), "5770")
        self.assertEqual(ep._extract_cert_no("[제25770호]"), "25770")
        self.assertEqual(ep._extract_cert_no("[2025-0908]"), "2025-0908")


@unittest.skipUnless(openpyxl is not None, "openpyxl 없음")
class ExcelParseTest(unittest.TestCase):
    def _write(self, rows):
        fd, path = tempfile.mkstemp(suffix=".xlsx")
        os.close(fd)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "세부내역"
        for row in rows:
            ws.append(row)
        wb.save(path)
        wb.close()
        return path

    def test_label_excel(self):
        path = self._write([
            ["대상제품군", "업체명", "제품명(표기명)", "규격모델(모델번호)",
             "제품구분", "용도", "인증사유", "인증번호", "최초인증일",
             "인증시작일", "인증종료일", "사업자등록번호", "공장지역구분"],
            ["EL241.페인트", "가나도료", "친환경 페인트", "M-1", "Y",
             "내부용", "유해물질 감소", "12345", "2020-01-01",
             "2024-01-01", "2027-01-01", "123-45-67890", "서울"],
            ["", "", "친환경 페인트", "M-2", "N", "", "", "", "", "", "", "", ""],
        ])
        try:
            rows = ep.parse_label_excel(path, "2026-11-30", "sample.xlsx")
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["cert_no"], "12345")
            self.assertEqual(rows[0]["category"], "EL241.페인트")
            self.assertEqual(rows[0]["cert_end"], "2027-01-01")
            self.assertEqual(rows[1]["company"], "가나도료")
        finally:
            os.remove(path)

    def test_label_excel_old_header(self):
        path = self._write([
            ["대상제품", "업체명", "제품명", "기본제품", "용도",
             "인증번호", "인증시작일", "인증종료일"],
            ["EL241.페인트", "가나도료", "친환경 페인트", "Y", "내부용",
             "12345", "20140509", "20160508"],
        ])
        try:
            rows = ep.parse_label_excel(path, "2015-01-31", "old.xls")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["category"], "EL241.페인트")
            self.assertEqual(rows[0]["cert_start"], "2014-05-09")
            self.assertEqual(rows[0]["cert_end"], "2016-05-08")
            self.assertEqual(rows[0]["product_type"], "Y")
        finally:
            os.remove(path)

    def test_epd_excel(self):
        path = self._write([
            ["환경성적표지 인증제품 유효현황"],
            [],
            ["구분", "기업명", "사업자등록번호", "영향범주", "인증구분",
             "인증번호", "제품군", "인증제품명", "공장주소"],
            ["1", "가나산업", "123-45-67890", "환경성적", "최초",
             "2025-0908", "생산재", "PF보드", "서울"],
            ["", "", "", "", "", "", "", "PF보드 CORE", ""],
        ])
        try:
            rows = ep.parse_epd_excel(path, "2026-06-25", "sample.xlsx")
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["cert_no"], "2025-0908")
            self.assertEqual(rows[1]["product_name"], "PF보드 CORE")
            self.assertEqual(rows[1]["company"], "가나산업")
        finally:
            os.remove(path)


class CancelledJudgmentTest(unittest.TestCase):
    def test_cancelled_certificate_is_warning(self):
        certs = [{
            "scheme": "환경표지", "cert_no": "10023",
            "cert_start": "2023-09-20", "cert_end": "2026-09-19",
            "cert_reason": "자원순환성 향상", "cert_type": "",
            "status": "cancelled", "cancel_date": "2026-06-25",
            "cancel_reason": "기 인증 내용과 다른 재료 사용",
        }]
        claims = engine.extract_claims("친환경")
        results = engine.judge_claims(claims, certs, True, as_of="2026-12-07")
        target = [r for r in results if r["claim"] == "포괄적 친환경 주장"]
        self.assertTrue(target)
        self.assertEqual(target[0]["verdict"], "경고")
        self.assertIn("취소", target[0]["reason"])
        self.assertIn("다른 재료", target[0]["reason"])
        self.assertEqual(target[0]["evidence"]["cancel_date"], "2026-06-25")


if __name__ == "__main__":
    unittest.main()
