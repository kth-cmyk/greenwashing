# -*- coding: utf-8 -*-
"""사용자가 지정한 URL 1개만 읽는다. 링크 탐색·사이트 크롤링은 하지 않는다.

- http/https만 허용
- localhost·사설 IP·메타데이터 주소 차단
- robots.txt 준수
- HTML 10MB, 파일 20MB, 텍스트 200,000자 제한
- HTML은 본문·표를 텍스트로 추출
- URL이 PDF/DOCX/XLSX/이미지를 직접 가리키면 그 파일만 읽음
"""

import ipaddress
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from datetime import datetime

import input_readers

UA = "GreenwashResearch/0.1 (SeoulTech academic project; kth@g.seoultech.ac.kr)"
TIMEOUT = 20
HTML_LIMIT = 10 * 1024 * 1024
FILE_LIMIT = 20 * 1024 * 1024
ROBOTS_LIMIT = 200 * 1024
MAX_URL_LENGTH = 2000


class WebFetchError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    def as_dict(self):
        return {"code": self.code, "error": self.message}


def _is_blocked_ip(value):
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return True
    return not ip.is_global


def _validate_host(host, port, allow_private):
    if not host:
        raise WebFetchError("url_invalid", "URL에 호스트가 없습니다.")
    host = host.strip().lower().rstrip(".")
    if host in ("localhost", "localhost.localdomain") or host.endswith(".localhost"):
        if not allow_private:
            raise WebFetchError("url_blocked", "localhost 주소는 읽을 수 없습니다.")
    if host in ("metadata.google.internal", "metadata", "instance-data"):
        raise WebFetchError("url_blocked", "클라우드 메타데이터 주소는 읽을 수 없습니다.")
    if allow_private:
        return
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
        if _is_blocked_ip(str(literal)):
            raise WebFetchError("url_blocked", "사설 IP 주소는 읽을 수 없습니다.")
        return
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise WebFetchError("url_invalid", "주소를 찾을 수 없습니다: {}".format(host))
    for info in infos:
        address = info[4][0]
        if _is_blocked_ip(address):
            raise WebFetchError(
                "url_blocked",
                "사설 IP로 연결되는 주소는 읽을 수 없습니다: {}".format(host))


def validate_url(url, allow_private=False):
    url = (url or "").strip()
    if not url:
        raise WebFetchError("url_invalid", "URL을 입력해 주세요.")
    if len(url) > MAX_URL_LENGTH:
        raise WebFetchError("url_invalid", "URL이 너무 깁니다.")
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        raise WebFetchError("url_invalid", "URL 형식이 올바르지 않습니다.")
    if parts.scheme.lower() not in ("http", "https"):
        raise WebFetchError("url_invalid", "http 또는 https 주소만 지원합니다.")
    if parts.username or parts.password:
        raise WebFetchError("url_invalid", "아이디·비밀번호가 포함된 URL은 지원하지 않습니다.")
    try:
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError:
        raise WebFetchError("url_invalid", "URL 포트가 올바르지 않습니다.")
    _validate_host(parts.hostname, port, allow_private)
    return url


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_private=False):
        self.allow_private = allow_private

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_url(newurl, self.allow_private)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_url(url, limit, allow_private=False, timeout=TIMEOUT):
    validate_url(url, allow_private)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _SafeRedirectHandler(allow_private))
    request = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/pdf,"
                  "application/vnd.openxmlformats-officedocument.wordprocessingml.document,"
                  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,"
                  "image/*,text/plain;q=0.8,*/*;q=0.5",
        "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
        "Accept-Encoding": "identity",
    })
    try:
        response = opener.open(request, timeout=timeout)
    except urllib.error.HTTPError as error:
        if error.code in (401, 403, 429):
            raise WebFetchError("url_blocked", "사이트가 요청을 거부했습니다 (HTTP {}).".format(error.code))
        if error.code == 404:
            raise WebFetchError("url_invalid", "페이지를 찾을 수 없습니다 (HTTP 404).")
        raise WebFetchError("url_invalid", "페이지 요청에 실패했습니다 (HTTP {}).".format(error.code))
    except socket.timeout:
        raise WebFetchError("url_timeout", "페이지 응답 시간이 초과되었습니다.")
    except urllib.error.URLError as error:
        reason = getattr(error, "reason", error)
        if isinstance(reason, socket.timeout):
            raise WebFetchError("url_timeout", "페이지 응답 시간이 초과되었습니다.")
        raise WebFetchError("url_invalid", "페이지에 연결할 수 없습니다: {}".format(reason))
    except Exception as error:
        raise WebFetchError("url_invalid", "페이지 요청에 실패했습니다: {}".format(error))

    final_url = response.geturl()
    try:
        validate_url(final_url, allow_private)
    except WebFetchError:
        response.close()
        raise
    content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    try:
        raw = response.read(limit + 1)
    except socket.timeout:
        raise WebFetchError("url_timeout", "페이지 본문을 읽는 시간이 초과되었습니다.")
    except Exception as error:
        raise WebFetchError("url_invalid", "페이지 본문을 읽지 못했습니다: {}".format(error))
    finally:
        response.close()
    if len(raw) > limit:
        raise WebFetchError("url_too_large", "페이지가 너무 큽니다.")
    return raw, final_url, content_type


