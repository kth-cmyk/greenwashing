# -*- coding: utf-8 -*-
"""제품 검색 필터·정렬·페이지 테스트. 로컬 greenwashing.db를 읽기만 한다."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import api

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "greenwashing.db")


@unittest.skipUnless(os.path.exists(DB_PATH), "greenwashing.db 없음 (검색 테스트는 DB 필요)")
class SearchTest(unittest.TestCase):
    def setUp(self):
        self.client = api.app.test_client()

    def get(self, **params):
        return self.client.get("/api/products/search", query_string=params).get_json()

    def test_no_filter(self):
        r = self.get()
        self.assertEqual(r.get("error"), "검색어 또는 필터가 필요합니다.")

    def test_unknown_category(self):
        r = self.get(category="not-a-category")
        self.assertEqual(r.get("error"), "알 수 없는 제품 분류입니다.")

    def test_paint_query_total_and_scope(self):
        all_result = self.get(q="페인트")
        self.assertGreater(all_result["total"], 0)
        self.assertEqual(all_result["count"], 50)
        self.assertGreater(all_result["pages"], 1)

        name_result = self.get(q="페인트", scope="name")
        company_result = self.get(q="페인트", scope="company")
        self.assertLessEqual(name_result["total"], all_result["total"])
        self.assertLessEqual(company_result["total"], all_result["total"])

    def test_paint_category_only(self):
        r = self.get(category="paint")
        self.assertGreater(r["total"], 0)
        self.assertEqual(r["count"], 50)
        self.assertEqual(r["page"], 1)
        self.assertTrue(all(
            item["category_group"] == "paint" for item in r["items"]))
        self.assertEqual(r["items"][0]["category_label"], "도료·페인트")

    def test_paint_query_and_category(self):
        r = self.get(q="페인트", category="paint")
        self.assertGreater(r["total"], 0)
        self.assertTrue(all(
            item["category_group"] == "paint" for item in r["items"]))

    def test_pagination_and_sort(self):
        r = self.get(category="paint", limit=20, page=2,
                     sort="company", order="desc")
        self.assertGreater(r["total"], 0)
        self.assertEqual(r["count"], 20)
        self.assertEqual(r["page"], 2)
        self.assertEqual(r["pages"], (r["total"] + 19) // 20)
        companies = [item["company"] for item in r["items"] if item["company"]]
        self.assertEqual(companies, sorted(companies, reverse=True))

    def test_categories_endpoint(self):
        r = self.client.get("/api/product-categories").get_json()
        self.assertGreater(r["total"], 100000)
        keys = [item["key"] for item in r["items"]]
        self.assertIn("paint", keys)
        paint = [item for item in r["items"] if item["key"] == "paint"][0]
        self.assertEqual(paint["count"], self.get(category="paint")["total"])


if __name__ == "__main__":
    unittest.main()
