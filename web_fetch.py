# -*- coding: utf-8 -*-
"""사용자가 지정한 URL 1개만 읽는다. 링크 탐색·사이트 크롤링은 하지 않는다.

- http/https만 허용
- localhost·사설 IP·메타데이터 주소 차단
- robots.txt 준수
- HTML 10MB, 파일 20MB, 텍스트 200,000자 제한
- HTML은 본문·표를 텍스트로 추출
- URL이 PDF/DOCX/XLSX/이미지를 직접 가리키면 그 파일만 읽음
- HTML 페이지에 같은 호스트의 카탈로그 다운로드(PDF/ZIP) 링크가 있으면
  그 파일을 우선해 읽는다 (이미지 뷰어형 e-catalog 대응)
- 다운로드 파일이 없는 이미지 뷰어(data-pages 목록)는 페이지 이미지를
  OCR로 읽는다. 예상 시간이 2분을 넘으면 경고하고 예산 안에서만 읽는다
"""

import html as _html_lib
import io
import ipaddress
import json
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import input_readers
import job_control

UA = "GreenwashResearch/0.1 (SeoulTech academic project; kth@g.seoultech.ac.kr)"
TIMEOUT = 20
HTML_LIMIT = 10 * 1024 * 1024
FILE_LIMIT = 20 * 1024 * 1024
ROBOTS_LIMIT = 200 * 1024
MAX_URL_LENGTH = 2000
VIEWER_PAGE_LIMIT = 20
VIEWER_TOTAL_BYTES = 32 * 1024 * 1024
# NAS(J1900) OCR 실측 기준: 페이지 1장당 직렬 약 32초, workers로 나눠 계산한다.
VIEWER_TIME_BUDGET_SECONDS = 120
VIEWER_SECONDS_PER_PAGE_SERIAL = 32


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


def _download_candidates(html_text, base_url):
    """HTML에서 같은 호스트의 PDF/ZIP 다운로드 링크를 우선순위순으로 찾는다."""
    base_host = urllib.parse.urlsplit(base_url).netloc.lower()
    found = []
    for tag in re.findall(r"<a\b[^>]*>", html_text or "", flags=re.I):
        m = re.search(r"href\s*=\s*[\"']([^\"']+)[\"']", tag, flags=re.I)
        if not m:
            continue
        href = _html_lib.unescape(m.group(1).strip())
        absolute = urllib.parse.urljoin(base_url, href)
        parts = urllib.parse.urlsplit(absolute)
        if parts.netloc.lower() != base_host:
            continue
        path = parts.path.lower()
        if path.endswith(".zip"):
            kind_rank = 0
        elif path.endswith(".pdf"):
            kind_rank = 1
        else:
            continue
        download_rank = 0 if re.search(r"\bdownload\b", tag, flags=re.I) else 1
        found.append((download_rank, kind_rank, absolute))
    found.sort(key=lambda item: (item[0], item[1]))
    out = []
    for _, _, url in found:
        if url not in out:
            out.append(url)
    return out


def _extract_zip_pdfs(raw):
    """ZIP 안의 PDF들만 읽어 텍스트를 합친다. ZIP 폭탄 방지를 위해 용량을 제한한다."""
    try:
        book = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        raise WebFetchError("url_invalid", "ZIP 파일을 열지 못했습니다.")
    with book:
        infos = [i for i in book.infolist()
                 if not i.is_dir() and i.filename.lower().endswith(".pdf")]
        if not infos:
            raise WebFetchError("url_no_text", "ZIP 안에 읽을 PDF가 없습니다.")
        if sum(i.file_size for i in infos) > 64 * 1024 * 1024:
            raise WebFetchError("url_too_large", "ZIP 안의 PDF 용량이 너무 큽니다.")
        texts = []
        warnings = []
        for info in sorted(infos, key=lambda i: i.filename):
            part = input_readers.extract_any(
                book.read(info.filename), filename=info.filename,
                content_type="application/pdf", allow_ocr=True)
            texts.append(part.get("text") or "")
            warnings.extend(part.get("warnings") or [])
    text = "\n\n".join(t for t in texts if t)
    truncated = len(text) > 200000
    return {
        "text": text[:200000],
        "title": infos[0].filename,
        "method": "zip-pdf",
        "truncated": truncated,
        "warnings": warnings,
    }


