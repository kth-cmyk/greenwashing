# -*- coding: utf-8 -*-
"""
api.py — 그린워싱 검증 REST API 서버 (Flask)

엔드포인트
  GET  /api/health                  서버 상태
  POST /api/verify                  카탈로그 검증 (파일 업로드 또는 텍스트)
  POST /api/fetch-url               사용자가 지정한 URL 1개에서 검증 텍스트 추출
  GET  /api/products/search?q=      제품 검색 (scheme, status, cert_no 필터)
  GET  /api/products/<id>           제품 상세 (인증/가격/탄소)
  GET  /api/stats                   DB 통계
  GET  /api/sources                 수집 채널별 기준일·수집일시·반영일시·상태
  GET  /api/certifications          인증 목록 검색 (q, scope, attribute, support)
  GET  /api/coverage                인증 커버리지
  GET  /api/accuracy                정확도 평가 리포트

실행: python api.py  (기본 포트 5000)
"""

import os
import sys

# 포터블(embeddable) 파이썬은 스크립트 폴더를 sys.path에 넣지 않으므로 직접 보장
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import html
import io
import re
import sqlite3
import threading
import time
import uuid
from collections import deque

from flask import Flask, request, jsonify
from flask_cors import CORS

import coverage as coverage_data
import engine
import ingest_config as ingest
import input_readers
import job_control
import job_queue as job_store_module
import ml_detector
import product_categories
import taxonomy
import web_fetch

app = Flask(__name__)
CORS(app)  # Java(Spring) 등 다른 출처에서의 호출 허용

DB_PATH = engine.DB_PATH
CON_TIMEOUT = 60  # PDF 추출 등 쓰기 작업과 충돌 방지용 대기(초)


def connect():
    return sqlite3.connect(DB_PATH, timeout=CON_TIMEOUT)


def request_job_id():
    return (request.headers.get("X-Job-Id") or request.form.get("jobId") or "").strip()


def cancelled_response():
    return jsonify({"code": "cancelled", "error": "처리 취소됨"}), 499


@app.route("/api/jobs/<job_id>/cancel", methods=["POST"])
def cancel_job(job_id):
    """브라우저의 취소 요청. 대기 중이면 큐에서도 제거한다."""
    job_store.cancel(job_id)
    return jsonify({"cancelled": True, "job_id": job_id})


def read_upload():
    """업로드 파일(및 text 파라미터)에서 검증용 텍스트를 읽는다.

    반환: (text, extra) — extra에는 추출 방법·글자 수·경고가 담긴다.
    텍스트를 만들 수 없으면 (None, {"code","message"}) 를 돌려준다.
    """
    if "file" in request.files:
        f = request.files["file"]
        raw = f.read()
        name = f.filename or ""
        allow_ocr = request.args.get("ocr", "1") != "0"
        try:
            info = input_readers.extract_any(
                raw, filename=name, content_type=f.mimetype or "",
                allow_ocr=allow_ocr)
        except input_readers.InputError as error:
            return None, {"code": error.code, "message": error.message}
        extra = {key: value for key, value in info.items() if key != "text"}
        return info["text"], extra
    text = request.form.get("text", "")
    if text:
        return text, {}
    data = request.get_json(silent=True) or {}
    return data.get("text", ""), {}


def attach_ml_candidates(result, text):
    """ML 모호 수사 후보를 결과에 붙인다. 실패해도 검증 결과를 깨지 않는다."""
    try:
        result["ml_candidates"] = ml_detector.detect(text)
    except Exception as exc:
        result["ml_candidates"] = {
            "enabled": False, "threshold": 0.5, "candidate_count": 0,
            "candidates": [], "note": "ML 후보 탐지 실패: %s" % exc,
        }
    return result


