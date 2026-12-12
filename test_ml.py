# -*- coding: utf-8 -*-
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ml_detector


class TestMlDetector(unittest.TestCase):
    def test_vague_phrase_is_candidate(self):
        result = ml_detector.detect(
            "자연을 지키는 공간을 만듭니다.\n"
            "이 마감재는 친환경 제품입니다.\n"
            "제품 규격은 1200x900입니다."
        )
        self.assertTrue(result["enabled"])
        texts = [c["text"] for c in result["candidates"]]
        self.assertTrue(any("자연을 지키는" in t for t in texts), texts)
        for c in result["candidates"]:
            self.assertGreaterEqual(c["probability"], result["threshold"])

    def test_empty_text(self):
        result = ml_detector.detect("")
        self.assertTrue(result["enabled"])
        self.assertEqual(result["candidate_count"], 0)
        self.assertEqual(result["candidates"], [])

    def test_non_eco_environment_phrases_ignored(self):
        result = ml_detector.detect(
            "최적의 원재료로 최적의 양생 환경을 조성합니다.\n"
            "4차 산업혁명에 맞춰 스마트 제조 환경을 구축하고 있습니다.\n"
            "최고의 솔루션 사이딩 아이큐브 프리미엄\n"
            "화재로부터 소중한 재산과 생명을 보호합니다.\n"
            "환경 생태블록 환경 생태블록\n"
            "나. 환경을 보호하기 위해\n"
            "본 성분으로부터 부정적인 환경 영향 (예: 오존층 감소, 광화학적 오존 발생 가능성)\n"
            "자원순환성 향상, 생활 환경오염 감소, 유해물질 감소"
        )
        self.assertTrue(result["enabled"])
        self.assertEqual(result["candidate_count"], 0, result["candidates"])

    def test_child_and_nature_rhetoric_still_detected(self):
        result = ml_detector.detect(
            "미래 세대와 우리 아이를 위한 깨끗한 공간을 만듭니다.\n"
            "자연을 거스르지 않는 혁신, 자연과 어우러지는 디자인."
        )
        self.assertTrue(result["enabled"])
        self.assertGreaterEqual(result["candidate_count"], 2, result["candidates"])


if __name__ == "__main__":
    unittest.main()