def _try_linked_file(html_text, base_url, allow_private=False):
    """페이지의 카탈로그 다운로드 링크(PDF/ZIP)를 읽어 본다. 실패하면 None."""
    for candidate in _download_candidates(html_text, base_url)[:3]:
        try:
            _check_robots(candidate, allow_private)
            raw, final_url, content_type = _open_url(candidate, FILE_LIMIT, allow_private)
        except WebFetchError:
            continue
        try:
            if raw[:2] == b"PK" or candidate.lower().split("?")[0].endswith(".zip"):
                info = _extract_zip_pdfs(raw)
            else:
                info = input_readers.extract_any(
                    raw, filename=_filename_from_url(final_url, content_type),
                    content_type=content_type, allow_ocr=True)
        except (WebFetchError, input_readers.InputError):
            continue
        if (info.get("text") or "").strip():
            return info, final_url, raw
    return None


def _viewer_image_urls(html_text, base_url):
    """data-pages류 JSON 목록에 든 뷰어 페이지 이미지 URL을 찾는다 (같은 호스트만)."""
    base_host = urllib.parse.urlsplit(base_url).netloc.lower()
    out = []
    for attr in ("data-pages", "data-page-images", "data-images"):
        pattern = attr + r"""\s*=\s*"([^"]*)\"""" + "|" + attr + r"""\s*=\s*'([^']*)'"""
        for match in re.finditer(pattern, html_text or "", flags=re.I):
            raw_list = match.group(1) or match.group(2) or ""
            try:
                parsed = json.loads(_html_lib.unescape(raw_list))
            except Exception:
                continue
            if not isinstance(parsed, list):
                continue
            for item in parsed:
                if not isinstance(item, str) or not item.strip():
                    continue
                absolute = urllib.parse.urljoin(base_url, _html_lib.unescape(item.strip()))
                parts = urllib.parse.urlsplit(absolute)
                if parts.netloc.lower() != base_host:
                    continue
                if not parts.path.lower().endswith(
                        (".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp")):
                    continue
                if absolute not in out:
                    out.append(absolute)
    return out


def _ocr_workers():
    try:
        value = int(os.environ.get("GREENWASH_OCR_WORKERS", "2"))
    except (TypeError, ValueError):
        value = 2
    return max(1, min(4, value))


def _itoast_viewer_image_urls(html_text, base_url, allow_private=False):
    """국내 전자카탈로그에서 널리 쓰이는 iToast(toast.preload.js) 뷰어의 project.json에서 페이지 이미지 URL을 추출한다."""
    if not html_text or ("toast.preload.js" not in html_text and "toast/toast" not in html_text):
        return []
    base_dir = base_url if base_url.endswith("/") else base_url.rsplit("/", 1)[0] + "/"
    proj_url = urllib.parse.urljoin(base_dir, "project.json")
    try:
        raw, _final, _ct = _open_url(proj_url, HTML_LIMIT, allow_private)
        proj = json.loads(raw.decode("utf-8", errors="replace"))
    except Exception:
        return []
    if not isinstance(proj, dict) or not isinstance(proj.get("pages"), list):
        return []
    base_host = urllib.parse.urlsplit(base_url).netloc.lower()
    out = []
    for page in proj["pages"]:
        if not isinstance(page, dict):
            continue
        bg = page.get("background")
        if not isinstance(bg, dict):
            continue
        u = str(bg.get("url") or "").strip()
        if not u:
            continue
        u = u.replace("{ASSETS_DIR}", "assets/")
        absolute = urllib.parse.urljoin(base_dir, u)
        parts = urllib.parse.urlsplit(absolute)
        if parts.netloc.lower() != base_host:
            continue
        if not parts.path.lower().endswith(
                (".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp")):
            continue
        if absolute not in out:
            out.append(absolute)
    return out