def _robots_lines(url, allow_private=False):
    parts = urllib.parse.urlsplit(url)
    robots_url = "{}://{}/robots.txt".format(parts.scheme, parts.netloc)
    request = urllib.request.Request(robots_url, headers={
        "User-Agent": UA, "Accept": "text/plain,*/*;q=0.5",
        "Accept-Encoding": "identity"})
    try:
        validate_url(robots_url, allow_private)
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _SafeRedirectHandler(allow_private))
        with opener.open(request, timeout=10) as response:
            raw = response.read(ROBOTS_LIMIT + 1)
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            return None, "robots.txt 접근이 거부되었습니다 (HTTP {}).".format(error.code)
        return [], ""
    except Exception as error:
        return [], "robots.txt를 확인하지 못했습니다: {}".format(error)
    if len(raw) > ROBOTS_LIMIT:
        raw = raw[:ROBOTS_LIMIT]
    text = raw.decode("utf-8", errors="ignore")
    return text.splitlines(), ""


def _check_robots(url, allow_private=False):
    lines, warning = _robots_lines(url, allow_private)
    if lines is None:
        raise WebFetchError("url_blocked", warning)
    if not lines:
        return [warning] if warning else []
    parser = urllib.robotparser.RobotFileParser()
    parser.set_url(urllib.parse.urljoin(url, "/robots.txt"))
    parser.parse(lines)
    if not parser.can_fetch(UA, url):
        raise WebFetchError("url_blocked", "robots.txt에서 이 페이지 수집을 허용하지 않습니다.")
    return [warning] if warning else []


def _filename_from_url(url, content_type=""):
    path = urllib.parse.urlsplit(url).path
    name = os.path.basename(path)
    if not name:
        return ""
    if "." in name:
        return name
    if "html" in content_type:
        return name + ".html"
    return name


def fetch_url(url, allow_private=False):
    """URL 1개 → 추출 텍스트. 링크를 따라가지 않는다."""
    validate_url(url, allow_private)
    warnings = _check_robots(url, allow_private)

    raw, final_url, content_type = _open_url(url, FILE_LIMIT, allow_private)
    is_html = raw[:4] != b"%PDF" and (
        "text/html" in content_type
        or final_url.lower().split("?")[0].endswith((".html", ".htm")))
    if is_html and len(raw) > HTML_LIMIT:
        raise WebFetchError("url_too_large", "HTML 페이지가 너무 큽니다.")

    name = _filename_from_url(final_url, content_type)
    try:
        if is_html:
            info = input_readers.extract_html_bytes(raw)
        else:
            info = input_readers.extract_any(
                raw, filename=name, content_type=content_type, allow_ocr=True)
    except input_readers.InputError as error:
        code = error.code
        if code == "no_text" and is_html:
            code = "url_no_text"
        raise WebFetchError(code, error.message)

    text = info.get("text") or ""
    if not text.strip():
        if is_html:
            raise WebFetchError(
                "url_js_required",
                "정적 HTML에서 본문을 찾지 못했습니다. JavaScript로만 표시되는 페이지일 수 있습니다.")
        raise WebFetchError("url_no_text", "페이지에서 텍스트를 찾지 못했습니다.")

    title = info.get("title") or ""
    if not title:
        title = urllib.parse.urlsplit(final_url).path.rsplit("/", 1)[-1] or final_url
    warnings.extend(info.get("warnings") or [])
    method = info.get("method") or ("html" if is_html else "file")
    return {
        "url": url,
        "final_url": final_url,
        "title": title,
        "text": text,
        "method": method,
        "content_type": content_type,
        "bytes": len(raw),
        "chars": len(text),
        "truncated": bool(info.get("truncated")),
        "warnings": warnings,
        "sources": [{"url": final_url, "type": method, "bytes": len(raw)}],
        "fetched_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
    }
