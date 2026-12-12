# -*- coding: utf-8 -*-
"""진행 중인 검증 작업의 취소 상태를 관리한다.

브라우저가 '처리 취소'를 누르거나 탭을 닫으면 Java가
/api/jobs/<job_id>/cancel 을 호출한다. Python은 OCR/PDF 페이지를
처리하는 중간중간 이 모듈을 확인하고, 취소되었으면 즉시 멈춘다.
"""

import threading
import time

_LOCK = threading.Lock()
_JOBS = {}          # job_id -> threading.Event
_CANCELLED = {}     # job_id -> 취소 요청 시각 (작업 시작 전 요청도 기억)
_PROGRESS = {}      # job_id -> {"stage", "done", "total", "message", "updated_at"}
_LOCAL = threading.local()
_TTL = 3600         # 1시간 지난 취소·진행 표시는 정리


class Cancelled(Exception):
    """사용자가 처리를 취소했다."""


def _cleanup(now):
    for job_id, at in list(_CANCELLED.items()):
        if now - at > _TTL:
            _CANCELLED.pop(job_id, None)
    for job_id, info in list(_PROGRESS.items()):
        if now - info.get("updated_at", 0) > _TTL:
            _PROGRESS.pop(job_id, None)


def set_progress(job_id, stage, done=0, total=0, message=""):
    """진행 중인 작업의 단계·페이지 진행률을 기록한다."""
    job_id = job_id or current_job()
    if not job_id:
        return
    with _LOCK:
        _PROGRESS[job_id] = {
            "stage": str(stage or ""),
            "done": int(done or 0),
            "total": int(total or 0),
            "message": str(message or ""),
            "updated_at": time.time(),
        }


def get_progress(job_id):
    """기록된 작업 진행률을 돌려준다 (없으면 None)."""
    if not job_id:
        return None
    with _LOCK:
        info = _PROGRESS.get(job_id)
        if not info:
            return None
        return {
            "stage": info["stage"],
            "done": info["done"],
            "total": info["total"],
            "message": info["message"],
        }


def start(job_id):
    """작업 시작. 이미 취소 요청이 들어온 작업이면 즉시 이벤트를 세운다."""
    if not job_id:
        return None
    event = threading.Event()
    now = time.time()
    with _LOCK:
        _cleanup(now)
        if job_id in _CANCELLED:
            event.set()
        _JOBS[job_id] = event
    _LOCAL.job_id = job_id
    return event


def cancel(job_id):
    """취소 요청. 작업이 아직 시작되지 않았어도 기억한다."""
    if not job_id:
        return False
    now = time.time()
    with _LOCK:
        _cleanup(now)
        _CANCELLED[job_id] = now
        event = _JOBS.get(job_id)
        if event is not None:
            event.set()
    return True


def current_job():
    return getattr(_LOCAL, "job_id", None)


def is_cancelled(job_id=None):
    job_id = job_id or current_job()
    if not job_id:
        return False
    with _LOCK:
        if job_id in _CANCELLED:
            return True
        event = _JOBS.get(job_id)
        return bool(event is not None and event.is_set())


def raise_if_cancelled(job_id=None):
    if is_cancelled(job_id):
        raise Cancelled()


def finish(job_id=None):
    """작업 종료. 취소 표시는 TTL까지 남겨 늦게 도착한 요청을 막는다."""
    job_id = job_id or current_job()
    if not job_id:
        return
    with _LOCK:
        _JOBS.pop(job_id, None)
    if getattr(_LOCAL, "job_id", None) == job_id:
        _LOCAL.job_id = None