def run_verification(raw, filename="", content_type="", allow_ocr=True):
    """파일 바이트 1건을 추출·검증한다. 대기열 작업과 동기 API가 함께 쓴다."""
    try:
        info = input_readers.extract_any(
            raw, filename=filename, content_type=content_type,
            allow_ocr=allow_ocr)
    except input_readers.InputError as error:
        return {"ok": False, "code": error.code, "message": error.message}
    text = info.get("text") or ""
    if not text.strip():
        return {"ok": False, "code": "no_text",
                "message": "검증할 텍스트가 없습니다. file 또는 text를 보내세요."}
    job_control.raise_if_cancelled()
    result = attach_ml_candidates(
        engine.verify_text(text, page_texts=info.get("page_texts")), text)
    result["_text"] = text
    job_control.raise_if_cancelled()
    extra = {key: value for key, value in info.items() if key not in ("text", "page_texts")}
    if extra:
        result["extract"] = extra
    return {"ok": True, "result": result}


def process_job(job_id, input_path, filename, allow_ocr, content_type):
    """대기열 워커가 호출하는 실제 검증 함수."""
    job_control.start(job_id)
    try:
        with open(input_path, "rb") as handle:
            raw = handle.read()
        return run_verification(raw, filename, content_type, allow_ocr)
    finally:
        job_control.finish(job_id)


JOB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "jobs")
job_store = job_store_module.JobQueue(process_job, JOB_DIR)
JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


@app.route("/api/jobs", methods=["POST"])
def create_job():
    """검증 작업을 대기열에 넣고 즉시 작업 ID를 돌려준다."""
    job_id = request_job_id() or str(uuid.uuid4())
    if not JOB_ID_RE.match(job_id):
        return jsonify({"code": "bad_job_id", "error": "잘못된 작업 ID입니다."}), 400
    upload = request.files.get("file")
    if upload is None:
        return jsonify({"code": "no_file", "error": "파일이 없습니다."}), 400
    raw = upload.read()
    if not raw:
        return jsonify({"code": "no_file", "error": "빈 파일입니다."}), 400
    if len(raw) > 120 * 1024 * 1024:
        return jsonify({"code": "pdf_too_large",
                        "error": "파일이 너무 큽니다. 최대 120MB까지 업로드할 수 있습니다."}), 413
    allow_ocr = request.args.get("ocr", "1") != "0"
    try:
        info = job_store.submit(
            job_id, raw, upload.filename or "", allow_ocr,
            upload.mimetype or "")
    except job_store_module.QueueFull:
        return jsonify({
            "code": "queue_full",
            "error": "대기실이 가득 찼습니다. 잠시 후 다시 시도해 주세요.",
        }), 429
    return jsonify(info), 202


@app.route("/api/jobs/<job_id>", methods=["GET"])
def job_status_api(job_id):
    if not JOB_ID_RE.match(job_id):
        return jsonify({"code": "bad_job_id", "error": "잘못된 작업 ID입니다."}), 400
    info = job_store.status(job_id)
    if info is None:
        return jsonify({"code": "job_not_found",
                        "error": "작업을 찾을 수 없습니다. 보관 시간이 지났을 수 있습니다."}), 404
    if info.get("status") == "running":
        prog = job_control.get_progress(job_id)
        if prog:
            info = dict(info)
            info["progress"] = prog
    return jsonify(info)


@app.route("/api/progress/<job_id>", methods=["GET"])
def job_progress_api(job_id):
    """URL 읽기·OCR 등 동기 요청의 실시간 페이지 진행률을 돌려준다."""
    if not JOB_ID_RE.match(job_id):
        return jsonify({"stage": "idle", "done": 0, "total": 0, "message": ""})
    prog = job_control.get_progress(job_id)
    if not prog:
        return jsonify({"stage": "idle", "done": 0, "total": 0, "message": ""})
    return jsonify(prog)


@app.route("/api/jobs/<job_id>/result", methods=["GET"])
def job_result_api(job_id):
    if not JOB_ID_RE.match(job_id):
        return jsonify({"code": "bad_job_id", "error": "잘못된 작업 ID입니다."}), 400
    info = job_store.result(job_id)
    if info is None:
        return jsonify({"code": "job_not_found",
                        "error": "결과를 찾을 수 없습니다. 보관 시간이 지났을 수 있습니다."}), 404
    if info["status"] in ("waiting", "running"):
        return jsonify({"code": "job_not_ready", "error": "아직 처리가 끝나지 않았습니다.",
                        "status": info["status"]}), 409
    return jsonify(info)


