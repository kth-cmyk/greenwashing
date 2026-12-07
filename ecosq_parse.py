# -*- coding: utf-8 -*-
"""에코스퀘어 첨부파일(엑셀·PDF·HWP)을 DB 행으로 바꾼다.

- 환경표지 인증제품현황: 월별 스냅샷 엑셀
- 환경성적표지 인증제품현황: 월별 스냅샷 엑셀
- 인증취소 공고: PDF/HWP 표

파일 형식이 2012년부터 지금까지 조금씩 달라서, 열 이름을 보고
대상 열을 찾는다. 병합 셀로 비어 있는 값은 이전 행 값을 이어받는다.
"""

import datetime
import html
import json
import os
import re
import subprocess
import tempfile
import zipfile

import openpyxl
import xlrd
from lxml import etree

try:
    import pdfplumber
except ImportError:  # PDF 취소 공고를 읽지 않을 때는 없어도 된다.
    pdfplumber = None


# ---------------------------------------------------------------------------
# 공통
# ---------------------------------------------------------------------------

def text(value):
    if value is None:
        return ""
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return ("%f" % value).rstrip("0").rstrip(".")
    if isinstance(value, datetime.datetime):
        return value.date().isoformat()
    if isinstance(value, datetime.date):
        return value.isoformat()
    return str(value).replace("\xa0", " ").strip()


def norm_header(value):
    value = text(value).lower()
    return re.sub(r"[\s\.\-_/\(\)\[\]{}<>·,:'\"]+", "", value)


def norm_date(value):
    value = text(value)
    if not value:
        return ""
    m = re.search(r"(\d{4})\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})", value)
    if m:
        y, mo, d = (int(x) for x in m.groups())
        try:
            return datetime.date(y, mo, d).isoformat()
        except ValueError:
            return ""
    m = re.search(r"^(\d{4})(\d{2})(\d{2})$", value)
    if m:
        y, mo, d = (int(x) for x in m.groups())
        try:
            return datetime.date(y, mo, d).isoformat()
        except ValueError:
            return ""
    return ""


def safe_json(value):
    return json.dumps(value, ensure_ascii=False, default=str)


def snapshot_date_from_title(title, fallback=""):
    title = text(title)
    patterns = [
        r"\((\d{4})\s*[.\-/]\s*(\d{1,2})\s*[.\-/]\s*(\d{1,2})",
        r"(\d{4})\s*[.\-/]\s*(\d{1,2})\s*[.\-/]\s*(\d{1,2})\s*기준",
    ]
    for pattern in patterns:
        m = re.search(pattern, title)
        if m:
            y, mo, d = (int(x) for x in m.groups())
            try:
                return datetime.date(y, mo, d).isoformat()
            except ValueError:
                pass
    return norm_date(fallback)


# ---------------------------------------------------------------------------
# 엑셀 공통
# ---------------------------------------------------------------------------

LABEL_ALIASES = {
    "category": ["대상제품군", "대상제품명", "대상제품", "제품군"],
    "company": ["업체명", "기업명", "업체"],
    "product": ["제품명표기명", "제품명", "인증제품명", "상표명", "기본상표명"],
    "model": ["규격모델모델번호", "규격모델", "모델번호", "규격"],
    "product_type": ["제품구분", "기본제품"],
    "purpose": ["용도"],
    "cert_no": ["인증번호", "인증서번호"],
    "cert_reason": ["인증사유"],
    "cert_start": ["인증시작일"],
    "cert_end": ["인증종료일"],
    "first_cert_date": ["최초인증일"],
    "business_no": ["사업자등록번호", "사업자등록증"],
    "region": ["공장지역구분", "지역본사", "지역"],
    "factory": ["공장구분"],
}

EPD_ALIASES = {
    "company": ["기업명"],
    "business_no": ["사업자등록번호", "사업자등록증"],
    "impact_category": ["영향범주"],
    "cert_type": ["인증구분"],
    "cert_no": ["인증번호", "인증서번호"],
    "product_group": ["제품군"],
    "product": ["인증제품명", "제품명", "기본상표명"],
    "factory_address": ["공장주소"],
}

CARRY_LABEL = ["category", "company", "product_type", "purpose",
               "cert_no", "cert_reason", "cert_start", "cert_end",
               "first_cert_date", "business_no", "region", "factory"]
CARRY_EPD = ["company", "business_no", "impact_category", "cert_type",
             "cert_no", "product_group", "factory_address"]


