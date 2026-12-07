# -*- coding: utf-8 -*-
"""수집 규칙 단위 테스트. 외부 네트워크와 DB를 쓰지 않는다.

실행:
    python -m unittest -v test_collect
"""

import os
import sys
import unittest
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import backfill_history
import collect
import engine
import ingest_config as cfg


class NormalizationTest(unittest.TestCase):
    def test_label(self):
        self.assertEqual(cfg.normalize_cert(cfg.SCHEME_LABEL, "10301"), "10301")
        self.assertEqual(cfg.normalize_cert(cfg.SCHEME_LABEL, "10-301호"), "10301")
        self.assertEqual(
            cfg.make_cert_key(cfg.SCHEME_LABEL, "10301"), "환경표지::10301")

    def test_gr(self):
        self.assertEqual(
            cfg.normalize_cert(cfg.SCHEME_GR, "GR-16041001호"), "GR16041001")
        self.assertEqual(
            cfg.normalize_cert(cfg.SCHEME_GR, "gr16041001"), "GR16041001")

    def test_epd(self):
        self.assertEqual(
            cfg.normalize_cert(cfg.SCHEME_EPD, "환경성적표지2023-579호"),
            "2023-579")
        self.assertEqual(
            cfg.normalize_cert(cfg.SCHEME_EPD, "저탄소제품2025-299호"),
            "2025-299")
        self.assertEqual(
            cfg.make_cert_key(cfg.SCHEME_EPD, "2023-579"), "환경성적표지::2023-579")

    def test_hb_and_energy(self):
        self.assertEqual(cfg.normalize_cert(cfg.SCHEME_HB, "HB-1234(ABC)"), "HB1234")
        self.assertEqual(
            cfg.normalize_cert(cfg.SCHEME_HB, "HB3087G26-01"), "HB3087G2601")
        self.assertEqual(cfg.normalize_cert(cfg.SCHEME_ENERGY, "144120071"), "144120071")
        self.assertEqual(
            cfg.normalize_cert(cfg.SCHEME_ENERGY, "0012345"), "0012345")

    def test_empty(self):
        self.assertEqual(cfg.normalize_cert(cfg.SCHEME_LABEL, ""), "")
        self.assertEqual(cfg.normalize_cert(cfg.SCHEME_LABEL, None), "")
        self.assertEqual(cfg.make_cert_key(cfg.SCHEME_LABEL, ""), "")

    def test_lookup_values(self):
        cases = [
            ("환경성적표지2023-579호", "2023579"),
            ("제 2022-158호", "2022158"),
            ("GR16041001호", "GR16041001"),
            ("HB3087G26-01", "HB3087G2601"),
            ("0010301", "10301"),
        ]
        for raw, expected in cases:
            values = cfg.lookup_values(raw)
            self.assertIn(expected, values, raw)

    def test_engine_match(self):
        cases = [
            (cfg.SCHEME_LABEL, "10301"),
            (cfg.SCHEME_GR, "GR-16041001호"),
            (cfg.SCHEME_EPD, "2023-579"),
            (cfg.SCHEME_HB, "1234"),
            (cfg.SCHEME_ENERGY, "144120071"),
        ]
        for scheme, cert_no in cases:
            key = cfg.make_cert_key(scheme, cert_no)
            expected = engine.clean(cert_no).replace("호", "")
            self.assertEqual(cfg.cert_match_value(key), expected)


class DateTest(unittest.TestCase):
    def test_parse_date(self):
        self.assertEqual(cfg.parse_date("2026-10-30"), "2026-10-30")
        self.assertEqual(cfg.parse_date("2026.10.30"), "2026-10-30")
        self.assertEqual(cfg.parse_date("20261030"), "2026-10-30")
        self.assertEqual(cfg.parse_date("2026년 10월 30일"), "2026-10-30")
        self.assertEqual(cfg.parse_date(""), "")

    def test_filename(self):
        self.assertEqual(
            cfg.date_from_filename("붙임. 환경표지 인증제품 현황(20261030).xlsx"),
            "2026-10-30")
        self.assertEqual(
            cfg.date_from_filename("환경성적표지(2026.10.31.).xlsx"), "2026-10-31")
        self.assertEqual(cfg.date_from_filename("hb_items.jsonl"), "")