@app.route("/api/jobs/<job_id>/review", methods=["POST"])
def job_review_api(job_id):
    if not JOB_ID_RE.match(job_id):
        return jsonify({"code": "bad_job_id", "error": "잘못된 작업 ID입니다."}), 400
    data = request.get_json(silent=True) or {}
    try:
        result = job_store.review(
            job_id,
            data.get("reviewer", ""),
            data.get("comment", ""),
            data.get("decisions") or {},
        )
    except ValueError as error:
        return jsonify({"code": "review_invalid", "error": str(error)}), 400
    except job_store_module.ReviewNotReady as error:
        return jsonify({"code": "job_not_ready", "error": str(error)}), 409
    if result is None:
        return jsonify({"code": "job_not_found",
                        "error": "작업을 찾을 수 없습니다. 보관 시간이 지났을 수 있습니다."}), 404
    return jsonify(result)


_FETCH_SEMAPHORE = threading.BoundedSemaphore(1)
_FETCH_TIMES = {}
_FETCH_RATE_LIMIT = 10
_FETCH_RATE_WINDOW = 60


def _fetch_client_key():
    forwarded = (request.headers.get("X-Forwarded-For") or "").strip()
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def _fetch_rate_limited(key):
    now = time.time()
    dq = _FETCH_TIMES.setdefault(key, deque())
    while dq and dq[0] <= now - _FETCH_RATE_WINDOW:
        dq.popleft()
    if len(_FETCH_TIMES) > 10000:
        for stale in [k for k, v in _FETCH_TIMES.items()
                      if not v or v[-1] <= now - _FETCH_RATE_WINDOW]:
            _FETCH_TIMES.pop(stale, None)
    if len(dq) >= _FETCH_RATE_LIMIT:
        return True
    dq.append(now)
    return False


@app.route("/api/jobs/<job_id>/rejudge", methods=["POST"])
def job_rejudge_api(job_id):
    """사용자가 선택한 제품으로 보관된 텍스트를 다시 판정한다."""
    if not JOB_ID_RE.match(job_id):
        return jsonify({"code": "bad_job_id", "error": "잘못된 작업 ID입니다."}), 400
    data = request.get_json(silent=True) or {}
    try:
        product_id = int(data.get("product_id"))
    except (TypeError, ValueError):
        return jsonify({"code": "product_id_required",
                        "error": "제품 ID가 필요합니다."}), 400
    text = job_store.get_text(job_id)
    if text is None:
        return jsonify({"code": "text_expired",
                        "error": "문서 텍스트가 없어 다시 판정할 수 없습니다. 파일을 다시 올려주세요."}), 404
    db = engine.DB()
    try:
        row = db.con.execute(
            "SELECT id FROM products WHERE id = ?", (product_id,)).fetchone()
        if row is None:
            return jsonify({"code": "product_not_found",
                            "error": "선택한 제품을 찾을 수 없습니다."}), 404
        result = attach_ml_candidates(
            engine.verify_text(text, db=db, forced_product_id=product_id), text)
    finally:
        db.con.close()
    result.pop("_text", None)
    if not job_store.replace_result(job_id, result):
        return jsonify({"code": "job_not_found",
                        "error": "작업을 찾을 수 없습니다."}), 404
    info = job_store.status(job_id) or {}
    return jsonify({"job_id": job_id, "status": "done",
                    "filename": info.get("filename", ""), "result": result})


@app.route("/api/fetch-url", methods=["POST"])
def fetch_url_api():
    """사용자가 지정한 URL 1개만 읽는다. 링크 탐색은 하지 않는다.

    동시 실행은 1건으로 제한하고, 같은 클라이언트의 요청 빈도도 제한한다.
    """
    if not _FETCH_SEMAPHORE.acquire(blocking=False):
        return jsonify({"code": "url_busy",
                        "error": "다른 URL을 읽는 중입니다. 끝나거나 취소한 뒤 다시 시도해 주세요."}), 429
    try:
        if _fetch_rate_limited(_fetch_client_key()):
            return jsonify({"code": "url_rate_limited",
                            "error": "너무 자주 요청했습니다. 1분 후 다시 시도해 주세요."}), 429
        data = request.get_json(silent=True) or request.form
        url = str(data.get("url") or "").strip()
        if not url:
            return jsonify({"code": "url_invalid", "error": "URL을 입력해 주세요."}), 400
        job_id = request_job_id()
        job_control.start(job_id)
        job_control.set_progress(job_id, "fetch", 0, 0, "URL 문서를 내려받는 중입니다.")
        try:
            result = web_fetch.fetch_url(url)
            job_control.raise_if_cancelled()
            return jsonify(result)
        except job_control.Cancelled:
            return cancelled_response()
        except web_fetch.WebFetchError as error:
            return jsonify(error.as_dict()), error.status
        except Exception as error:
            return jsonify({"code": "url_error",
                            "error": "페이지를 읽는 중 오류가 발생했습니다: {}".format(error)}), 500
        finally:
            job_control.finish(job_id)
    finally:
        _FETCH_SEMAPHORE.release()