def map_headers(row, aliases):
    mapping = {}
    for index, cell in enumerate(row):
        key = norm_header(cell)
        if not key:
            continue
        for field, names in aliases.items():
            if field in mapping:
                continue
            for name in sorted(names, key=lambda x: len(norm_header(x)), reverse=True):
                alias = norm_header(name)
                if key == alias or key.startswith(alias):
                    mapping[field] = index
                    break
    return mapping


def find_header(rows, aliases, required):
    best = None
    for index, row in enumerate(rows):
        mapping = map_headers(row, aliases)
        if all(field in mapping for field in required):
            score = len(mapping)
            if best is None or score > best[0]:
                best = (score, index, mapping)
    if best:
        return best[1], best[2]
    return None, {}


def _row_values_xlsx(ws):
    for row in ws.iter_rows(values_only=True):
        yield [text(v) for v in row]


def _row_values_xls(sheet, book):
    for r in range(sheet.nrows):
        values = []
        for c in range(sheet.ncols):
            cell = sheet.cell(r, c)
            if cell.ctype == xlrd.XL_CELL_DATE:
                try:
                    values.append(xlrd.xldate_as_datetime(
                        cell.value, book.datemode).date().isoformat())
                except Exception:
                    values.append(text(cell.value))
            else:
                values.append(text(cell.value))
        yield values


def iter_excel_rows(path):
    """(sheet_name, rows generator)를 순서대로 돌려준다.

    게시판 첨부파일은 확장자와 실제 형식이 다른 경우가 있다.
    파일 앞부분을 보고 xlsx(zip)와 xls(OLE)를 구분한다.
    """
    with open(path, "rb") as f:
        signature = f.read(8)
    is_xlsx = signature[:4] == b"PK\x03\x04" or zipfile.is_zipfile(path)
    if is_xlsx:
        # 확장자가 .xls여도 실제 내용이 xlsx인 첨부파일이 있다.
        # openpyxl은 확장자를 보고 거부하므로 파일 객체로 넘긴다.
        import io
        with open(path, "rb") as f:
            data = f.read()
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        try:
            for ws in wb.worksheets:
                yield ws.title, _row_values_xlsx(ws)
        finally:
            wb.close()
        return
    if signature[:4] == b"\xd0\xcf\x11\xe0":
        book = xlrd.open_workbook(path, on_demand=True)
        try:
            for sheet in book.sheets():
                yield sheet.name, _row_values_xls(sheet, book)
        finally:
            book.release_resources()
        return
    raise RuntimeError("엑셀 형식을 알 수 없습니다: {}".format(path))


def parse_label_excel(path, snapshot_date, source_file):
    records = []
    for sheet_name, rows in iter_excel_rows(path):
        buffer = []
        header_index = None
        mapping = {}
        for index, row in enumerate(rows):
            buffer.append(row)
            if index >= 40:
                break
        header_index, mapping = find_header(
            buffer, LABEL_ALIASES, ("category", "company", "product"))
        if header_index is None:
            continue
        carry = {}
        cert_seen = ""
        for row_no, row in enumerate(buffer[header_index + 1:], header_index + 2):
            rec = _label_row(row, mapping)
            if not rec:
                continue
            rec["snapshot_date"] = snapshot_date
            rec["source_file"] = os.path.basename(source_file)
            rec["sheet_name"] = sheet_name
            rec["row_no"] = row_no
            _carry_label(rec, carry, cert_seen)
            cert_seen = rec.get("cert_no") or cert_seen
            records.append(rec)
        # 헤더 이후 남은 행
        row_no = header_index + 1 + len(buffer[header_index + 1:])
        for row in rows:
            row_no += 1
            rec = _label_row(row, mapping)
            if not rec:
                continue
            rec["snapshot_date"] = snapshot_date
            rec["source_file"] = os.path.basename(source_file)
            rec["sheet_name"] = sheet_name
            rec["row_no"] = row_no
            _carry_label(rec, carry, cert_seen)
            cert_seen = rec.get("cert_no") or cert_seen
            records.append(rec)
    return records


