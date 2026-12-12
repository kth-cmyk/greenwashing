# -*- coding: utf-8 -*-
"""Tesseract OCR 실행기.

pytesseract는 실행 중인 하위 프로세스를 취소할 수 없어서,
취소 버튼/탭 닫기 시 OCR을 바로 멈출 수 있도록 subprocess로 직접 실행한다.
"""

import os
import shutil
import subprocess
import tempfile
import threading
import time

import job_control


class OcrUnavailable(Exception):
    """Tesseract가 설치되어 있지 않다."""


class OcrError(Exception):
    """Tesseract 실행 실패."""


def find_tesseract():
    found = shutil.which("tesseract")
    if found:
        return found
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = (
        os.path.join(here, "tesseract", "tesseract.exe"),
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe"),
        "/usr/bin/tesseract",
    )
    for candidate in candidates:
        if os.path.exists(candidate):
            return candidate
    return None


def _language(tessdata_dir):
    if tessdata_dir and os.path.isfile(os.path.join(tessdata_dir, "kor.traineddata")):
        return "kor+eng"
    return "eng"


def run(image_bytes, tessdata_dir, poll_seconds=0.15, job_id=None):
    """이미지 바이트를 OCR한다. 취소되면 즉시 프로세스를 종료한다.

    병렬 워커 스레드에서는 스레드 로컬 취소 상태가 비어 있으므로
    호출자가 job_id를 명시적으로 넘겨야 한다.
    """
    tess = find_tesseract()
    if tess is None:
        raise OcrUnavailable("OCR 엔진(Tesseract)을 찾지 못했습니다.")

    lang = _language(tessdata_dir)
    fd, image_path = tempfile.mkstemp(prefix="gw_ocr_", suffix=".png")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(image_bytes)
        command = [tess, image_path, "stdout", "--oem", "1", "-l", lang]
        if tessdata_dir and os.path.isdir(tessdata_dir):
            command.extend(["--tessdata-dir", tessdata_dir])

        # 페이지 병렬 실행과 겹치지 않도록 Tesseract 내부 스레드는 1개로 제한한다.
        env = dict(os.environ)
        env.setdefault("OMP_THREAD_LIMIT", "1")

        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=flags, env=env)
        out_chunks = []
        err_chunks = []
        out_thread = threading.Thread(
            target=lambda: out_chunks.append(proc.stdout.read()), daemon=True)
        err_thread = threading.Thread(
            target=lambda: err_chunks.append(proc.stderr.read()), daemon=True)
        out_thread.start()
        err_thread.start()
        try:
            while True:
                if job_control.is_cancelled(job_id):
                    proc.kill()
                    proc.wait()
                    raise job_control.Cancelled()
                if proc.poll() is not None:
                    break
                time.sleep(poll_seconds)
            out_thread.join(timeout=2)
            err_thread.join(timeout=2)
            output = b"".join(out_chunks)
            error = b"".join(err_chunks)
            if proc.returncode != 0:
                message = error.decode("utf-8", "replace").strip()
                raise OcrError(message or "Tesseract 실행 실패")
            return output.decode("utf-8", "replace")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    finally:
        try:
            os.unlink(image_path)
        except OSError:
            pass
