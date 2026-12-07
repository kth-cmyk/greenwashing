# -*- coding: utf-8 -*-
"""5개 소스 수집, 검증, 증분 반영.

원칙:
  - DB를 지우거나 다시 만들지 않는다.
  - 기준일이 최신인 자료가 이긴다. 같은 날짜면 파일 > 크롤링 > API.
  - 수동 파일도 같은 규칙을 따른다. 최신이면 API보다 우선한다.
  - 오래된 자료는 --force-older 없이는 반영하지 않는다.
  - 이번에 없어진 인증은 삭제하지 않고 is_active=0으로 둔다.

예:
  python collect.py --source label --file "D:\\...xlsx" --apply
  python collect.py --inbox --apply
  python collect.py --source label --api --cross-check
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ingest_config as cfg
import migrate
import product_categories

TODAY = datetime.now().strftime("%Y-%m-%d")
LOG_HANDLE = None

IMPACT_GROUPS = ["자원발자국", "탄소발자국", "오존층영향", "산성비",
                 "부영양화", "광화학 스모그", "물발자국"]
IMPACT_STAGES = ["총량", "제조전", "제조", "사용", "폐기"]


def log(message):
    print(message, flush=True)
    if LOG_HANDLE is not None:
        LOG_HANDLE.write(message + "\n")
        LOG_HANDLE.flush()


def init_log():
    global LOG_HANDLE
    cfg.ensure_dirs()
    path = os.path.join(cfg.LOG_DIR, "collect_{}.log".format(
        datetime.now().strftime("%Y%m%d")))
    LOG_HANDLE = open(path, "a", encoding="utf-8")
    log("=" * 70)
    log("실행 {}".format(cfg.now_iso()))


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha1_text(*parts):
    text = "|".join("" if p is None else str(p) for p in parts)
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def pick(row, *names):
    for name in names:
        if name in row:
            value = row.get(name)
            text = cfg.norm_text(value)
            if text:
                return text
    return ""


def to_float(value):
    text = cfg.norm_text(value).replace(",", "")
    if not text or text == "-":
        return None
    match = re.search(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", text)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def make_record(group, scheme, **kwargs):
    record = {
        "group": group,
        "scheme": scheme,
        "name": "",
        "company": "",
        "model": "",
        "spec": "",
        "category": "",
        "purpose": "",
        "cert_no": "",
        "cert_start": "",
        "cert_end": "",
        "cert_reason": "",
        "cert_type": "",
        "price": None,
        "vat": "",
        "unit": "",
        "stage": "",
        "region": "",
        "carbon_value": None,
        "carbon_unit": "",
        "extra": {},
        "impacts": [],
    }
    record.update(kwargs)
    record["cert_key"] = cfg.make_cert_key(scheme, record["cert_no"])
    return record


def row_hash(record):
    return sha1_text(
        record["name"], record["company"], record["model"], record["spec"],
        record["category"], record["purpose"],
    )


def cert_hash(meta):
    return sha1_text(
        meta["cert_key"], meta["cert_no"], meta["cert_start"],
        meta["cert_end"], meta["cert_reason"], meta["cert_type"],
    )


def records_digest(records):
    """API 레코드의 변경 여부를 판단하는 해시. 수집 시각 필드는 뺀다."""
    digest = hashlib.sha256()
    for record in sorted(records, key=lambda r: (
            r["cert_key"], r["name"], r["company"], r["model"], r["spec"])):
        digest.update(json.dumps({
            "cert_key": record["cert_key"],
            "cert_no": record["cert_no"],
            "name": record["name"],
            "company": record["company"],
            "model": record["model"],
            "spec": record["spec"],
            "category": record["category"],
            "purpose": record["purpose"],
            "cert_start": record["cert_start"],
            "cert_end": record["cert_end"],
            "cert_reason": record["cert_reason"],
            "cert_type": record["cert_type"],
            "impacts": record["impacts"],
        }, ensure_ascii=False, sort_keys=True).encode("utf-8"))
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# 파일 파서
# ---------------------------------------------------------------------------

def parse_label_file(path, basis):
    try:
        df = pd.read_excel(path, sheet_name="세부내역", header=0, dtype=str)
    except ValueError:
        log("  [알림] 세부내역 시트가 없어 첫 시트를 읽습니다.")
        df = pd.read_excel(path, sheet_name=0, header=0, dtype=str)
    df.columns = [str(c).strip() for c in df.columns]
    records = []
    for row in df.to_dict("records"):
        name = pick(row, "제품명(상표명)", "제품명")
        cert_no = pick(row, "인증번호")
        if not name or not cert_no:
            continue
        records.append(make_record(
            "label", cfg.SCHEME_LABEL,
            name=name,
            company=pick(row, "업체명"),
            model=pick(row, "세부모델(품번)명", "세부 모델(품번)명"),
            category=pick(row, "대상제품군"),
            purpose=pick(row, "용도"),
            cert_no=cert_no,
            cert_start=cfg.parse_date(pick(row, "인증시작일")),
            cert_end=cfg.parse_date(pick(row, "인증종료일")),
            cert_reason=pick(row, "인증사유"),
            region=pick(row, "공장지역구분"),
            extra={
                "제품구분": pick(row, "제품구분"),
                "통합인증 대표모델": pick(row, "통합인증 대표모델"),
                "사업자등록번호": pick(row, "사업자등록번호", "사업자번호"),
                "본사지역구분": pick(row, "본사지역구분"),
                "공장구분": pick(row, "공장구분"),
                "최초인증일": pick(row, "최초인증일"),
            },
        ))
    return records


def _impact_columns(header_row, group_row):
    """(impact, start_col) 목록을 만든다. 병합 셀은 앞 그룹에서 이어 붙인다."""
    starts = {}
    for index, value in enumerate(group_row):
        text = cfg.norm_text(value)
        if text in IMPACT_GROUPS and text not in starts:
            starts[text] = index
    ordered = []
    last = None
    for impact in IMPACT_GROUPS:
        if impact in starts:
            start = starts[impact]
        elif last is not None:
            start = last + 6
        else:
            continue
        ordered.append((impact, start))
        last = start
    return ordered


def parse_epd_file(path, basis):
    from openpyxl import load_workbook

    workbook = load_workbook(path, read_only=True, data_only=True)
    records = []
    for sheet_name in workbook.sheetnames:
        scheme = cfg.SCHEME_EPD_MRA if "상호인정" in sheet_name else cfg.SCHEME_EPD
        worksheet = workbook[sheet_name]
        rows = list(worksheet.iter_rows(values_only=True))
        if not rows:
            continue
        header_index = None
        for index, row in enumerate(rows[:20]):
            joined = " ".join(cfg.norm_text(v) for v in row)
            if "인증번호" in joined and "제품명" in joined:
                header_index = index
                break
        if header_index is None:
            log("  [건너뜀] {} 헤더 없음".format(sheet_name))
            continue
        header = [cfg.norm_text(v) for v in rows[header_index]]
        group_row = rows[header_index - 1] if header_index > 0 else [""] * len(header)
        position = {}
        for index, name in enumerate(header):
            if name and name not in position:
                position[name] = index
        impacts = _impact_columns(header, group_row)
        cert_col = position.get("인증번호")
        name_col = position.get("인증제품명") or position.get("제품명")
        if cert_col is None or name_col is None:
            log("  [건너뜀] {} 인증번호/제품명 열 없음".format(sheet_name))
            continue
        start_col = position.get("시작")
        end_col = position.get("종료")

        for row in rows[header_index + 1:]:
            if not row:
                continue
            cert_no = cfg.norm_text(row[cert_col])
            name = cfg.norm_text(row[name_col])
            if not cert_no or not name:
                continue
            impact_values = []
            for impact, start in impacts:
                if start >= len(row):
                    continue
                unit = cfg.norm_text(row[start + 1]) if start + 1 < len(row) else ""
                total = to_float(row[start])
                if total is not None:
                    impact_values.append((impact, "총량", total, unit))
                for offset, stage in enumerate(IMPACT_STAGES[1:], start=2):
                    col = start + offset
                    if col >= len(row):
                        continue
                    value = to_float(row[col])
                    if value is not None:
                        impact_values.append((impact, stage, value, unit))
            records.append(make_record(
                "epd", scheme,
                name=name,
                company=cfg.norm_text(row[position.get("기업명", 1)]),
                category=cfg.norm_text(row[position.get("제품군", 6)]),
                cert_no=cert_no,
                cert_start=cfg.parse_date(row[start_col]) if start_col is not None else "",
                cert_end=cfg.parse_date(row[end_col]) if end_col is not None else "",
                cert_type=cfg.norm_text(row[position.get("영향범주", 3)]),
                region=cfg.norm_text(row[position.get("공장주소", 8)]),
                extra={
                    "구분": cfg.norm_text(row[position.get("구분", 0)]),
                    "인증구분": cfg.norm_text(row[position.get("인증구분", 4)]),
                    "사업자등록증": cfg.norm_text(row[position.get("사업자등록증", 2)]),
                },
                impacts=impact_values,
            ))
    workbook.close()
    return records


def _read_excel_with_header(path):
    raw = pd.read_excel(path, header=None, dtype=str)
    header_index = None
    for index in range(min(15, len(raw))):
        joined = " ".join(cfg.norm_text(v) for v in raw.iloc[index].tolist())
        if "인증번호" in joined and "제품" in joined:
            header_index = index
            break
    if header_index is None:
        raise SystemExit("헤더 행을 찾지 못했습니다: {}".format(path))
    header = [cfg.norm_text(v) or "col{}".format(i)
              for i, v in enumerate(raw.iloc[header_index].tolist())]
    frame = raw.iloc[header_index + 1:].copy()
    frame.columns = header
    return frame.dropna(how="all")


def parse_mat_file(path, basis):
    if path.lower().endswith((".csv", ".txt")):
        frame = pd.read_csv(path, encoding="utf-8-sig", dtype=str)
    else:
        frame = _read_excel_with_header(path)
    frame.columns = [str(c).strip() for c in frame.columns]
    records = []
    for row in frame.to_dict("records"):
        name = pick(row, "인증제품명")
        cert_no = pick(row, "인증번호")
        if not name or not cert_no:
            continue
        records.append(make_record(
            "mat", cfg.SCHEME_GR,
            name=name,
            company=pick(row, "인증업체명"),
            spec=pick(row, "제품규격"),
            category=pick(row, "공종명", "중분류"),
            purpose=pick(row, "용도"),
            cert_no=cert_no,
            cert_start=cfg.parse_date(pick(row, "인증시작")),
            cert_end=cfg.parse_date(pick(row, "인증종료")),
            region=pick(row, "수도장소"),
            price=to_float(pick(row, "공급가격")),
            vat=pick(row, "부가가치세"),
            unit=pick(row, "단위"),
            stage=pick(row, "조사단계"),
            extra={
                "중분류": pick(row, "중분류"),
                "품종명": pick(row, "품종명"),
                "공종명": pick(row, "공종명"),
                "물품식별번호": pick(row, "물품식별번호"),
            },
        ))
    return records


def parse_hb_file(path, basis):
    records = []
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            item = json.loads(line)
            cert_no = cfg.norm_text(item.get("cert_no"))
            name = cfg.norm_text(item.get("product"))
            if not cert_no or not name:
                continue
            records.append(make_record(
                "kaca", cfg.SCHEME_HB,
                name=name,
                company=cfg.norm_text(item.get("company")),
                model=cfg.norm_text(item.get("derived_models")),
                category=cfg.norm_text(item.get("hb_category")),
                cert_no=cert_no,
                cert_start=cfg.parse_date(item.get("cert_start")),
                cert_end=cfg.parse_date(item.get("cert_end")),
                cert_type=cfg.norm_text(item.get("hb_grade")),
                extra={
                    "상태": cfg.norm_text(item.get("status")),
                    "사업자번호": cfg.norm_text(item.get("biz_no")),
                    "변경일": cfg.norm_text(item.get("changed_at")),
                    "seqno": cfg.norm_text(item.get("seqno")),
                },
            ))
    return records


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

def _http_json(url, tries=3):
    last = None
    for attempt in range(tries):
        try:
            request = urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
            with urllib.request.urlopen(request, timeout=120) as response:
                return json.loads(response.read().decode("utf-8", "replace"))
        except Exception as error:
            last = error
            time.sleep(1.2 * (attempt + 1))
    raise RuntimeError("요청 실패: {}".format(last))


def fetch_odcloud(namespace, uddi, key, per_page=1000, workers=4):
    base = "https://api.odcloud.kr/api/{}/v1/{}".format(namespace, uddi)
    first = _http_json("{}?page=1&perPage={}&serviceKey={}".format(
        base, per_page, urllib.parse.quote(key, safe="")))
    total = int(first.get("totalCount") or 0)
    rows = list(first.get("data") or [])
    pages = (total + per_page - 1) // per_page

    def fetch(page):
        url = "{}?page={}&perPage={}&serviceKey={}".format(
            base, page, per_page, urllib.parse.quote(key, safe=""))
        return page, _http_json(url).get("data") or []

    if pages > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(fetch, page) for page in range(2, pages + 1)]
            for future in as_completed(futures):
                _, data = future.result()
                rows.extend(data)
    if len(rows) != total:
        raise RuntimeError(
            "{} totalCount={} 수집={}. 부분 반영하지 않습니다.".format(
                namespace, total, len(rows)))
    return rows


def api_basis(records):
    dates = [record["cert_start"] for record in records if record["cert_start"]]
    return max(dates) if dates else ""


def api_to_records(group, rows):
    records = []
    if group == "label":
        for row in rows:
            name = pick(row, "제품명", "제품명(상표명)")
            cert_no = pick(row, "인증번호")
            if not name or not cert_no:
                continue
            records.append(make_record(
                "label", cfg.SCHEME_LABEL,
                name=name,
                company=pick(row, "업체명"),
                model=pick(row, "세부 모델(품번)명", "세부모델(품번)명"),
                category=pick(row, "대상제품군"),
                purpose=pick(row, "용도"),
                cert_no=cert_no,
                cert_start=cfg.parse_date(pick(row, "인증시작일")),
                cert_end=cfg.parse_date(pick(row, "인증종료일")),
                cert_reason=pick(row, "인증사유"),
                region=pick(row, "공장지역구분"),
                extra={
                    "제품구분": pick(row, "제품구분"),
                    "통합인증 대표모델": pick(row, "통합인증 대표모델"),
                    "사업자등록번호": pick(row, "사업자번호", "사업자등록번호"),
                    "본사지역구분": pick(row, "본사지역구분"),
                    "공장구분": pick(row, "공장구분"),
                    "최초인증일": pick(row, "최초인증일"),
                },
            ))
    elif group == "mat":
        for row in rows:
            name = pick(row, "인증제품명")
            cert_no = pick(row, "인증번호")
            if not name or not cert_no:
                continue
            records.append(make_record(
                "mat", cfg.SCHEME_GR,
                name=name,
                company=pick(row, "인증업체명"),
                spec=pick(row, "제품규격"),
                category=pick(row, "공종명", "중분류"),
                cert_no=cert_no,
                cert_start=cfg.parse_date(pick(row, "인증시작")),
                cert_end=cfg.parse_date(pick(row, "인증종료")),
                region=pick(row, "수도장소"),
                price=to_float(pick(row, "공급가격")),
                vat=pick(row, "부가가치세"),
                unit=pick(row, "단위"),
                stage=pick(row, "조사단계"),
                extra={"중분류": pick(row, "중분류"), "품종명": pick(row, "품종명")},
            ))
    elif group == "epd":
        for row in rows:
            name = pick(row, "인증제품명", "제품명")
            cert_no = pick(row, "인증번호")
            if not name or not cert_no:
                continue
            impact_values = []
            for field, value in row.items():
                text = cfg.norm_text(field)
                match = re.match(r"^(.+?)-(총량|단위|제조전|제조|사용|폐기)$", text)
                if not match:
                    continue
                impact, stage = match.group(1), match.group(2)
                if impact not in IMPACT_GROUPS:
                    continue
                if stage == "단위":
                    continue
                number = to_float(value)
                if number is None:
                    continue
                unit = cfg.norm_text(row.get("{}-단위".format(impact), ""))
                impact_values.append((impact, stage, number, unit))
            records.append(make_record(
                "epd", cfg.SCHEME_EPD,
                name=name,
                company=pick(row, "기업명", "업체명"),
                category=pick(row, "제품군"),
                cert_no=cert_no,
                cert_start=cfg.parse_date(pick(row, "시작", "인증시작일")),
                cert_end=cfg.parse_date(pick(row, "종료", "인증종료일")),
                cert_type=pick(row, "영향범주"),
                region=pick(row, "공장주소"),
                extra={"인증구분": pick(row, "인증구분")},
                impacts=impact_values,
            ))
    return records


ENERGY_CACHE_DIR = os.path.join(cfg.RAW_DIR, "energy")


def _energy_cache_path(endpoint, page):
    return os.path.join(ENERGY_CACHE_DIR, "{}_{:04d}.json".format(endpoint, page))


def _energy_cache_read(endpoint, page, total):
    path = _energy_cache_path(endpoint, page)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            cached = json.load(handle)
        if cached.get("date") != cfg.TODAY:
            return None
        if int(cached.get("total") or 0) != total:
            return None
        items = cached.get("items")
        if not isinstance(items, list) or not items:
            return None
        return items
    except Exception:
        return None


def _energy_cache_write(endpoint, page, total, items):
    if not items:
        return
    os.makedirs(ENERGY_CACHE_DIR, exist_ok=True)
    path = _energy_cache_path(endpoint, page)
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump({"date": cfg.TODAY, "total": total, "items": items},
                  handle, ensure_ascii=False)
    os.replace(temp, path)


def _energy_cache_prune():
    if not os.path.isdir(ENERGY_CACHE_DIR):
        return
    removed = 0
    for name in os.listdir(ENERGY_CACHE_DIR):
        if not name.endswith(".json"):
            continue
        path = os.path.join(ENERGY_CACHE_DIR, name)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                cached = json.load(handle)
            if cached.get("date") != cfg.TODAY:
                os.remove(path)
                removed += 1
        except Exception:
            os.remove(path)
            removed += 1
    if removed:
        log("  에너지 캐시 {}개 정리".format(removed))


def _energy_page(base, key, page, tries=5, total=None):
    endpoint = base.rstrip("/").rsplit("/", 1)[-1]
    if page > 1 and total:
        cached = _energy_cache_read(endpoint, page, total)
        if cached is not None:
            return page, total, cached
    url = "{}?serviceKey={}&pageNo={}&numOfRows=100&apiType=json".format(
        base, urllib.parse.quote(key, safe=""), page)
    last = None
    for attempt in range(tries):
        try:
            data = _http_json(url, tries=1)
            response = data.get("response") or {}
            header = response.get("header") or {}
            code = str(header.get("resultCode") or "")
            if code and code != "00":
                raise RuntimeError("{} {}".format(code, header.get("resultMsg")))
            body = response.get("body") or {}
            items = (body.get("items") or {}).get("item") or []
            if isinstance(items, dict):
                items = [items]
            if total:
                page_count = (total + 99) // 100
                if page <= page_count:
                    expected = 100 if page < page_count else total - (page - 1) * 100
                    if len(items) < expected:
                        raise RuntimeError(
                            "페이지 행 부족 {} < {}".format(len(items), expected))
            if page > 1 and total:
                _energy_cache_write(endpoint, page, total, items)
            return page, int(body.get("totalCount") or 0), items
        except Exception as error:
            last = error
            time.sleep(3 * (attempt + 1))
    raise RuntimeError("page {} 실패: {}".format(page, last))


def fetch_energy(key, workers=4):
    endpoints = cfg.GROUPS["energy"]["api"]["endpoints"]
    _energy_cache_prune()
    records = []
    for label, endpoint in endpoints.items():
        base = "https://apis.data.go.kr/B553530/eep/{}".format(endpoint)
        _, total, rows = _energy_page(base, key, 1)
        pages = (total + 99) // 100
        log("  {} {}: {}건 / {}쪽".format(label, endpoint, total, pages))
        if pages > 1:
            missing = []
            done = 0
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(_energy_page, base, key, page, 5, total)
                           for page in range(2, pages + 1)]
                for future in as_completed(futures):
                    page_no, _, items = future.result()
                    if not items:
                        missing.append(page_no)
                    rows.extend(items)
                    done += 1
                    if done % 25 == 0 or done == pages - 1:
                        log("    {}/{}쪽".format(done, pages - 1))
            if missing:
                raise RuntimeError(
                    "{} {} 빈 페이지 {}개. 부분 반영하지 않습니다.".format(
                        label, endpoint, len(missing)))
        unique = {}
        for row in rows:
            app_no = pick(row, "APP_NO")
            if app_no:
                unique[app_no] = row
        if len(unique) < len(rows):
            log("  {} 중복 APP_NO {}건 제거".format(label, len(rows) - len(unique)))
        if len(rows) < int(total * 0.98):
            raise RuntimeError(
                "{} {} 수집 {} / 전체 {}. 부분 반영하지 않습니다.".format(
                    label, endpoint, len(rows), total))
        if total and not unique:
            raise RuntimeError(
                "{} {} APP_NO 0건. 부분 반영하지 않습니다.".format(label, endpoint))
        log("  {} {}: {}건".format(label, endpoint, len(unique)))
        for row in unique.values():
            model = pick(row, "MODEL_TERM")
            cert_no = pick(row, "APP_NO")
            if not model or not cert_no:
                continue
            records.append(make_record(
                "energy", cfg.SCHEME_ENERGY,
                name=model,
                company=pick(row, "ENTE_TERM"),
                model=model,
                category=pick(row, "MACH_TERM"),
                cert_no=cert_no,
                cert_type="효율등급 {}".format(pick(row, "GRADE")),
                region="",
                extra={k: cfg.norm_text(v) for k, v in row.items()},
            ))
    return records


# ---------------------------------------------------------------------------
# 검증
# ---------------------------------------------------------------------------

def summarize(records):
    certs = {}
    for record in records:
        key = record["cert_key"]
        if not key:
            continue
        meta = certs.get(key)
        if meta is None:
            meta = {
                "cert_key": key,
                "scheme": record["scheme"],
                "cert_no": record["cert_no"],
                "company": record["company"],
                "product": record["name"],
                "cert_start": record["cert_start"],
                "cert_end": record["cert_end"],
                "cert_reason": record["cert_reason"],
                "cert_type": record["cert_type"],
                "models": set(),
                "rows": 0,
                "hash_xor": 0,
                "impacts": [],
            }
            certs[key] = meta
        meta["rows"] += 1
        if record["model"]:
            meta["models"].add(record["model"])
        if record["cert_start"] and (not meta["cert_start"] or record["cert_start"] < meta["cert_start"]):
            meta["cert_start"] = record["cert_start"]
        if record["cert_end"] and (not meta["cert_end"] or record["cert_end"] > meta["cert_end"]):
            meta["cert_end"] = record["cert_end"]
        if not meta["cert_reason"]:
            meta["cert_reason"] = record["cert_reason"]
        if not meta["cert_type"]:
            meta["cert_type"] = record["cert_type"]
        digest = int.from_bytes(
            hashlib.sha1((
                "{}|{}|{}|{}|{}|{}".format(
                    record["name"], record["company"], record["model"],
                    record["cert_start"], record["cert_end"], record["cert_reason"]
                )).encode("utf-8")).digest(), "big")
        meta["hash_xor"] ^= digest
        if record["impacts"]:
            meta["impacts"] = record["impacts"]
    for meta in certs.values():
        meta["hash"] = "{:040x}".format(meta["hash_xor"])
    return certs


def validate(records, group, previous_count, force_low=False):
    problems = []
    if not records:
        problems.append("행이 0건")
        return problems
    certs = {record["cert_key"] for record in records if record["cert_key"]}
    if not certs:
        problems.append("인증번호가 0건")
    blank_company = sum(1 for record in records if not record["company"])
    if blank_company * 10 > len(records):
        problems.append("업체명 결측 10% 초과 ({}건)".format(blank_company))
    if previous_count and not force_low:
        if len(certs) < previous_count * 0.5:
            problems.append("인증 수 급감: 이전 {} → 현재 {}".format(previous_count, len(certs)))
        elif len(certs) < previous_count * 0.8:
            log("  [경고] 인증 수 감소: 이전 {} → 현재 {}".format(previous_count, len(certs)))
    return problems


# ---------------------------------------------------------------------------
# 반영
# ---------------------------------------------------------------------------

class Applier:
    def __init__(self, con, run_id, source_id, group, scheme, basis_date,
                 authoritative, forced, apply=True):
        self.con = con
        self.run_id = run_id
        self.source_id = source_id
        self.group = group
        self.scheme = scheme
        self.basis_date = basis_date
        self.authoritative = authoritative
        self.forced = forced
        self.apply = apply
        self.products = {}
        self.product_by_id = {}
        self.certs = {}
        self.cert_key_set = set()
        self.price_keys = set()
        self.carbon_keys = set()
        self.pairs = {}
        self.first_pair = {}
        self.seen_products = set()
        self.new_product_ids = set()
        self.baseline_products = set()
        self.history_done = set()
        self.seen_cert_keys = set()
        self.changed_cert_keys = set()
        self.stats = Counter()
        self.has_authority = bool(cfg.group_authority(con, group))
        self._preload()

    def _preload(self):
        for row in self.con.execute(
                "SELECT id, name_match, company_match, model, spec, category, purpose, "
                "cert_start, cert_end, row_hash, basis_date, category_group FROM products"):
            self.products[(row[1], row[2])] = {
                "id": row[0], "model": row[3] or "", "spec": row[4] or "",
                "category": row[5] or "", "purpose": row[6] or "",
                "cert_start": row[7] or "", "cert_end": row[8] or "",
                "row_hash": row[9] or "", "basis": row[10] or "",
                "category_group": row[11] or "",
            }
        for row in self.con.execute(
                "SELECT id, cert_key, product_id, row_hash FROM certifications "
                "WHERE is_current = 1"):
            self.certs[(row[1], row[2])] = {"id": row[0], "row_hash": row[3] or ""}
            self.cert_key_set.add(row[1])
        for row in self.con.execute(
                "SELECT product_id, price, vat, unit, stage, region FROM prices"):
            self.price_keys.add((row[0], round(row[1] or 0, 4), row[2] or "",
                                 row[3] or "", row[4] or "", row[5] or ""))
        for row in self.con.execute(
                "SELECT product_id, cert_no, cert_type, carbon_value, carbon_unit FROM carbon"):
            self.carbon_keys.add((row[0], row[1] or "", row[2] or "",
                                  round(row[3] or 0, 6), row[4] or ""))
        log("  사전 로드: 제품 {:,} / 인증 {:,} / 가격 {:,} / 탄소 {:,}".format(
            len(self.products), len(self.certs), len(self.price_keys), len(self.carbon_keys)))

    def add(self, record):
        if not record["name"] or not record["cert_key"]:
            return
        key = (cfg.norm_match(record["name"]), cfg.norm_match(record["company"]))
        product = self.products.get(key)
        digest = row_hash(record)
        if product is None:
            active = 1 if (self.authoritative or not self.has_authority) else 0
            group = product_categories.classify(record["category"], record["name"])
            cursor = self.con.execute(
                "INSERT INTO products (name,name_match,company,company_match,model,spec,"
                "category,category_group,purpose,g2b_ids,cert_start,cert_end,n_sources,"
                "extra,is_active,first_seen_run,last_seen_run,row_hash,basis_date) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (record["name"], key[0], record["company"], key[1], record["model"],
                 record["spec"], record["category"], group, record["purpose"], "[]",
                 record["cert_start"], record["cert_end"], 1,
                 json.dumps(record["extra"], ensure_ascii=False), active,
                 self.run_id, self.run_id, digest, self.basis_date))
            product = {
                "id": cursor.lastrowid, "model": record["model"], "spec": record["spec"],
                "category": record["category"], "category_group": group,
                "purpose": record["purpose"],
                "cert_start": record["cert_start"], "cert_end": record["cert_end"],
                "row_hash": digest, "basis": self.basis_date,
            }
            self.products[key] = product
            self.product_by_id[product["id"]] = product
            self.new_product_ids.add(product["id"])
            self.stats["products_new"] += 1
        else:
            pid = product["id"]
            if self.authoritative and digest != product["row_hash"]:
                if not product["row_hash"]:
                    self.baseline_products.add(pid)
                elif (pid not in self.new_product_ids
                      and pid not in self.baseline_products
                      and pid not in self.history_done):
                    self.con.execute(
                        "INSERT INTO product_history (product_id,run_id,field,old_value,"
                        "new_value,changed_at) VALUES (?,?,?,?,?,?)",
                        (pid, self.run_id, "snapshot",
                         json.dumps({
                             "model": product["model"], "spec": product["spec"],
                             "category": product["category"],
                             "purpose": product["purpose"],
                         }, ensure_ascii=False),
                         json.dumps({
                             "model": record["model"], "spec": record["spec"],
                             "category": record["category"],
                             "purpose": record["purpose"],
                         }, ensure_ascii=False), cfg.now_iso()))
                    self.history_done.add(pid)
                    self.stats["products_changed"] += 1
                product.update({
                    "model": record["model"], "spec": record["spec"],
                    "category": record["category"],
                    "category_group": product_categories.classify(
                        record["category"], record["name"]),
                    "purpose": record["purpose"],
                    "row_hash": digest,
                })
            start = record["cert_start"]
            end = record["cert_end"]
            if start and (not product["cert_start"] or start < product["cert_start"]):
                product["cert_start"] = start
            if end and (not product["cert_end"] or end > product["cert_end"]):
                product["cert_end"] = end
        self.seen_products.add(product["id"])
        pid = product["id"]
        self.pairs.setdefault((record["cert_key"], pid), record)
        self.first_pair.setdefault(record["cert_key"], (record["cert_key"], pid))
        price = record["price"]
        if price is not None:
            pkey = (pid, round(price, 4), record["vat"], record["unit"],
                    record["stage"], record["region"])
            if pkey not in self.price_keys:
                self.price_keys.add(pkey)
                self.con.execute(
                    "INSERT INTO prices (product_id,price,vat,unit,stage,region,source) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (pid, price, record["vat"], record["unit"], record["stage"],
                     record["region"], record["cert_no"]))
                self.stats["prices_new"] += 1
        carbon = record["carbon_value"]
        if carbon is not None:
            ckey = (pid, record["cert_no"], record["cert_type"],
                    round(carbon, 6), record["carbon_unit"])
            if ckey not in self.carbon_keys:
                self.carbon_keys.add(ckey)
                self.con.execute(
                    "INSERT INTO carbon (product_id,cert_no,cert_type,carbon_value,"
                    "carbon_unit,source) VALUES (?,?,?,?,?,?)",
                    (pid, record["cert_no"], record["cert_type"], carbon,
                     record["carbon_unit"], record["cert_no"]))
                self.stats["carbon_new"] += 1

    def finish(self, certs):
        product_updates = []
        for product in self.products.values():
            pid = product["id"]
            if pid not in self.seen_products:
                continue
            if not self.authoritative and pid not in self.new_product_ids:
                continue
            basis = max(product.get("basis") or "", self.basis_date or "")
            product["basis"] = basis
            product_updates.append((
                product["cert_start"], product["cert_end"], product["model"],
                product["spec"], product["category"],
                product.get("category_group") or product_categories.classify(
                    product["category"], ""),
                product["purpose"], product["row_hash"], basis, self.run_id, pid))
        self.con.executemany(
            "UPDATE products SET cert_start=?, cert_end=?, model=?, spec=?, category=?, "
            "category_group=?, purpose=?, row_hash=?, basis_date=?, last_seen_run=? "
            "WHERE id=?",
            product_updates)
        self.stats["products_updated"] = len(product_updates)

        cert_inserts = []
        cert_updates = []
        baseline_updates = []
        status_active = "active"
        for (cert_key, pid), record in self.pairs.items():
            meta = certs[cert_key]
            scheme = meta["scheme"]
            digest = cert_hash(meta)
            end = meta["cert_end"]
            if not end:
                status = "unknown"
            elif end >= TODAY:
                status = status_active
            else:
                status = "expired"
            if not self.authoritative and self.has_authority:
                status = "api_only"
            active_flag = 1 if status in ("active", "unknown") else 0
            existing = self.certs.get((cert_key, pid))
            if cert_key not in self.seen_cert_keys:
                self.seen_cert_keys.add(cert_key)
                if cert_key not in self.cert_key_set:
                    self.cert_key_set.add(cert_key)
                    self.stats["certs_new_keys"] += 1
            if existing is None:
                cursor = self.con.execute(
                    "INSERT INTO certifications (product_id,scheme,cert_no,cert_match,"
                    "cert_start,cert_end,cert_reason,cert_type,source,cert_key,is_active,"
                    "is_current,status,basis_date,first_seen_run,last_seen_run,row_hash,"
                    "source_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (pid, scheme, meta["cert_no"],
                     cfg.cert_match_value(cert_key),
                     meta["cert_start"], meta["cert_end"], meta["cert_reason"],
                     meta["cert_type"], self.source_id, cert_key,
                     active_flag, 1, status, self.basis_date,
                     self.run_id, self.run_id, digest, self.source_id))
                self.certs[(cert_key, pid)] = {"id": cursor.lastrowid, "row_hash": digest}
                self.stats["certs_new"] += 1
            elif existing["row_hash"] == digest:
                cert_updates.append((status, self.basis_date, self.run_id, existing["id"]))
            elif not existing["row_hash"]:
                baseline_updates.append((
                    digest, active_flag, status,
                    self.basis_date, self.run_id, existing["id"]))
                existing["row_hash"] = digest
                self.stats["certs_baseline"] += 1
            elif self.authoritative:
                self.changed_cert_keys.add(cert_key)
                self.con.execute(
                    "UPDATE certifications SET is_current=0, is_active=0, "
                    "status='superseded', last_seen_run=? WHERE id=?",
                    (self.run_id, existing["id"]))
                cursor = self.con.execute(
                    "INSERT INTO certifications (product_id,scheme,cert_no,cert_match,"
                    "cert_start,cert_end,cert_reason,cert_type,source,cert_key,is_active,"
                    "is_current,status,basis_date,first_seen_run,last_seen_run,row_hash,"
                    "source_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (pid, scheme, meta["cert_no"],
                     cfg.cert_match_value(cert_key),
                     meta["cert_start"], meta["cert_end"], meta["cert_reason"],
                     meta["cert_type"], self.source_id, cert_key,
                     active_flag, 1, status, self.basis_date,
                     self.run_id, self.run_id, digest, self.source_id))
                self.certs[(cert_key, pid)] = {"id": cursor.lastrowid, "row_hash": digest}
                self.stats["certs_changed"] += 1
        self.con.executemany(
            "UPDATE certifications SET is_active=?, status=?, basis_date=?, "
            "last_seen_run=? WHERE id=?",
            [(1 if status in ("active", "unknown") else 0, status, basis, run, cert_id)
             for status, basis, run, cert_id in cert_updates])
        self.con.executemany(
            "UPDATE certifications SET row_hash=?, is_active=?, status=?, basis_date=?, "
            "last_seen_run=? WHERE id=?",
            baseline_updates)

        self._source_records(certs)
        if self.authoritative:
            scheme_keys = {}
            for key, meta in certs.items():
                scheme_keys.setdefault(meta["scheme"], set()).add(key)
            if self.group == "epd":
                scheme_keys.setdefault(cfg.SCHEME_EPD, set())
                scheme_keys.setdefault(cfg.SCHEME_EPD_MRA, set())
            self._deactivate(scheme_keys, certs)
        else:
            self.stats["rows_removed"] = 0

    def _source_records(self, certs):
        rows = self.con.execute(
            "SELECT id, natural_key, row_hash FROM source_records "
            "WHERE source_id=? AND is_current=1", (self.source_id,)).fetchall()
        existing = {row[1]: (row[0], row[2]) for row in rows}
        for cert_key, meta in certs.items():
            digest = meta["hash"]
            old = existing.get(cert_key)
            payload = json.dumps({
                "company": meta["company"],
                "product": meta["product"],
                "model_count": len(meta["models"]),
                "models": sorted(meta["models"])[:20],
                "rows": meta["rows"],
                "cert_type": meta["cert_type"],
                "cert_reason": meta["cert_reason"],
            }, ensure_ascii=False)
            first_pair = self.first_pair.get(cert_key)
            cert_id = self.certs.get(first_pair, {}).get("id") if first_pair else None
            pid = first_pair[1] if first_pair else None
            if old and old[1] == digest:
                self.con.execute(
                    "UPDATE source_records SET last_seen_run=? WHERE id=?",
                    (self.run_id, old[0]))
                continue
            if old:
                self.con.execute(
                    "UPDATE source_records SET is_current=0 WHERE id=?", (old[0],))
            self.con.execute(
                "INSERT OR REPLACE INTO source_records (source_id,natural_key,cert_no,"
                "company,product,model_count,cert_start,cert_end,row_hash,payload,"
                "basis_date,first_seen_run,last_seen_run,is_current,certification_id,"
                "product_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
                (self.source_id, cert_key, meta["cert_no"], meta["company"],
                 meta["product"], len(meta["models"]), meta["cert_start"],
                 meta["cert_end"], digest, payload, self.basis_date, self.run_id,
                 self.run_id, cert_id, pid))
            self.stats["source_records"] += 1
        self._impact_rows(certs)

    def _impact_rows(self, certs):
        if self.group != "epd":
            return
        inserted = 0
        for cert_key, meta in certs.items():
            first_pair = self.first_pair.get(cert_key)
            cert_id = self.certs.get(first_pair, {}).get("id") if first_pair else None
            pid = first_pair[1] if first_pair else None
            self.con.execute(
                "UPDATE epd_impacts SET is_current=0 "
                "WHERE cert_key=? AND basis_date<>?",
                (cert_key, self.basis_date))
            if not meta["impacts"]:
                continue
            for impact, stage, value, unit in meta["impacts"]:
                self.con.execute(
                    "INSERT INTO epd_impacts (certification_id,cert_key,cert_no,product_id,"
                    "impact,stage,value,unit,basis_date,source_id,first_seen_run,"
                    "last_seen_run,is_current) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1) "
                    "ON CONFLICT(cert_key,impact,stage,basis_date) DO UPDATE SET "
                    "value=excluded.value, unit=excluded.unit, "
                    "last_seen_run=excluded.last_seen_run, "
                    "certification_id=excluded.certification_id, "
                    "product_id=excluded.product_id, is_current=1",
                    (cert_id, cert_key, meta["cert_no"], pid, impact, stage, value,
                     unit, self.basis_date, self.source_id, self.run_id, self.run_id))
                inserted += 1
        self.stats["impacts"] = inserted

    def _deactivate(self, scheme_keys, certs):
        self.stats["certs_removed"] = 0
        self.stats["rows_removed"] = 0
        self.con.execute("CREATE TEMP TABLE IF NOT EXISTS _seen_keys (k TEXT PRIMARY KEY)")
        for scheme, seen in scheme_keys.items():
            self.con.execute("DELETE FROM _seen_keys")
            self.con.executemany(
                "INSERT OR IGNORE INTO _seen_keys (k) VALUES (?)",
                [(key,) for key in seen])
            self.stats["certs_removed"] += self.con.execute(
                "SELECT COUNT(DISTINCT cert_key) FROM certifications "
                "WHERE scheme=? AND is_current=1 "
                "AND cert_key NOT IN (SELECT k FROM _seen_keys)",
                (scheme,)).fetchone()[0]
            before = self.con.total_changes
            self.con.execute(
                "UPDATE certifications SET is_active=0, is_current=0, "
                "status='absent_in_latest' "
                "WHERE scheme=? AND is_current=1 "
                "AND cert_key NOT IN (SELECT k FROM _seen_keys)",
                (scheme,))
            self.stats["rows_removed"] += self.con.total_changes - before
        self.con.execute("DELETE FROM _seen_keys")
        self.con.executemany(
            "INSERT OR IGNORE INTO _seen_keys (k) VALUES (?)",
            [(key,) for key in certs.keys()])
        self.con.execute(
            "UPDATE source_records SET is_current=0 "
            "WHERE source_id=? AND is_current=1 "
            "AND natural_key NOT IN (SELECT k FROM _seen_keys)",
            (self.source_id,))
        if self.group == "epd":
            self.con.execute(
                "UPDATE epd_impacts SET is_current=0 "
                "WHERE source_id=? AND is_current=1 "
                "AND cert_key NOT IN (SELECT k FROM _seen_keys)",
                (self.source_id,))
        self.con.execute(
            "UPDATE products SET is_active=0 "
            "WHERE is_active=1 AND id IN ("
            " SELECT DISTINCT product_id FROM certifications "
            " WHERE source_id=? AND is_active=0) "
            "AND NOT EXISTS (SELECT 1 FROM certifications c2 "
            " WHERE c2.product_id=products.id AND c2.is_active=1)",
            (self.source_id,))
        self.con.execute("DROP TABLE IF EXISTS _seen_keys")


# ---------------------------------------------------------------------------
# 실행
# ---------------------------------------------------------------------------

def archive_file(group, path, basis, digest):
    folder = os.path.join(cfg.RAW_DIR, group)
    os.makedirs(folder, exist_ok=True)
    prefix = "{}_{}_".format(basis or "unknown", digest[:8])
    for name in os.listdir(folder):
        if name.startswith(prefix):
            return os.path.join(folder, name)
    base = re.sub(r"^\d{4}-\d{2}-\d{2}_[0-9a-f]{8}_", "", os.path.basename(path))
    target = os.path.join(folder, prefix + base)
    if not os.path.isfile(target):
        shutil.copy2(path, target)
        log("  원본 보관: {}".format(target))
    return target


def parser_for(group):
    return {
        "label": parse_label_file,
        "epd": parse_epd_file,
        "mat": parse_mat_file,
        "kaca": parse_hb_file,
    }[group]


def command_for(group, basis, file_path, use_api, cross_check, args):
    channel = "{}_api".format(group) if use_api else "{}_file".format(group)
    kind = "api" if use_api else "file"
    if group == "kaca":
        channel = "kaca_crawl"
        kind = "crawl"
    return {
        "group": group,
        "channel": channel,
        "kind": kind,
        "basis": basis,
        "file": file_path,
        "cross_check": cross_check,
    }


def load_jobs(args):
    jobs = []
    key = None
    sources = list(cfg.GROUPS) if args.source == "all" else [args.source]

    if args.file:
        for path in args.file:
            path = os.path.abspath(path)
            if not os.path.isfile(path):
                raise SystemExit("파일이 없습니다: {}".format(path))
            group = args.source
            if args.source == "all":
                group = classify_inbox(path)
                if group is None:
                    raise SystemExit("파일 종류를 알 수 없습니다: {}".format(path))
            basis = args.basis or cfg.basis_from_file(path)
            jobs.append(command_for(group, basis, path, False, False, args))

    if args.inbox:
        found = scan_inbox()
        for group, path, basis in found:
            jobs.append(command_for(group, args.basis or basis, path, False, False, args))

    if args.api:
        key = cfg.load_service_key()
        for group in sources:
            if group == "kaca":
                continue
            if group == "energy":
                jobs.append({"group": "energy", "channel": "energy_api", "kind": "api",
                             "basis": args.basis or "", "file": None, "cross_check": False})
                continue
            meta = cfg.GROUPS[group]["api"]
            log("API 수집: {} {}".format(group, meta["namespace"]))
            rows = fetch_odcloud(meta["namespace"], meta["uddi"], key)
            records = api_to_records(group, rows)
            basis = args.basis or api_basis(records)
            if args.cross_check:
                jobs.append({"group": group, "channel": "{}_api".format(group),
                             "kind": "api", "basis": basis, "file": None,
                             "cross_check": True, "records": records})
            else:
                jobs.append({"group": group, "channel": "{}_api".format(group),
                             "kind": "api", "basis": basis, "file": None,
                             "cross_check": False, "records": records})

    if args.source == "kaca" and not args.file and not args.inbox:
        path = os.path.join(cfg.ROOT, "data", "hb", "hb_items.jsonl")
        if os.path.isfile(path):
            basis = args.basis or datetime.fromtimestamp(
                os.path.getmtime(path)).strftime("%Y-%m-%d")
            jobs.append(command_for("kaca", basis, path, False, False, args))

    if args.source == "energy" and not args.api and not args.file:
        jobs.append({"group": "energy", "channel": "energy_api", "kind": "api",
                     "basis": args.basis or "", "file": None, "cross_check": False})

    if not jobs:
        raise SystemExit("수집할 대상이 없습니다. --file, --inbox, --api 중 하나를 쓰세요.")
    return jobs


def classify_inbox(path):
    name = os.path.basename(path).lower()
    for group, meta in cfg.GROUPS.items():
        for prefix in meta["prefixes"]:
            if name.startswith(prefix.lower()):
                return group
            if prefix.isascii() and prefix.lower() in name:
                return group
    for group, meta in cfg.GROUPS.items():
        for prefix in meta["prefixes"]:
            if prefix in os.path.basename(path):
                return group
    return None


def scan_inbox():
    cfg.ensure_dirs()
    candidates = []
    for name in os.listdir(cfg.INBOX_DIR):
        path = os.path.join(cfg.INBOX_DIR, name)
        if not os.path.isfile(path):
            continue
        if not name.lower().endswith((".xlsx", ".csv", ".jsonl", ".txt")):
            continue
        group = classify_inbox(path)
        if group is None:
            log("  [건너뜀] 종류 미확인: {}".format(name))
            continue
        basis = cfg.basis_from_file(path)
        candidates.append((group, path, basis))
    best = {}
    for group, path, basis in candidates:
        current = best.get(group)
        key = (basis or "", os.path.getmtime(path))
        if current is None or key > current[0]:
            best[group] = (key, path, basis)
    return [(group, item[1], item[2]) for group, item in best.items()]


def run_job(con, job, args, key):
    group = job["group"]
    meta = cfg.GROUPS[group]
    scheme = meta["scheme"]
    channel = job["channel"]
    kind = job["kind"]
    basis = job["basis"]
    records = job.get("records")
    path = job["file"]
    digest = ""
    size = 0

    if records is None:
        if group == "energy":
            log("에너지 API 수집")
            records = fetch_energy(key)
            if not basis:
                dates = []
                for record in records:
                    value = record["extra"].get("DATA_REG_DT", "")
                    if value[:10]:
                        dates.append(value[:10])
                basis = max(dates) if dates else cfg.TODAY
        else:
            if not os.path.isfile(path):
                raise SystemExit("파일이 없습니다: {}".format(path))
            digest = sha256_file(path)
            size = os.path.getsize(path)
            if not basis:
                basis = cfg.basis_from_file(path)
            log("파일 읽기: {} ({:,.0f} bytes)".format(os.path.basename(path), size))
            records = parser_for(group)(path, basis)
            archive_file(group, path, basis, digest)

    log("  기준일 {} / 행 {:,} / 채널 {}".format(basis or "(없음)", len(records), channel))
    if args.limit:
        records = records[:args.limit]
        log("  [테스트] 앞 {:,}행만 사용".format(len(records)))
    if path is None and not digest:
        digest = records_digest(records)
    certs = summarize(records)
    log("  고유 인증 {:,}".format(len(certs)))

    if job.get("cross_check"):
        return cross_check(con, group, channel, basis, records, certs, args)

    current = cfg.group_authority(con, group)
    same_hash = False
    if digest and current and current["source_id"] == channel:
        last = con.execute(
            "SELECT file_sha256, last_status FROM source_registry WHERE source_id=?",
            (channel,)).fetchone()
        same_hash = bool(
            last and last[0] == digest and last[1] in ("ok", "unchanged"))
    can, reason = cfg.decide_apply(
        basis, kind, current["basis_date"] if current else "",
        current["kind"] if current else "", same_hash)
    if not can and args.force_older and reason.startswith("현재"):
        can, reason = True, "강제 반영"
    if not can:
        log("  [건너뜀] {} ({})".format(reason, channel))
        mark_registry(con, channel, "unchanged" if same_hash else "skipped",
                      digest=digest)
        return {"status": "skipped", "reason": reason, "records": len(records),
                "certs": len(certs)}

    previous = con.execute(
        "SELECT record_count FROM source_registry WHERE source_id=?",
        (channel,)).fetchone()
    previous_count = previous[0] if previous else 0
    if current and current["source_id"] == channel:
        previous_count = max(previous_count, len(certs))
    problems = validate(records, group, previous_count, args.force_low)
    if problems:
        for problem in problems:
            log("  [검증 실패] {}".format(problem))
        mark_registry(con, channel, "failed", digest=digest)
        return {"status": "failed", "reason": "; ".join(problems),
                "records": len(records), "certs": len(certs)}

    if not args.apply:
        log("  [미리보기] 반영하지 않음. --apply를 붙이면 반영합니다.")
        mark_registry(con, channel, "dry_run", digest=digest)
        return {"status": "dry_run", "reason": reason, "records": len(records),
                "certs": len(certs), "new": stats_new(con, certs)}
    run_id = "{}_{}".format(datetime.now().strftime("%Y%m%dT%H%M%S"), channel)
    con.execute(
        "INSERT INTO ingest_runs (run_id,source_id,source_group,started_at,status,"
        "basis_date,kind,origin,file_name,file_sha256,file_bytes,rows_read,certs_read,"
        "is_authoritative,forced) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, channel, group, cfg.now_iso(), "running", basis or "", kind,
         "manual" if args.file else ("api" if kind == "api" else "file"),
         os.path.basename(path) if path else "", digest, size, len(records),
         len(certs), 1 if can else 0, 1 if args.force_older else 0))
    con.commit()

    applier = Applier(con, run_id, channel, group, scheme, basis, can,
                      args.force_older, apply=True)
    try:
        for record in records:
            applier.add(record)
        applier.finish(certs)
        con.execute(
            "UPDATE source_registry SET basis_date=?, collected_at=?, applied_at=?, "
            "last_run_id=?, last_status=?, record_count=?, file_sha256=? "
            "WHERE source_id=?",
            (basis, cfg.now_iso(), cfg.now_iso(), run_id, "ok", len(certs),
             digest or "", channel))
        refresh_authority(con, group)
        con.execute(
            "UPDATE ingest_runs SET finished_at=?, status=?, rows_new=?, rows_changed=?, "
            "rows_removed=?, rows_upserted=?, certs_new=?, certs_changed=?, "
            "certs_removed=?, error='' WHERE run_id=?",
            (cfg.now_iso(), "ok", applier.stats["certs_new"],
             applier.stats["certs_changed"], applier.stats["rows_removed"],
             applier.stats["certs_new"] + applier.stats["certs_changed"],
             applier.stats["certs_new_keys"], len(applier.changed_cert_keys),
             applier.stats["certs_removed"], run_id))
        con.commit()
    except Exception as error:
        con.rollback()
        con.execute(
            "UPDATE ingest_runs SET finished_at=?, status='failed', error=? WHERE run_id=?",
            (cfg.now_iso(), str(error)[:500], run_id))
        con.commit()
        raise

    log("  반영 완료: 신규 인증 {:,} / 신규 연결 {:,} / 변경 연결 {:,} / "
        "비활성 인증 {:,} / 신규 제품 {:,}".format(
            applier.stats["certs_new_keys"], applier.stats["certs_new"],
            applier.stats["certs_changed"], applier.stats["certs_removed"],
            applier.stats["products_new"]))
    log("  보조: 가격 {:,} / 탄소 {:,} / 영향 {:,} / 원본행 {:,}".format(
        applier.stats["prices_new"], applier.stats["carbon_new"],
        applier.stats["impacts"], applier.stats["source_records"]))
    return {"status": "ok", "reason": reason, "records": len(records),
            "certs": len(certs), "new": applier.stats["certs_new"],
            "new_certs": applier.stats["certs_new_keys"],
            "changed": applier.stats["certs_changed"],
            "removed": applier.stats["rows_removed"],
            "removed_certs": applier.stats["certs_removed"]}


def mark_registry(con, channel, status, digest=""):
    con.execute(
        "UPDATE source_registry SET collected_at=?, last_status=? WHERE source_id=?",
        (cfg.now_iso(), status, channel))
    if digest and status != "skipped":
        con.execute(
            "UPDATE source_registry SET file_sha256=? WHERE source_id=?",
            (digest, channel))
    con.commit()


def refresh_authority(con, group):
    auth = cfg.group_authority(con, group)
    con.execute(
        "UPDATE source_registry SET is_authoritative=0 WHERE source_group=?",
        (group,))
    if auth:
        con.execute(
            "UPDATE source_registry SET is_authoritative=1 WHERE source_id=?",
            (auth["source_id"],))


def stats_new(con, certs):
    keys = list(certs.keys())
    if not keys:
        return 0
    existing = set()
    for index in range(0, len(keys), 500):
        chunk = keys[index:index + 500]
        marks = ",".join("?" for _ in chunk)
        for row in con.execute(
                "SELECT DISTINCT cert_key FROM certifications WHERE cert_key IN ({})".format(marks),
                chunk):
            existing.add(row[0])
    return len(set(keys) - existing)


def cross_check(con, group, channel, basis, records, certs, args):
    api_keys = set(certs.keys())
    current = con.execute(
        "SELECT source_id, basis_date FROM source_registry "
        "WHERE source_group=? AND is_authoritative=1", (group,)).fetchone()
    if not current:
        log("  [교차확인] 비교할 파일 기준 자료가 없습니다.")
        return {"status": "cross_check", "records": len(records), "certs": len(api_keys)}
    file_source = current[0]
    file_keys = set(
        row[0] for row in con.execute(
            "SELECT DISTINCT cert_key FROM source_records "
            "WHERE source_id=? AND is_current=1", (file_source,)))
    if not file_keys:
        file_keys = set(
            row[0] for row in con.execute(
                "SELECT DISTINCT cert_key FROM certifications "
                "WHERE source_id=? AND is_current=1", (file_source,)))
    common = api_keys & file_keys
    api_only = api_keys - file_keys
    file_only = file_keys - api_keys
    log("  [교차확인] API {}건 / 파일 {}건".format(len(api_keys), len(file_keys)))
    log("    공통 {:,} / API만 {:,} / 파일만 {:,}".format(
        len(common), len(api_only), len(file_only)))
    run_id = "{}_{}".format(datetime.now().strftime("%Y%m%dT%H%M%S"), channel)
    con.execute(
        "INSERT INTO ingest_runs (run_id,source_id,source_group,started_at,finished_at,"
        "status,basis_date,kind,origin,rows_read,certs_read,rows_new,rows_removed,"
        "is_authoritative,error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)",
        (run_id, channel, group, cfg.now_iso(), cfg.now_iso(), "cross_check",
         basis or "", "api", "api", len(records), len(api_keys), len(api_only),
         len(file_only),
         "공통 {} / API만 {} / 파일만 {}".format(
             len(common), len(api_only), len(file_only))))
    con.commit()
    return {"status": "cross_check", "records": len(records), "certs": len(api_keys),
            "common": len(common), "api_only": len(api_only),
            "file_only": len(file_only)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", default="all",
                        choices=["all", "mat", "label", "epd", "kaca", "energy"])
    parser.add_argument("--file", action="append")
    parser.add_argument("--basis")
    parser.add_argument("--api", action="store_true")
    parser.add_argument("--inbox", action="store_true")
    parser.add_argument("--cross-check", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--force-older", action="store_true")
    parser.add_argument("--force-low", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--db", default=cfg.DB_PATH)
    args = parser.parse_args()

    init_log()
    if not os.path.isfile(args.db):
        raise SystemExit("DB가 없습니다: {}".format(args.db))
    con = sqlite3.connect(args.db, timeout=120)
    try:
        tables = {row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "source_registry" not in tables:
            raise SystemExit(
                "수집 스키마가 없습니다. 먼저 python migrate.py 를 실행하세요.")

        key = cfg.load_service_key() if (args.api or args.source == "energy") else ""
        jobs = load_jobs(args)
        results = []
        for job in jobs:
            results.append(run_job(con, job, args, key))
    finally:
        con.close()

    log("")
    log("=" * 70)
    log("요약")
    for result in results:
        log("  {:<12} {:<8} 행 {:>8,} 인증 {:>7,} {}".format(
            result.get("status", ""), result.get("reason", "")[:20],
            result.get("records", 0), result.get("certs", 0),
            "" if "new" not in result else
            "신규 인증 {} / 신규 연결 {} / 비활성 인증 {}".format(
                result.get("new_certs", 0), result.get("new", 0),
                result.get("removed_certs", 0))))
    if args.apply:
        log("  DB: {}".format(args.db))
    else:
        log("  미리보기만 했습니다. 반영하려면 --apply")
    if any(result.get("status") == "failed" for result in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