def _label_row(row, mapping):
    def get(field):
        index = mapping.get(field)
        if index is None or index >= len(row):
            return ""
        return _clean_value(row[index])

    product = get("product")
    model = get("model")
    if not product and not model:
        return None
    if any(word in product for word in ("총계", "합계", "소계")):
        return None
    return {
        "category": get("category"),
        "company": get("company"),
        "product_name": product,
        "model": model,
        "product_type": get("product_type"),
        "purpose": get("purpose"),
        "cert_no": get("cert_no"),
        "cert_reason": get("cert_reason"),
        "cert_start": norm_date(get("cert_start")),
        "cert_end": norm_date(get("cert_end")),
        "first_cert_date": norm_date(get("first_cert_date")),
        "business_no": get("business_no"),
        "region": get("region"),
        "factory": get("factory"),
    }


def _carry_label(rec, carry, previous_cert):
    cert_no = rec.get("cert_no") or ""
    if cert_no and cert_no != previous_cert:
        for field in ("cert_reason", "cert_start", "cert_end", "first_cert_date"):
            carry.pop(field, None)
    for field in CARRY_LABEL:
        value = rec.get(field) or ""
        if value:
            carry[field] = value
        elif field in carry:
            rec[field] = carry[field]
    rec["cert_no"] = rec.get("cert_no") or ""


def parse_epd_excel(path, snapshot_date, source_file):
    records = []
    for sheet_name, rows in iter_excel_rows(path):
        buffer = []
        for index, row in enumerate(rows):
            buffer.append(row)
            if index >= 40:
                break
        header_index, mapping = find_header(
            buffer, EPD_ALIASES, ("company", "cert_no", "product"))
        if header_index is None:
            continue
        carry = {}
        for row_no, row in enumerate(buffer[header_index + 1:], header_index + 2):
            rec = _epd_row(row, mapping)
            if not rec:
                continue
            rec["snapshot_date"] = snapshot_date
            rec["source_file"] = os.path.basename(source_file)
            rec["sheet_name"] = sheet_name
            rec["row_no"] = row_no
            _carry_epd(rec, carry)
            if not rec.get("cert_no"):
                continue
            records.append(rec)
        row_no = header_index + 1 + len(buffer[header_index + 1:])
        for row in rows:
            row_no += 1
            rec = _epd_row(row, mapping)
            if not rec:
                continue
            rec["snapshot_date"] = snapshot_date
            rec["source_file"] = os.path.basename(source_file)
            rec["sheet_name"] = sheet_name
            rec["row_no"] = row_no
            _carry_epd(rec, carry)
            if not rec.get("cert_no"):
                continue
            records.append(rec)
    return records


def _epd_row(row, mapping):
    def get(field):
        index = mapping.get(field)
        if index is None or index >= len(row):
            return ""
        return _clean_value(row[index])

    product = get("product")
    cert_no = get("cert_no")
    if not product:
        return None
    return {
        "company": get("company"),
        "business_no": get("business_no"),
        "impact_category": get("impact_category"),
        "cert_type": get("cert_type"),
        "cert_no": cert_no,
        "product_group": get("product_group"),
        "product_name": product,
        "factory_address": get("factory_address"),
    }


def _carry_epd(rec, carry):
    for field in CARRY_EPD:
        value = rec.get(field) or ""
        if value:
            carry[field] = value
        elif field in carry:
            rec[field] = carry[field]


# ---------------------------------------------------------------------------
# 취소 공고 (PDF/HWP)
# ---------------------------------------------------------------------------

CANCEL_ALIASES = {
    "category": ["대상제품군", "제품군"],
    "company": ["기업명"],
    "product": ["기본상표명", "제품명", "상표명"],
    "cert_type": ["인증구분"],
    "cert_no": ["인증번호", "인증서번호"],
    "reason": ["인증취소사유", "취소사유"],
    "cancel_date": ["인증취소일", "취소일"],
}


CANCEL_REASON_PATTERNS = [
    r"(?:EL\d{3}\s*)?공통\s*기준[^.]{0,40}?(?:부적합|거부)",
    r"(?:환경|품질)\s*관련\s*(?:인증\s*)?기준\s*부적합",
    r"사후\s*관리\s*거부",
    r"기\s*인증\s*내용과\s*다른\s*재료\s*사용",
    r"(?:환경|품질)\s*관련\s*인증\s*기준\s*부적합",
]

