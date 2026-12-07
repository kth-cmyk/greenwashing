# -*- coding: utf-8 -*-
"""작업 취소 상태 단위 테스트."""

import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import job_control


class JobControlTest(unittest.TestCase):
    def setUp(self):
        self.job_id = "test-" + self._testMethodName

    def tearDown(self):
        job_control.finish(self.job_id)

    def test_cancel_running_job(self):
        job_control.start(self.job_id)
        self.assertFalse(job_control.is_cancelled())
        job_control.cancel(self.job_id)
        self.assertTrue(job_control.is_cancelled())
        with self.assertRaises(job_control.Cancelled):
            job_control.raise_if_cancelled()

    def test_cancel_before_start(self):
        job_control.cancel(self.job_id)
        job_control.start(self.job_id)
        self.assertTrue(job_control.is_cancelled())

    def test_finish_clears_current(self):
        job_control.start(self.job_id)
        job_control.finish()
        self.assertIsNone(job_control.current_job())

    def test_thread_local_job(self):
        job_control.start(self.job_id)
        seen = []

        def worker():
            seen.append(job_control.current_job())

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        self.assertEqual(seen, [None])


if __name__ == "__main__":
    unittest.main(verbosity=2)