class PriorityTest(unittest.TestCase):
    def test_first(self):
        can, reason = cfg.decide_apply("2026-10-30", "file", "", "")
        self.assertTrue(can)
        self.assertEqual(reason, "첫 반영")

    def test_newer_wins(self):
        can, _ = cfg.decide_apply("2026-11-01", "api", "2026-10-30", "file")
        self.assertTrue(can)

    def test_older_rejected(self):
        can, _ = cfg.decide_apply("2026-09-30", "file", "2026-10-30", "file")
        self.assertFalse(can)

    def test_same_date_file_beats_api(self):
        can, _ = cfg.decide_apply("2026-10-30", "file", "2026-10-30", "api")
        self.assertTrue(can)

    def test_same_date_api_loses_to_file(self):
        can, _ = cfg.decide_apply("2026-10-30", "api", "2026-10-30", "file")
        self.assertFalse(can)

    def test_same_date_same_kind_modified(self):
        can, _ = cfg.decide_apply("2026-10-30", "file", "2026-10-30", "file")
        self.assertTrue(can)

    def test_same_file_unchanged(self):
        can, reason = cfg.decide_apply(
            "2026-10-30", "file", "2026-10-30", "file", same_hash=True)
        self.assertFalse(can)
        self.assertEqual(reason, "같은 파일, 변경 없음")

    def test_no_basis(self):
        can, reason = cfg.decide_apply("", "file", "2026-10-30", "file")
        self.assertFalse(can)
        self.assertEqual(reason, "기준일 없음")


class BackfillTest(unittest.TestCase):
    def test_only_missing_certificates(self):
        rows = [
            {"제품명": "기존 제품", "인증번호": "11111", "업체명": "기존 업체",
             "인증시작일": "2024-01-01", "인증종료일": "2027-01-01"},
            {"제품명": "과거 제품", "인증번호": "22222", "업체명": "과거 업체",
             "인증시작일": "2023-01-01", "인증종료일": "2025-01-01"},
            {"제품명": "현재 제품", "인증번호": "33333", "업체명": "현재 업체",
             "인증시작일": "2025-01-01", "인증종료일": "2028-01-01"},
        ]
        known = {cfg.make_cert_key(cfg.SCHEME_LABEL, "11111")}
        products = {cfg.norm_match("기존 제품") + "|" + cfg.norm_match("기존 업체")}
        records, certs, missing, missing_records = backfill_history.summarize_gap(
            "label", rows, known, products, "2026-12-07")
        self.assertEqual(len(records), 3)
        self.assertEqual(len(certs), 3)
        self.assertEqual(set(missing), {
            cfg.make_cert_key(cfg.SCHEME_LABEL, "22222"),
            cfg.make_cert_key(cfg.SCHEME_LABEL, "33333"),
        })
        self.assertEqual(len(missing_records), 2)
        self.assertEqual(missing[cfg.make_cert_key(cfg.SCHEME_LABEL, "22222")]["cert_end"],
                         "2025-01-01")


class TimeZoneTest(unittest.TestCase):
    def test_kst_offset(self):
        self.assertEqual(engine.now().utcoffset(), timedelta(hours=9))

    def test_today_format(self):
        self.assertRegex(engine.today(), r"^\d{4}-\d{2}-\d{2}$")


class InboxTest(unittest.TestCase):
    def test_classify(self):
        cases = [
            ("붙임. 환경표지 인증제품 현황(20261030).xlsx", "label"),
            ("붙임. 환경성적표지 유효인증 제품목록(2026.10.31.).xlsx", "epd"),
            ("건설자재정보_20260610.csv", "mat"),
            ("hb_items.jsonl", "kaca"),
            ("에너지소비효율_20261125.xlsx", "energy"),
        ]
        for name, expected in cases:
            self.assertEqual(collect.classify_inbox(name), expected)


if __name__ == "__main__":
    unittest.main()