# 텍스트 추출이 깨지는 PDF 1건. 표를 눈으로 확인해 옮겼다.
MANUAL_CANCEL_ROWS = {
    4559: [
        {"category": "EL307. 액상 세탁용 세제", "company": "㈜동방비앤에이지",
         "product_name": "무솔세탁세제", "cert_no": "22894",
         "reason": "품질 관련 인증기준 부적합", "cancel_date": "2022-11-03",
         "row_no": 1},
        {"category": "EL223. 대변기", "company": "㈜세림산업",
         "product_name": "C194", "cert_no": "20276",
         "reason": "품질 관련 인증기준 부적합", "cancel_date": "2022-11-03",
         "row_no": 2},
        {"category": "EL221. 수도꼭지", "company": "㈜제이에스엘인더스트리",
         "product_name": "B1-3800 [E2,E3,D2,D3] / A1-3600 [C1-3600, F1-3600]",
         "cert_no": "23866",
         "reason": "EL221 공통기준 4항, 환경관련 인증기준 부적합",
         "cancel_date": "2022-11-03", "row_no": 3},
        {"category": "EL221. 수도꼭지", "company": "그린ENG",
         "product_name": "KGR 231 [SGR 301, SGR 627]", "cert_no": "23896",
         "reason": "EL221 공통기준 4항, 환경관련 인증기준 부적합",
         "cancel_date": "2022-11-03", "row_no": 4},
    ],
}


def _clean_reason(value):
    value = re.sub(r"\s+", " ", value or "").strip()
    value = re.sub(r"^[,\s]+|[,\s]+$", "", value)
    return value


def _parse_cancel_pdf_text(path, source_file, source_post):
    """표 구조가 깨진 PDF에서 인증번호·사유·취소일만 뽑는다."""
    if pdfplumber is None:
        return []
    text = ""
    with pdfplumber.open(path) as pdf:
        parts = []
        for page in pdf.pages:
            parts.append(page.extract_text() or "")
        text = "\n".join(parts)
    text = text.replace("\xa0", " ")
    if len(re.findall(r"[가-힣]", text)) < 20:
        return []
    matches = list(re.finditer(r"\[\s*제?\s*(\d{2,})\s*호?\s*\]", text))
    if not matches:
        return []
    records = []
    previous_reason = ""
    previous_date = ""
    for index, match in enumerate(matches):
        start = match.start()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        window = text[start:end]
        flat = re.sub(r"\s+", " ", window)
        reason = ""
        if re.search(r"사후\s*관리\s*거부", flat):
            reason = "사후 관리 거부"
        elif re.search(r"다른\s*재료\s*사용", flat):
            reason = "기 인증 내용과 다른 재료 사용"
        elif re.search(r"공통\s*기준", flat) and "부적합" in flat:
            reason = "공통 기준, 환경 관련 기준 부적합"
        elif re.search(r"환경\s*관련", flat) and "부적합" in flat:
            reason = "환경 관련 기준 부적합"
        elif re.search(r"품질\s*관련", flat) and "부적합" in flat:
            reason = "품질 관련 기준 부적합"
        elif "부적합" in flat:
            reason = "인증기준 부적합"
        dates = re.findall(r"(20\d{2})\.\s*(\d{1,2})\.\s*(\d{1,2})", window)
        cancel_date = ""
        if dates:
            y, mo, d = dates[-1]
            cancel_date = norm_date("{}.{}.{}".format(y, mo, d))
        if not cancel_date:
            cancel_date = previous_date
        if not reason:
            reason = previous_reason
        previous_reason = reason or previous_reason
        previous_date = cancel_date or previous_date
        records.append({
            "category": "", "company": "", "product_name": "",
            "cert_type": "", "cert_no": match.group(1),
            "reason": reason, "cancel_date": cancel_date,
            "row_no": index + 1,
        })
    return records


def parse_cancel_pdf(path, source_file, source_post):
    if pdfplumber is None:
        raise RuntimeError("pdfplumber가 필요합니다.")
    if source_post in MANUAL_CANCEL_ROWS:
        return [dict(row) for row in MANUAL_CANCEL_ROWS[source_post]]
    records = []
    with pdfplumber.open(path) as pdf:
        for page_no, page in enumerate(pdf.pages, 1):
            for table_no, table in enumerate(page.extract_tables() or [], 1):
                records.extend(_parse_cancel_table(
                    table, source_file, source_post, page_no, table_no))
    if not records:
        records = _parse_cancel_pdf_text(path, source_file, source_post)
    return records


