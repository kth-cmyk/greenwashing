# -*- coding: utf-8 -*-
"""에코스퀘어(환경기술산업 혁신플랫폼) 게시판·첨부파일 클라이언트.

환경표지 인증제품현황(BBS0144), 환경표지 인증취소현황(BBS0146),
환경성적표지 인증제품현황(BBS0077) 게시글을 조회하고 첨부파일을 내려받는다.

서버는 WebSquare 화면에서 호출하는 JSON API를 그대로 쓴다.
인증키가 필요 없고, 로그인 없이 공개된 자료만 다룬다.
"""

import base64
import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://ecosq.or.kr"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

BOARD_LABEL = "BBS0144"
BOARD_LABEL_CANCEL = "BBS0146"
BOARD_EPD = "BBS0077"

TASK_SE_CD = "20"
BBS_LCLSF_CD = "23"


class EcosqError(RuntimeError):
    pass


def _post_json(path, payload, timeout=60, retries=3):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last_error = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(BASE + path, data=data, method="POST")
        req.add_header("Content-Type", "application/json; charset=UTF-8")
        req.add_header("Accept", "application/json, text/javascript, */*; q=0.01")
        req.add_header("User-Agent", UA)
        req.add_header("Referer", BASE + "/websquare.do")
        req.add_header("X-Requested-With", "XMLHttpRequest")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8")
            result = json.loads(body)
            status = (result.get("rsMsg") or {}).get("statusCode")
            if status and status != "S":
                raise EcosqError((result.get("rsMsg") or {}).get("message") or status)
            return result
        except Exception as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(1.5 * attempt)
    raise EcosqError("{} 요청 실패: {}".format(path, last_error))


def _post_download(path, payload, out_path, timeout=900, retries=3):
    text = json.dumps(payload, ensure_ascii=False)
    encoded = base64.b64encode(text.encode("utf-16")).decode("ascii")
    body = urllib.parse.urlencode({"xmlValue": encoded}).encode("ascii")
    last_error = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(BASE + path, data=body, method="POST")
        req.add_header("Content-Type", "application/x-www-form-urlencoded; charset=UTF-8")
        req.add_header("User-Agent", UA)
        req.add_header("Referer", BASE + "/websquare.do")
        req.add_header("Accept", "*/*")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                content_type = resp.headers.get("Content-Type", "")
            if len(data) < 100:
                raise EcosqError("첨부파일 응답이 너무 작습니다: {} bytes".format(len(data)))
            tmp = out_path + ".part"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, out_path)
            return len(data), content_type
        except Exception as exc:
            last_error = exc
            try:
                if os.path.exists(out_path + ".part"):
                    os.remove(out_path + ".part")
            except OSError:
                pass
            if attempt < retries:
                time.sleep(3 * attempt)
    raise EcosqError("{} 다운로드 실패: {}".format(path, last_error))


CURL = shutil.which("curl") or r"C:\Windows\System32\curl.exe"


def _curl_download(path, payload, out_path, timeout=600, retries=5):
    """curl로 첨부파일을 받는다.

    파이썬 urllib은 큰 첨부파일에서 연결이 늘어지는 경우가 있어,
    실제 브라우저와 비슷한 속도를 내는 curl을 우선 사용한다.
    """
    text = json.dumps(payload, ensure_ascii=False)
    encoded = base64.b64encode(text.encode("utf-16")).decode("ascii")
    part = out_path + ".part"
    last_error = None
    for attempt in range(1, retries + 1):
        try:
            if os.path.exists(part):
                os.remove(part)
            cmd = [
                CURL, "-sS", "-L", "--fail", "--retry", "2", "--retry-delay", "2",
                "--max-time", str(timeout),
                "--speed-limit", "1024", "--speed-time", "15",
                "-A", UA,
                "-H", "Content-Type: application/x-www-form-urlencoded; charset=UTF-8",
                "--data-urlencode", "xmlValue=" + encoded,
                "-o", part,
                "-w", "%{http_code} %{size_download}",
                BASE + path,
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 30)
            if proc.returncode != 0:
                raise EcosqError((proc.stderr or "").strip()[:300])
            fields = (proc.stdout or "").split()
            http_code = fields[0] if fields else ""
            size = int(fields[1]) if len(fields) > 1 else 0
            if http_code != "200" or size < 100 or not os.path.exists(part):
                raise EcosqError("HTTP {} / {} bytes".format(http_code, size))
            os.replace(part, out_path)
            return size, "application/download"
        except Exception as exc:
            last_error = exc
            if os.path.exists(part):
                try:
                    os.remove(part)
                except OSError:
                    pass
            if attempt < retries:
                time.sleep(2 * attempt)
    raise EcosqError("{} 다운로드 실패: {}".format(path, last_error))