@app.route("/api/health", methods=["GET"])
def health():
    try:
        con = connect()
        n = con.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        con.close()
        return jsonify({"status": "ok", "products": n})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/verify", methods=["POST"])
def verify():
    job_id = request_job_id()
    job_control.start(job_id)
    try:
        text, extra = read_upload()
        if text is None:
            return jsonify({"code": extra.get("code", "no_text"), "error": extra.get("message", "")}), 400
        if not text.strip():
            return jsonify({"code": "no_text",
                            "error": "검증할 텍스트가 없습니다. file 또는 text를 보내세요."}), 400
        job_control.raise_if_cancelled()
        forced_raw = request.form.get("product_id") or (
            (request.get_json(silent=True) or {}).get("product_id"))
        try:
            forced_id = int(forced_raw) if forced_raw else None
        except (TypeError, ValueError):
            forced_id = None
        result = attach_ml_candidates(
            engine.verify_text(
                text, forced_product_id=forced_id,
                page_texts=extra.get("page_texts") if extra else None), text)
        job_control.raise_if_cancelled()
        if extra:
            extra = {k: v for k, v in extra.items() if k != "page_texts"}
            result["extract"] = extra
        return jsonify(result)
    except job_control.Cancelled:
        return cancelled_response()
    except Exception as e:
        return jsonify({"code": "engine_error", "error": str(e)}), 500
    finally:
        job_control.finish(job_id)


