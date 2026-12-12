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


if __name__ == "__main__":
    unittest.main()