def list_posts(board):
    """게시판 목록을 전부 가져온다. 최신 글이 앞에 온다."""
    if board == BOARD_EPD:
        payload = {
            "dma_SearchMap": {"TMPLT_NO": board, "SRCH_SE_CD": "3", "PST_TTL": ""},
            "dma_Onpage": {"PAGING_FIRST_INDEX": 0, "PAGING_LAST_INDEX": 500},
        }
        result = _post_json("/cer/ic/oh/610/selectCertPrdctList.do", payload)
        return result.get("dlt_Bbs") or []
    if board in (BOARD_LABEL, BOARD_LABEL_CANCEL):
        payload = {"dma_SearchMap": {
            "TMPLT_NO": board,
            "TWDCVLN_TASK_SE_CD": TASK_SE_CD,
            "TWDCVLN_BBS_LCLSF_CD": BBS_LCLSF_CD,
            "RECSROOM_MCLSF_CD": "",
            "SRCH_CONDT": "00",
            "SRCH_CONDT_CN": "",
            "PAGING_FIRST_INDEX": "0",
            "PAGING_LAST_INDEX": "500",
        }}
        result = _post_json("/cer/ic/oa/170/selectRefList.do", payload)
        return result.get("dlt_RefList") or []
    raise ValueError("알 수 없는 게시판: {}".format(board))


def fetch_detail(board, bbs_sn):
    """게시글 상세와 첨부파일 메타데이터를 가져온다."""
    if board == BOARD_EPD:
        result = _post_json("/cer/ic/oh/610/selectCertPrdctInfo.do", {
            "dma_SearchMap": {"TMPLT_NO": board, "BBS_SN": str(bbs_sn)}})
    elif board in (BOARD_LABEL, BOARD_LABEL_CANCEL):
        result = _post_json("/com/nn/oe/100/selectRefInfo.do", {
            "dma_searchMap": {
                "TMPLT_NO": board,
                "BBS_SN": str(bbs_sn),
                "TWDCVLN_TASK_SE_CD": TASK_SE_CD,
                "TWDCVLN_BBS_LCLSF_CD": BBS_LCLSF_CD,
            }})
    else:
        raise ValueError("알 수 없는 게시판: {}".format(board))
    return {
        "info": result.get("dma_InputData") or {},
        "files": result.get("dlt_AttacheFileInfo") or [],
    }


def download_attachment(board, file_info, out_path, timeout=900):
    """게시글 첨부파일 1개를 내려받는다."""
    if board == BOARD_EPD:
        payload = {
            "dtlFile": [{
                "FILE_PATH_NM": file_info.get("FILE_PATH_NM"),
                "ATCH_FILE_NM": file_info.get("ATCH_FILE_NM"),
                "ORGNL_FILE_NM": file_info.get("ORGNL_FILE_NM"),
            }],
            "callback": "com.commonfileDownloadCallback",
        }
        if os.path.exists(CURL):
            return _curl_download("/com/zz/920/downloadFile.do", payload, out_path, timeout)
        return _post_download("/com/zz/920/downloadFile.do", payload, out_path, timeout)
    payload = {
        "ATCH_FILE_SN": file_info["ATCH_FILE_SN"],
        "FILE_SN": str(file_info.get("FILE_SN") or "1"),
        "DOWN_TYPE": "S",
        "callback": "com.commonfileDownloadCallback",
    }
    if os.path.exists(CURL):
        return _curl_download("/com/zz/920/downloadFileById.do", payload, out_path, timeout)
    return _post_download("/com/zz/920/downloadFileById.do", payload, out_path, timeout)