@app.route("/api/products/search", methods=["GET"])
def search():
    q = request.args.get("q", "").strip()
    scheme = request.args.get("scheme", "").strip()
    status = request.args.get("status", "").strip()
    cert_no = request.args.get("cert_no", "").strip()
    category = request.args.get("category", "").strip()
    scope = request.args.get("scope", "all").strip() or "all"
    sort = request.args.get("sort", "name").strip() or "name"
    order = request.args.get("order", "asc").strip().lower() or "asc"
    try:
        page = max(1, int(request.args.get("page", "1")))
    except ValueError:
        page = 1
    try:
        limit = int(request.args.get("limit", "50"))
    except ValueError:
        limit = 50
    limit = min(200, max(10, limit))

    if not any((q, scheme, status, cert_no, category)):
        return jsonify({"error": "검색어 또는 필터가 필요합니다."}), 400
    if category and category not in product_categories.LABELS:
        return jsonify({"error": "알 수 없는 제품 분류입니다."}), 400

    today = engine.today()
    where = []
    params = []
    if q:
        scope = scope if scope in ("name", "company", "model") else "all"
        tokens = [t for t in q.split() if t][:6]
        if scope == "name":
            for tok in tokens:
                where.append("p.name LIKE ?")
                params.append("%" + tok + "%")
        elif scope == "company":
            for tok in tokens:
                where.append("p.company LIKE ?")
                params.append("%" + tok + "%")
        elif scope == "model":
            for tok in tokens:
                where.append("p.model LIKE ?")
                params.append("%" + tok + "%")
        else:
            for tok in tokens:
                where.append("(p.name LIKE ? OR p.company LIKE ? OR p.model LIKE ?)")
                params.extend(["%" + tok + "%", "%" + tok + "%", "%" + tok + "%"])
    if category:
        where.append("p.category_group = ?")
        params.append(category)
    if scheme:
        where.append("EXISTS (SELECT 1 FROM certifications c WHERE c.product_id = p.id "
                     "AND c.is_current = 1 AND c.scheme = ?)")
        params.append(scheme)
    if cert_no:
        values = sorted(ingest.lookup_values(cert_no))
        if not values:
            where.append("0")
        else:
            marks = ",".join("?" for _ in values)
            where.append("EXISTS (SELECT 1 FROM certifications c WHERE c.product_id = p.id "
                         "AND c.is_current = 1 AND c.cert_match IN (" + marks + "))")
            params.extend(values)
    if status == "valid":
        where.append("EXISTS (SELECT 1 FROM certifications c WHERE c.product_id = p.id "
                     "AND c.is_current = 1 AND c.status <> 'cancelled' "
                     "AND (c.cancel_date IS NULL OR c.cancel_date = '') "
                     "AND c.cert_end <> '' AND c.cert_end >= ?)")
        params.append(today)
    elif status == "expired":
        where.append("EXISTS (SELECT 1 FROM certifications c WHERE c.product_id = p.id "
                     "AND c.is_current = 1 AND c.status <> 'cancelled' "
                     "AND (c.cancel_date IS NULL OR c.cancel_date = '') "
                     "AND c.cert_end <> '' AND c.cert_end < ?)")
        params.append(today)
    elif status == "cancelled":
        where.append("EXISTS (SELECT 1 FROM certifications c WHERE c.product_id = p.id "
                     "AND c.is_current = 1 AND (c.status = 'cancelled' "
                     "OR (c.cancel_date IS NOT NULL AND c.cancel_date <> '')))")
    elif status == "unknown":
        where.append("EXISTS (SELECT 1 FROM certifications c WHERE c.product_id = p.id "
                     "AND c.is_current = 1 AND c.status <> 'cancelled' "
                     "AND (c.cancel_date IS NULL OR c.cancel_date = '') "
                     "AND (c.cert_end IS NULL OR c.cert_end = ''))")

    sort_map = {
        "name": "p.name COLLATE NOCASE",
        "company": "p.company COLLATE NOCASE",
        "category": "p.category_group, p.name COLLATE NOCASE",
        "cert_end": "p.cert_end",
        "sources": "p.n_sources",
    }
    if sort not in sort_map:
        sort = "name"
    if order not in ("asc", "desc"):
        order = "asc"
    order_sql = "DESC" if order == "desc" else "ASC"
    order_by = sort_map.get(sort, sort_map["name"]) + " " + order_sql

    con = connect()
    con.row_factory = sqlite3.Row
    where_sql = " AND ".join(where) if where else "1"
    total = con.execute(
        "SELECT COUNT(*) FROM products p WHERE " + where_sql, params).fetchone()[0]
    pages = max(1, (total + limit - 1) // limit)
    page = min(page, pages)
    offset = (page - 1) * limit
    sql = (
        "SELECT p.id, p.name, p.company, p.category, p.category_group, "
        "p.cert_start, p.cert_end, p.n_sources, "
        "(SELECT GROUP_CONCAT(DISTINCT c.scheme) FROM certifications c "
        "WHERE c.product_id = p.id AND c.is_current = 1) AS schemes, "
        "(SELECT COUNT(DISTINCT c.cert_key) FROM certifications c "
        "WHERE c.product_id = p.id AND c.is_current = 1) AS cert_count, "
        "(SELECT COUNT(DISTINCT c.cert_key) FROM certifications c "
        "WHERE c.product_id = p.id AND c.is_current = 1 "
        "AND (c.status = 'cancelled' "
        "OR (c.cancel_date IS NOT NULL AND c.cancel_date <> ''))) AS cancel_count "
        "FROM products p WHERE " + where_sql +
        " ORDER BY " + order_by + " LIMIT ? OFFSET ?"
    )
    rows = con.execute(sql, params + [limit, offset]).fetchall()
    con.close()
    items = []
    for row in rows:
        item = dict(row)
        # 원본 API에 남아 있는 &sbquo; 같은 HTML 엔티티를 화면 표시용으로 정리한다.
        for field in ("name", "company"):
            if item.get(field):
                item[field] = html.unescape(item[field])
        item["category_label"] = product_categories.label(item.get("category_group"))
        items.append(item)
    return jsonify({
        "query": q,
        "filters": {"scheme": scheme, "status": status, "cert_no": cert_no,
                    "category": category, "scope": scope, "sort": sort,
                    "order": order, "page": page, "limit": limit},
        "total": total,
        "count": len(items),
        "page": page,
        "pages": pages,
        "limit": limit,
        "items": items,
    })


_DB_READ_CACHE = {}
_DB_READ_CACHE_LOCK = None


def _db_fingerprint():
    try:
        st = os.stat(DB_PATH)
        return (os.path.abspath(DB_PATH), st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _db_cached(key, loader):
    """DB 파일(mtime, 크기)이 바뀌지 않는 동안 읽기 전용 통계·커버리지 응답을 캐시한다."""
    import threading
    global _DB_READ_CACHE_LOCK
    if _DB_READ_CACHE_LOCK is None:
        _DB_READ_CACHE_LOCK = threading.Lock()
    fp = _db_fingerprint()
    if fp is None:
        return loader()
    cache_key = (key, fp)
    with _DB_READ_CACHE_LOCK:
        if cache_key in _DB_READ_CACHE:
            return _DB_READ_CACHE[cache_key]
    value = loader()
    with _DB_READ_CACHE_LOCK:
        # DB가 갱신된 경우 이전 핑거프린트 항목 정리
        for k in [k for k in _DB_READ_CACHE if k[0] == key and k[1] != fp]:
            _DB_READ_CACHE.pop(k, None)
        _DB_READ_CACHE[cache_key] = value
    return value


@app.route("/api/product-categories", methods=["GET"])
def product_category_counts():
    def _load():
        con = connect()
        counts = {row[0]: row[1] for row in con.execute(
            "SELECT category_group, COUNT(*) FROM products GROUP BY category_group")}
        total = con.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        con.close()
        items = [
            {"key": key, "label": label, "count": counts.get(key, 0)}
            for key, label in product_categories.GROUPS
        ]
        return {"total": total, "items": items}
    return jsonify(_db_cached("product_categories", _load))


@app.route("/api/products/<int:pid>", methods=["GET"])
def product_detail(pid):
    con = connect()
    con.row_factory = sqlite3.Row
    p = con.execute("SELECT * FROM products WHERE id = ?", (pid,)).fetchone()
    if not p:
        con.close()
        return jsonify({"error": "제품 없음"}), 404
    out = dict(p)
    out["extra"] = {}
    if p["extra"]:
        import json
        try:
            out["extra"] = json.loads(p["extra"])
        except Exception:
            pass
    certs = []
    for r in con.execute(
            "SELECT scheme, cert_no, cert_start, cert_end, cert_reason, cert_type, "
            "source, status, basis_date, cancel_date, cancel_reason, cancel_source "
            "FROM certifications WHERE product_id = ? AND is_current = 1", (pid,)):
        item = dict(r)
        item.update(taxonomy.classify_scheme(
            item.get("scheme"), item.get("cert_type"), item.get("cert_reason")))
        certs.append(item)
    out["certifications"] = certs
    out["prices"] = [dict(r) for r in con.execute(
        "SELECT price, vat, unit, stage, region, source FROM prices WHERE product_id = ? LIMIT 20",
        (pid,))]
    out["carbon"] = [dict(r) for r in con.execute(
        "SELECT cert_no, cert_type, carbon_value, carbon_unit, source "
        "FROM carbon WHERE product_id = ? LIMIT 20", (pid,))]
    con.close()
    return jsonify(out)


SOURCE_STATUS_LABEL = {
    "ok": "반영 완료",
    "unchanged": "변경 없음",
    "skipped": "건너뜀",
    "failed": "검증 실패",
    "dry_run": "미리보기",
    "cross_check": "교차확인",
    "migrated": "기존 DB 이관",
}
KIND_LABEL = {"file": "파일", "api": "API", "crawl": "크롤링"}


def _short_time(value):
    if not value:
        return ""
    return str(value).replace("T", " ")[:16]


SOURCE_DISPLAY = {
    "mat_file": ("에코스퀘어 · 친환경건설자재정보", "https://www.ecosq.or.kr", "한국환경산업기술원 (ecosq.or.kr)"),
    "mat_api": ("공공데이터포털 · 친환경건설자재정보 API", "https://www.data.go.kr/data/15067983/fileData.do", "공공데이터포털 (data.go.kr)"),
    "label_file": ("에코스퀘어 · 환경표지 인증제품 현황", "https://www.ecosq.or.kr", "한국환경산업기술원 (ecosq.or.kr)"),
    "label_api": ("공공데이터포털 · 환경표지 인증현황 API", "https://www.data.go.kr/data/15043624/fileData.do", "공공데이터포털 (data.go.kr)"),
    "epd_file": ("에코스퀘어 · 환경성적표지·저탄소 현황", "https://www.ecosq.or.kr", "한국환경산업기술원 (ecosq.or.kr)"),
    "epd_api": ("공공데이터포털 · 환경성적표지 현황 API", "https://www.data.go.kr/data/15089157/fileData.do", "공공데이터포털 (data.go.kr)"),
    "kaca_crawl": ("한국공기청정협회 · 친환경건축자재(HB마크)", "https://www.kaca.or.kr", "한국공기청정협회 (kaca.or.kr)"),
    "energy_api": ("한국에너지공단 · 효율관리기자재(에너지효율등급)", "https://eep.energy.or.kr", "한국에너지공단 (eep.energy.or.kr)"),
    "label_api_history": ("공공데이터포털 · 환경표지 과거 인증 이력", "https://www.data.go.kr/data/15043624/fileData.do", "공공데이터포털 (data.go.kr)"),
    "epd_api_history": ("공공데이터포털 · 환경성적표지 과거 인증 이력", "https://www.data.go.kr/data/15089157/fileData.do", "공공데이터포털 (data.go.kr)"),
}


def _source_rows(con):
    con.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in con.execute(
            "SELECT source_id, source_group, name, kind, priority, enabled, "
            "basis_date, collected_at, applied_at, last_status, record_count, "
            "is_authoritative, note FROM source_registry "
            "ORDER BY enabled DESC, priority, is_authoritative DESC, source_id")]
    except sqlite3.OperationalError:
        rows = [{
            "source_id": "legacy_{}".format(index),
            "source_group": "",
            "name": row["file"],
            "kind": "file",
            "priority": 100,
            "enabled": 1,
            "basis_date": "",
            "collected_at": "",
            "applied_at": "",
            "last_status": "ok",
            "record_count": row["records"],
            "is_authoritative": 0,
            "note": row["note"] or "",
        } for index, row in enumerate(con.execute(
            "SELECT file, records, note FROM sources"))]
    for row in rows:
        row["enabled"] = bool(row["enabled"])
        row["is_authoritative"] = bool(row["is_authoritative"])
        row["record_count"] = row["record_count"] or 0
        disp = SOURCE_DISPLAY.get(row["source_id"])
        if disp:
            row["display_name"], row["url"], row["site_label"] = disp
        else:
            row["display_name"] = row["name"]
            row["url"] = ""
            row["site_label"] = ""
        row["file"] = row["name"]
        row["records"] = row["record_count"]
        row["basis_display"] = row["basis_date"] or ""
        row["collected_display"] = _short_time(row["collected_at"])
        row["applied_display"] = _short_time(row["applied_at"])
        row["kind_label"] = KIND_LABEL.get(row["kind"], row["kind"])
        if not row["enabled"]:
            row["status_label"] = "수집 불가"
        else:
            row["status_label"] = SOURCE_STATUS_LABEL.get(
                row["last_status"], "수집 전")
    return rows


def _cert_counts(con):
    try:
        unique = con.execute(
            "SELECT COUNT(DISTINCT cert_key) FROM certifications "
            "WHERE is_current = 1").fetchone()[0]
        rows = con.execute(
            "SELECT COUNT(*) FROM certifications WHERE is_current = 1"
        ).fetchone()[0]
    except sqlite3.OperationalError:
        unique = con.execute("SELECT COUNT(*) FROM certifications").fetchone()[0]
        rows = unique
    return unique, rows


@app.route("/api/stats", methods=["GET"])
def stats():
    def _load():
        con = connect()
        out = {}
        for t in ("products", "prices", "carbon", "merge_report"):
            out[t] = con.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
        out["certifications"], out["certification_rows"] = _cert_counts(con)
        out["cancelled_certifications"] = con.execute(
            "SELECT COUNT(*) FROM certifications WHERE is_current = 1 "
            "AND (status = 'cancelled' "
            "OR (cancel_date IS NOT NULL AND cancel_date <> ''))").fetchone()[0]
        out["cancelled_products"] = con.execute(
            "SELECT COUNT(DISTINCT product_id) FROM certifications WHERE is_current = 1 "
            "AND (status = 'cancelled' "
            "OR (cancel_date IS NOT NULL AND cancel_date <> ''))").fetchone()[0]
        out["sources"] = _source_rows(con)
        out["db_size_mb"] = round(os.path.getsize(DB_PATH) / 1024 / 1024, 1)
        con.close()
        return out
    return jsonify(_db_cached("stats", _load))


@app.route("/api/sources", methods=["GET"])
def sources():
    def _load():
        con = connect()
        rows = _source_rows(con)
        con.close()
        groups = []
        seen = {}
        for row in rows:
            group = row["source_group"] or "legacy"
            if group not in seen:
                seen[group] = {
                    "group": group,
                    "name": ingest.GROUPS.get(group, {}).get("name", group),
                    "items": [],
                }
                groups.append(seen[group])
            seen[group]["items"].append(row)
        return {"count": len(rows), "items": rows, "groups": groups}
    return jsonify(_db_cached("sources", _load))


@app.route("/api/cancellations", methods=["GET"])
def cancellations():
    """에코스퀘어 취소 공고에서 합친 인증취소 목록."""
    q = request.args.get("q", "").strip()
    scheme = request.args.get("scheme", "").strip()
    try:
        page = max(1, int(request.args.get("page", "1")))
    except ValueError:
        page = 1
    try:
        limit = min(200, max(10, int(request.args.get("limit", "50"))))
    except ValueError:
        limit = 50

    where = []
    params = []
    if q:
        where.append("(company LIKE ? OR product_name LIKE ? OR cert_no LIKE ? "
                     "OR reason LIKE ?)")
        params.extend(["%" + q + "%"] * 4)
    if scheme:
        where.append("scheme = ?")
        params.append(scheme)
    where_sql = " AND ".join(where) if where else "1"
    con = connect()
    con.row_factory = sqlite3.Row
    try:
        total = con.execute(
            "SELECT COUNT(*) FROM ecs_cancellations WHERE " + where_sql, params).fetchone()[0]
        pages = max(1, (total + limit - 1) // limit)
        page = min(page, pages)
        rows = con.execute(
            "SELECT c.id, c.scheme, c.source_kind, c.company, c.product_name, "
            "c.cert_type, c.cert_no, c.reason, c.cancel_date, "
            "p.title AS source_title, p.source_url "
            "FROM ecs_cancellations c LEFT JOIN ecs_posts p "
            "ON p.kind = c.source_kind AND p.bbs_sn = c.source_post "
            "WHERE " + where_sql +
            " ORDER BY c.cancel_date DESC, c.id DESC LIMIT ? OFFSET ?",
            params + [limit, (page - 1) * limit]).fetchall()
    except sqlite3.OperationalError:
        con.close()
        return jsonify({"total": 0, "count": 0, "page": 1, "pages": 1,
                        "items": [], "note": "ecs_cancellations 테이블 없음"})
    con.close()
    return jsonify({
        "total": total, "count": len(rows), "page": page, "pages": pages,
        "limit": limit, "items": [dict(row) for row in rows],
    })


@app.route("/api/certifications", methods=["GET"])
def certifications():
    return jsonify(coverage_data.certification_catalog(
        q=request.args.get("q", ""),
        scope=request.args.get("scope", ""),
        attribute=request.args.get("attribute", ""),
        support=request.args.get("support", ""),
    ))


@app.route("/api/coverage", methods=["GET"])
def coverage():
    return jsonify(_db_cached("coverage", coverage_data.coverage))


@app.route("/api/accuracy", methods=["GET"])
def accuracy():
    return jsonify(coverage_data.accuracy())


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)

