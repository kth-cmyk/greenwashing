# -*- coding: utf-8 -*-
"""작업 취소 상태 단위 테스트."""

import os
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import job_control
import job_queue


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


class JobQueueTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.release = threading.Event()
        self.started = threading.Event()
        self.processed = []

        def processor(job_id, input_path, filename, allow_ocr, content_type):
            self.processed.append(job_id)
            if job_id == "job-1":
                self.started.set()
                self.release.wait(5)
            if job_id == "review":
                return {"ok": True, "result": {
                    "filename": filename,
                    "claims": [{"claim": "A", "verdict": "확인"},
                               {"claim": "B", "verdict": "주의"}],
                    "summary": {"확인": 1, "주의": 1, "경고": 0, "판정 불가": 0, "등급": "주의"},
                }}
            return {"ok": True, "result": {"filename": filename}}

        self.queue = job_queue.JobQueue(
            processor, self.tmp.name, max_waiting=3, job_ttl=12 * 3600)

    def tearDown(self):
        self.release.set()
        self.queue.close()
        self.tmp.cleanup()

    def test_queue_full_positions_and_cancel(self):
        queue = self.queue
        queue.submit("job-1", b"one", "one.pdf")
        self.assertTrue(self.started.wait(5))

        queue.submit("job-2", b"two", "two.pdf")
        queue.submit("job-3", b"three", "three.pdf")
        queue.submit("job-4", b"four", "four.pdf")
        with self.assertRaises(job_queue.QueueFull):
            queue.submit("job-5", b"five", "five.pdf")

        self.assertEqual(queue.status("job-2")["position"], 1)
        self.assertEqual(queue.status("job-3")["position"], 2)
        self.assertEqual(queue.status("job-4")["position"], 3)

        self.assertTrue(queue.cancel("job-3"))
        self.assertEqual(queue.status("job-3")["status"], "cancelled")
        self.assertEqual(queue.status("job-4")["position"], 2)

        self.release.set()
        deadline = time.time() + 5
        while time.time() < deadline:
            if (queue.status("job-4") or {}).get("status") == "done":
                break
            time.sleep(0.05)

        self.assertEqual(queue.status("job-1")["status"], "done")
        self.assertEqual(queue.status("job-2")["status"], "done")
        self.assertEqual(queue.status("job-4")["status"], "done")
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "job-1", "input.bin")))
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "job-1", "result.json")))

    def test_review_builds_final_result(self):
        queue = self.queue
        queue.submit("review", b"x", "review.pdf")
        deadline = time.time() + 5
        while time.time() < deadline:
            if (queue.status("review") or {}).get("status") == "done":
                break
            time.sleep(0.05)
        self.assertEqual(queue.status("review")["status"], "done")
        reviewed = queue.review("review", "검토자", "주의로 수정", {"1": "경고"})
        self.assertEqual(reviewed["review"]["reviewer"], "검토자")
        self.assertEqual(reviewed["final_result"]["claims"][1]["verdict"], "경고")
        self.assertEqual(reviewed["final_result"]["summary"]["경고"], 1)
        self.assertEqual(reviewed["final_result"]["summary"]["등급"], "경고")
        info = queue.result("review")
        self.assertEqual(info["review_status"], "reviewed")
        self.assertEqual(info["result"]["claims"][1]["verdict"], "주의")
        self.assertEqual(info["final_result"]["claims"][1]["verdict"], "경고")

    def test_cleanup_removes_expired_jobs(self):
        queue = self.queue
        queue.submit("old", b"old", "old.pdf")
        deadline = time.time() + 5
        while time.time() < deadline:
            if (queue.status("old") or {}).get("status") == "done":
                break
            time.sleep(0.05)
        self.assertEqual(queue.status("old")["status"], "done")
        self.assertEqual(queue.cleanup(now=time.time() + 12 * 3600 + 1), 1)
        self.assertIsNone(queue.status("old"))
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "old")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