def _tables_from_content_root(root, source_file, source_post):
    ns = {
        "table": "urn:oasis:names:tc:opendocument:xmlns:table:1.0",
        "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0",
    }
    records = []
    for table_no, table in enumerate(root.findall(".//table:table", ns), 1):
        rows = []
        for row in table.findall("table:table-row", ns):
            cells = []
            for cell in row.findall("table:table-cell", ns):
                value = " ".join(
                    t.strip() for t in cell.itertext() if t.strip())
                value = re.sub(r"\s+", " ", value).strip()
                span = int(cell.get(
                    "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}number-columns-spanned") or 1)
                cells.append(value)
                cells.extend([""] * (span - 1))
            rows.append(cells)
        records.extend(_parse_cancel_table(
            rows, source_file, source_post, 1, table_no))
    return records


def parse_cancel_hwp(path, source_file, source_post, python_exe=None, pythonpath=None):
    """HWP에서 content.xml만 뽑아 표를 읽는다.

    pyhwp의 ODT 패키지 변환은 오래된 HWP에서 RelaxNG 검증에 실패한다.
    hwp5_content.py는 검증을 끄고 content.xml만 만들므로 표를 안정적으로 읽는다.
    """
    python_exe = python_exe or os.environ.get("PYHWP_PYTHON")
    pythonpath = pythonpath or os.environ.get("PYHWP_PATH")
    if not python_exe or not pythonpath:
        raise RuntimeError(
            "HWP를 읽으려면 PYHWP_PYTHON과 PYHWP_PATH 환경변수가 필요합니다.")
    helper = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hwp5_content.py")
    fd, xml_path = tempfile.mkstemp(suffix=".xml")
    os.close(fd)
    env = os.environ.copy()
    env["PYTHONPATH"] = pythonpath
    try:
        proc = subprocess.run(
            [python_exe, helper, path, xml_path],
            capture_output=True, text=True, env=env, timeout=120)
        if not os.path.exists(xml_path) or os.path.getsize(xml_path) < 100:
            raise RuntimeError("HWP 변환 실패: {}".format(proc.stderr.strip()[:300]))
        root = etree.parse(xml_path).getroot()
        return _tables_from_content_root(root, source_file, source_post)
    finally:
        try:
            os.remove(xml_path)
        except OSError:
            pass


def _parse_cancel_table(table, source_file, source_post, page_no, table_no):
    if not table:
        return []
    # 표 앞부분에서 머리글 행을 찾는다.
    header_index = None
    mapping = {}
    for index, row in enumerate(table[:8]):
        candidate = [text(c) for c in row]
        m = map_headers(candidate, CANCEL_ALIASES)
        if "company" in m and ("reason" in m or "cancel_date" in m):
            header_index, mapping = index, m
            break
    if header_index is None:
        return []
    records = []
    carry = {}
    for row_no, row in enumerate(table[header_index + 1:], header_index + 2):
        row = [text(c) for c in row]
        rec = _cancel_row(row, mapping)
        if not rec:
            continue
        _carry_cancel(rec, carry)
        rec["source_file"] = os.path.basename(source_file)
        rec["source_post"] = source_post
        rec["source_page"] = page_no
        rec["source_table"] = table_no
        rec["row_no"] = row_no
        records.append(rec)
    return records


def _extract_cert_no(value):
    value = text(value)
    m = re.search(
        r"\[\s*(?:EL|제)?\s*([A-Za-z]{0,3}\s*\d{2,}[A-Za-z0-9\-]*)\s*호?\s*\]",
        value)
    if m:
        return re.sub(r"\s+", "", m.group(1))
    return ""


def _clean_value(value):
    return re.sub(r"\s+", " ", html.unescape(text(value))).strip()


def _cancel_row(row, mapping):
    def get(field):
        index = mapping.get(field)
        if index is None or index >= len(row):
            return ""
        return row[index]

    company = get("company")
    product = get("product")
    cert_no = get("cert_no")
    if not cert_no and company:
        cert_no = _extract_cert_no(company)
    if not company and not product and not cert_no:
        return None
    return {
        "category": _clean_value(get("category")),
        "company": re.sub(r"\s*\[.*?\]\s*", " ", _clean_value(company)).strip(),
        "product_name": _clean_value(product),
        "cert_type": _clean_value(get("cert_type")),
        "cert_no": cert_no,
        "reason": _clean_value(get("reason")),
        "cancel_date": norm_date(get("cancel_date")),
    }


def _carry_cancel(rec, carry):
    for field in ("category", "company", "product", "cert_type", "cert_no",
                  "reason", "cancel_date"):
        value = rec.get(field) or ""
        if value:
            carry[field] = value
        elif field in carry:
            rec[field] = carry[field]