def _try_viewer_images(html_text, base_url, allow_private=False):
    """다운로드 파일이 없는 이미지 뷰어 페이지를 페이지별로 OCR해 읽는다.

    반환: (info, first_url, total_bytes) 또는 None.
    예상 시간이 2분 예산을 넘으면 경고하고 예산 안의 쪽수만 읽는다.
    총 용량은 VIEWER_TOTAL_BYTES로 제한한다.
    """
    urls = _viewer_image_urls(html_text, base_url)
    if not urls:
        urls = _itoast_viewer_image_urls(html_text, base_url, allow_private=allow_private)
    if not urls:
        return None
    lines, _warning = _robots_lines(base_url, allow_private)
    if lines is None:
        return None
    parser = None
    if lines:
        parser = urllib.robotparser.RobotFileParser()
        parser.set_url(urllib.parse.urljoin(base_url, "/robots.txt"))
        parser.parse(lines)

    workers = _ocr_workers()
    allowed = min(VIEWER_PAGE_LIMIT, max(
        1, int(VIEWER_TIME_BUDGET_SECONDS * workers / VIEWER_SECONDS_PER_PAGE_SERIAL)))
    target_urls = urls[:allowed]

    downloaded = []
    total_bytes = 0
    for image_url in target_urls:
        if parser is not None and not parser.can_fetch(UA, image_url):
            continue
        job_control.raise_if_cancelled()
        if total_bytes >= VIEWER_TOTAL_BYTES:
            break
        try:
            raw, final_url, content_type = _open_url(image_url, FILE_LIMIT, allow_private)
        except WebFetchError:
            continue
        total_bytes += len(raw)
        downloaded.append((raw, final_url, content_type))

    job_id = job_control.current_job()

    def _ocr_one(item):
        raw, final_url, content_type = item
        if job_id:
            # 워커 스레드에서도 취소를 감지하도록 스레드 로컬에 job을 등록한다.
            job_control.start(job_id)
        try:
            part = input_readers.extract_any(
                raw, filename=_filename_from_url(final_url, content_type),
                content_type=content_type, allow_ocr=True)
        except input_readers.InputError:
            return "", []
        return (part.get("text") or "").strip(), (part.get("warnings") or [])

    texts = []
    warnings = []
    used = 0
    if downloaded:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            for text, part_warnings in executor.map(_ocr_one, downloaded):
                job_control.raise_if_cancelled()
                if text:
                    texts.append(text)
                    used += 1
                    for w in part_warnings:
                        if w not in warnings:
                            warnings.append(w)
    if not texts:
        return None
    full = "\n\n".join(texts)
    truncated = len(full) > 200000 or len(urls) > allowed or used < len(downloaded)
    if len(urls) > allowed:
        warnings.append(
            "페이지가 많아 분석에 2분이 넘을 것으로 예상되어 앞 {}쪽만 OCR로 읽었습니다. "
            "전체 카탈로그가 필요하면 PDF 다운로드나 파일 업로드를 이용해 주세요.".format(allowed))
    else:
        warnings.append("이미지 뷰어 페이지를 OCR로 읽었습니다. 인식 오류가 있을 수 있습니다.")
    info = {
        "text": full[:200000],
        "title": "",
        "method": "viewer-images-ocr",
        "truncated": truncated,
        "warnings": warnings,
    }
    return info, urls[0], total_bytes


def fetch_url(url, allow_private=False):
    """URL 1개 → 추출 텍스트. 같은 호스트의 카탈로그 다운로드 파일까지만 읽는다."""
    validate_url(url, allow_private)
    warnings = _check_robots(url, allow_private)

    raw, final_url, content_type = _open_url(url, FILE_LIMIT, allow_private)
    is_html = raw[:4] != b"%PDF" and (
        "text/html" in content_type
        or final_url.lower().split("?")[0].endswith((".html", ".htm")))
    if is_html and len(raw) > HTML_LIMIT:
        raise WebFetchError("url_too_large", "HTML 페이지가 너무 큽니다.")

    name = _filename_from_url(final_url, content_type)
    is_zip = raw[:2] == b"PK" and (
        content_type == "application/zip"
        or final_url.lower().split("?")[0].endswith(".zip"))
    linked_source = None
    try:
        if is_zip:
            info = _extract_zip_pdfs(raw)
        elif is_html:
            info = input_readers.extract_html_bytes(raw)
            html_text = (info.get("text") or "")
            page_html = raw.decode("utf-8", errors="ignore")
            linked = _try_linked_file(page_html, final_url, allow_private)
            if linked is None:
                linked = _try_viewer_images(page_html, final_url, allow_private)
            if linked is not None:
                linked_info, linked_url, linked_raw = linked
                linked_bytes = linked_raw if isinstance(linked_raw, int) else len(linked_raw)
                linked_text = linked_info.get("text") or ""
                if len(linked_text) > len(html_text) or len(html_text) < 2000:
                    linked_source = {"url": linked_url, "type": linked_info.get("method") or "file",
                                     "bytes": linked_bytes}
                    if not (linked_info.get("title") or ""):
                        linked_info["title"] = info.get("title") or ""
                    linked_info["method"] = "html+" + (linked_info.get("method") or "file")
                    info = linked_info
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

    title = urllib.parse.unquote(info.get("title") or "")
    if not title:
        title = urllib.parse.unquote(
            urllib.parse.urlsplit(final_url).path.rsplit("/", 1)[-1]) or final_url
    warnings.extend(info.get("warnings") or [])
    method = info.get("method") or ("html" if is_html else "file")
    sources = [{"url": final_url, "type": method, "bytes": len(raw)}]
    total_bytes = len(raw)
    if linked_source is not None:
        sources.append(linked_source)
        total_bytes += linked_source["bytes"]
    return {
        "url": url,
        "final_url": final_url,
        "title": title,
        "text": text,
        "method": method,
        "content_type": content_type,
        "bytes": total_bytes,
        "chars": len(text),
        "truncated": bool(info.get("truncated")),
        "warnings": warnings,
        "sources": sources,
        "fetched_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
    }
