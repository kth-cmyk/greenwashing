# -*- coding: utf-8 -*-
"""검증 작업 대기열.

- 한 번에 하나의 작업만 처리한다 (NAS CPU 보호).
- 대기 작업은 최대 3개까지 받는다. 4번째 대기는 호출 쪽에서 안내 페이지로 보낸다.
- 원본 업로드 파일은 작업이 끝나는 즉시 삭제한다.
- 결과 JSON과 작업 디렉터리는 12시간 뒤 자동 삭제한다.
"""

import copy
import json
import os
import shutil
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone

import job_control


KST = timezone(timedelta(hours=9), "KST")


MAX_WAITING = 3
JOB_TTL = 12 * 3600
CLEANUP_INTERVAL = 600
ALLOWED_VERDICTS = ("확인", "주의", "경고", "판정 불가")


class QueueFull(Exception):
    """대기열이 가득 찼다."""


class ReviewNotReady(Exception):
    """아직 검토할 수 없는 작업 상태다."""


class JobQueue:
    def __init__(self, processor, base_dir, max_waiting=MAX_WAITING,
                 job_ttl=JOB_TTL, cleanup_interval=CLEANUP_INTERVAL):
        self.processor = processor
        self.base_dir = os.path.abspath(base_dir)
        self.max_waiting = max_waiting
        self.job_ttl = job_ttl
        self.cleanup_interval = cleanup_interval
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._jobs = {}
        self._waiting = deque()
        self._active = None
        self._closed = False
        self._worker = None
        self._cleaner = None
        os.makedirs(self.base_dir, exist_ok=True)

    # ------------------------------------------------------------------
    # 공개 API
    # ------------------------------------------------------------------
    def submit(self, job_id, raw, filename="", allow_ocr=True, content_type=""):
        """업로드 파일을 저장하고 대기열에 넣는다. 가득 차면 QueueFull."""
        if not job_id:
            raise ValueError("job_id가 필요합니다.")
        self._ensure_workers()
        with self._cond:
            if job_id in self._jobs:
                return self._public(self._jobs[job_id])
            if len(self._waiting) >= self.max_waiting:
                raise QueueFull()

            job_dir = os.path.join(self.base_dir, job_id)
            os.makedirs(job_dir, exist_ok=True)
            input_path = os.path.join(job_dir, "input.bin")
            with open(input_path, "wb") as handle:
                handle.write(raw)

            job = {
                "id": job_id,
                "status": "waiting",
                "filename": filename or "upload",
                "allow_ocr": bool(allow_ocr),
                "content_type": content_type or "",
                "created_at": time.time(),
                "started_at": None,
                "finished_at": None,
                "input_path": input_path,
                "result": None,
                "text": None,
                "final_result": None,
                "review_status": "pending",
                "review": None,
                "code": None,
                "message": None,
            }
            self._jobs[job_id] = job
            self._waiting.append(job_id)
            self._cond.notify_all()
            return self._public(job)

    def status(self, job_id):
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            return self._public(job)

    def result(self, job_id):
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            return {
                "job_id": job_id,
                "status": job["status"],
                "filename": job["filename"],
                "result": job["result"],
                "final_result": job["final_result"],
                "review_status": job["review_status"],
                "review": job["review"],
                "code": job["code"],
                "message": job["message"],
            }

    def get_text(self, job_id):
        with self._cond:
            job = self._jobs.get(job_id)
            return job.get("text") if job else None

    def replace_result(self, job_id, new_result):
        """선택한 제품으로 다시 판정한 결과를 기존 결과 자리에 교체한다."""
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None or job["status"] != "done":
                return False
            job["result"] = new_result
            job["final_result"] = None
            job["review_status"] = "pending"
            job["review"] = None
            self._write_result(job)
            self._cond.notify_all()
            return True

    def cancel(self, job_id):
        """대기 중이면 큐에서 제거하고, 실행 중이면 job_control로 중단한다."""
        if not job_id:
            return False
        job_control.cancel(job_id)
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None:
                return False
            if job["status"] == "waiting":
                try:
                    self._waiting.remove(job_id)
                except ValueError:
                    pass
                job["status"] = "cancelled"
                job["finished_at"] = time.time()
                self._remove_input(job)
                self._cond.notify_all()
                return True
            return job["status"] == "running"

    def review(self, job_id, reviewer, comment="", decisions=None):
        """사람 검토 결과를 저장하고 최종 결과를 만든다."""
        reviewer = (reviewer or "").strip()
        if not reviewer:
            raise ValueError("검토자 이름이 필요합니다.")
        decisions = decisions or {}
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job["status"] != "done" or not isinstance(job["result"], dict):
                raise ReviewNotReady("검증이 완료된 작업만 검토할 수 있습니다.")

            final_result = copy.deepcopy(job["result"])
            claims = final_result.get("claims") or []
            applied = []
            for key, verdict in decisions.items():
                try:
                    index = int(key)
                except (TypeError, ValueError):
                    continue
                if not (0 <= index < len(claims)):
                    continue
                if verdict not in ALLOWED_VERDICTS:
                    continue
                old = claims[index].get("verdict")
                claims[index]["original_verdict"] = old
                claims[index]["verdict"] = verdict
                claims[index]["reviewed"] = True
                applied.append({"index": index, "from": old, "to": verdict})

            confirm = sum(1 for c in claims if c.get("verdict") == "확인")
            caution = sum(1 for c in claims if c.get("verdict") == "주의")
            warning = sum(1 for c in claims if c.get("verdict") == "경고")
            unknown = sum(1 for c in claims if c.get("verdict") == "판정 불가")
            if warning > 0:
                grade = "경고"
            elif caution > 0:
                grade = "주의"
            elif unknown > 0:
                grade = "판정 불가"
            elif confirm > 0:
                grade = "정상"
            else:
                grade = "판정 불가"
            summary = final_result.setdefault("summary", {})
            summary["확인"] = confirm
            summary["주의"] = caution
            summary["경고"] = warning
            summary["판정 불가"] = unknown
            summary["등급"] = grade

            reviewed_at = time.time()
            review = {
                "status": "reviewed",
                "reviewer": reviewer,
                "comment": (comment or "").strip(),
                "reviewed_at": reviewed_at,
                "reviewed_at_text": datetime.fromtimestamp(reviewed_at, KST).strftime("%Y-%m-%d %H:%M"),
                "decisions": applied,
            }
            job["review_status"] = "reviewed"
            job["review"] = review
            job["final_result"] = final_result
            self._write_review(job)
            self._cond.notify_all()
            return {"review": review, "final_result": final_result}

    def cleanup(self, now=None):
        """12시간 지난 작업을 메모리와 디스크에서 제거한다."""
        now = time.time() if now is None else now
        cutoff = now - self.job_ttl
        expired = []
        with self._cond:
            for job_id, job in list(self._jobs.items()):
                if job["created_at"] >= cutoff or job["status"] == "running":
                    continue
                try:
                    self._waiting.remove(job_id)
                except ValueError:
                    pass
                self._jobs.pop(job_id, None)
                expired.append(job_id)
            if expired:
                self._cond.notify_all()
        for job_id in expired:
            shutil.rmtree(os.path.join(self.base_dir, job_id), ignore_errors=True)
        return len(expired)

    def close(self):
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        for thread in (self._worker, self._cleaner):
            if thread is not None and thread.is_alive():
                thread.join(timeout=2)

    # ------------------------------------------------------------------
    # 내부
    # ------------------------------------------------------------------
    def _public(self, job):
        with self._cond:
            position = 0
            if job["id"] in self._waiting:
                position = self._waiting.index(job["id"]) + 1
            return {
                "job_id": job["id"],
                "status": job["status"],
                "position": position,
                "queue_size": len(self._waiting),
                "filename": job["filename"],
                "created_at": job["created_at"],
                "started_at": job["started_at"],
                "finished_at": job["finished_at"],
                "review_status": job["review_status"],
                "code": job["code"],
                "message": job["message"],
            }

    def _ensure_workers(self):
        with self._cond:
            if self._worker is None:
                self._worker = threading.Thread(
                    target=self._worker_loop, name="verify-worker", daemon=True)
                self._worker.start()
            if self._cleaner is None:
                self._cleaner = threading.Thread(
                    target=self._cleaner_loop, name="verify-cleanup", daemon=True)
                self._cleaner.start()

    def _worker_loop(self):
        while True:
            with self._cond:
                while not self._waiting and not self._closed:
                    self._cond.wait()
                if self._closed:
                    return
                job_id = self._waiting.popleft()
                job = self._jobs.get(job_id)
                if job is None:
                    continue
                if job["status"] == "cancelled":
                    continue
                job["status"] = "running"
                job["started_at"] = time.time()
                self._active = job_id

            result = None
            try:
                result = self.processor(
                    job_id, job["input_path"], job["filename"],
                    job["allow_ocr"], job["content_type"])
            except job_control.Cancelled:
                with self._cond:
                    job["status"] = "cancelled"
            except Exception as error:
                with self._cond:
                    job["status"] = "failed"
                    job["message"] = str(error)
            else:
                with self._cond:
                    if result and result.get("ok"):
                        job["status"] = "done"
                        res = result.get("result")
                        if isinstance(res, dict):
                            # 재판정용 원문 텍스트는 메모리에서만 보관하고 결과에서는 제거한다.
                            job["text"] = res.pop("_text", None)
                        job["result"] = res
                    else:
                        result = result or {}
                        job["status"] = "failed"
                        job["code"] = result.get("code")
                        job["message"] = result.get("message")
            finally:
                with self._cond:
                    job["finished_at"] = time.time()
                    self._active = None
                    self._remove_input(job)
                    self._write_result(job)
                    self._cond.notify_all()

    def _cleaner_loop(self):
        while True:
            with self._cond:
                if self._closed:
                    return
                self._cond.wait(timeout=self.cleanup_interval)
                if self._closed:
                    return
            self.cleanup()

    def _remove_input(self, job):
        path = job.get("input_path")
        if not path:
            return
        try:
            os.unlink(path)
        except OSError:
            pass
        job["input_path"] = None

    def _write_result(self, job):
        job_dir = os.path.join(self.base_dir, job["id"])
        try:
            os.makedirs(job_dir, exist_ok=True)
            with open(os.path.join(job_dir, "result.json"), "w", encoding="utf-8") as handle:
                json.dump({
                    "job_id": job["id"],
                    "status": job["status"],
                    "filename": job["filename"],
                    "result": job["result"],
                    "code": job["code"],
                    "message": job["message"],
                    "finished_at": job["finished_at"],
                }, handle, ensure_ascii=False)
        except OSError:
            pass

    def _write_review(self, job):
        job_dir = os.path.join(self.base_dir, job["id"])
        try:
            os.makedirs(job_dir, exist_ok=True)
            with open(os.path.join(job_dir, "review.json"), "w", encoding="utf-8") as handle:
                json.dump({
                    "job_id": job["id"],
                    "review": job["review"],
                    "final_result": job["final_result"],
                }, handle, ensure_ascii=False)
        except OSError:
            pass
