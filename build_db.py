# -*- coding: utf-8 -*-
"""
build_db.py — 원본 데이터(엑셀/CSV)를 정규화·중복병합하여 SQLite DB(greenwashing.db)를 만든다.

처리 순서
  1) 모든 원본 파일 → 통합 레코드(출처, 스킴, 제품명, 업체, 인증번호, 가격, 탄소값...)
  2) 정규화 (제품명/업체명/인증번호 통일)
  3) 중복 병합
     - 같은 인증번호(스킴 내) → 같은 인증
     - 같은 제품+업체 → 같은 제품 (인증번호가 연결된 경우 키도 통합)
     - 겹치지 않는 필드는 모두 보존 (extra JSON)
     - 충돌 시 최신 자료 우선 (인증종료일 빠른 순, 출처 파일 최신 순) + 리포트 기록
  4) SQLite 저장 + 병합 리포트

실행: python build_db.py
"""

import os
import re
import json
import sqlite3
import warnings

import pandas as pd

import product_categories

warnings.filterwarnings("ignore")

DB_PATH = "greenwashing.db"
REPORT_PATH = "merge_report.csv"

# 출처 파일과 기준 날짜 (충돌 시 최신 파일 우선)
SOURCES = {
    "한국환경산업기술용_친환경건설자재정보_20260610.csv": "2026-06-10",
    "한국환경산업기술원_친환경건설자재정보_20260610.csv": "2026-06-10",
    "2026 친환경건설자재정보 DB.csv": "2026-06-10",
    "2026greeninfo_excel.xlsx": "2026-06-01",
    "붙임. 환경표지 인증제품 현황(20260930).xlsx": "2026-09-30",
    "붙임. 환경성적표지 유효인증 제품목록(2026.9.30.)_홈페이지.xlsx": "2026-09-30",
}

# 통합 레코드 컬럼
UNIFIED_COLS = [
    "source", "source_date", "scheme", "name", "name_match", "company", "company_match",
    "model", "spec", "category", "purpose", "g2b_id",
    "cert_no", "cert_match", "cert_start", "cert_end", "cert_reason", "cert_type",
    "price", "vat", "unit", "stage", "region",
    "carbon_value", "carbon_unit", "extra",
]


# ---------------------------------------------------------------------------
# 정규화 함수
# ---------------------------------------------------------------------------

def norm_text(s):
    """앞뒤 공백 제거 + 내부 연속 공백 1개로."""
    if s is None:
        return ""
    s = str(s).strip()
    if s.lower() in ("nan", "none", "nat"):
        return ""
    return " ".join(s.split())


def norm_match(s):
    """비교용: 대문자 + 기호 제거 (한글/영문/숫자만 남김)."""
    s = norm_text(s).upper()
    return "".join(ch for ch in s if ch.isalnum())


def norm_cert(s):
    """인증번호 비교용: 공백·하이픈·'호' 제거, 대문자."""
    s = norm_text(s).upper().replace(" ", "").replace("-", "").replace("호", "")
    return s


def parse_date(s):
    """여러 형태의 날짜 → 'YYYY-MM-DD' 문자열 (실패 시 '')."""
    if s is None:
        return ""
    if isinstance(s, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", s.strip()):
        return s.strip()
    d = pd.to_datetime(s, errors="coerce")
    if pd.isna(d):
        return ""
    return d.strftime("%Y-%m-%d")


def to_float(s):
    """'1,234원' 같은 문자열 → float (실패 시 None)."""
    if s is None or s == "":
        return None
    try:
        return float(re.sub(r"[^\d.]", "", str(s)))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 엑셀 공통 로더
# ---------------------------------------------------------------------------

def read_any_xlsx(path, sheet):
    """엑셀 시트를 읽어 헤더 행을 자동 탐지한다."""
    raw = pd.read_excel(path, sheet_name=sheet, header=None)
    header_idx = None
    for i in range(min(12, len(raw))):
        joined = " ".join(norm_text(v) for v in raw.iloc[i].tolist())
        if "인증번호" in joined and "제품" in joined:
            header_idx = i
            break
    if header_idx is None:
        return None, "헤더 행을 찾지 못함"
    base_names = [norm_text(v) if norm_text(v) else "col%d" % j
                  for j, v in enumerate(raw.iloc[header_idx].tolist())]
    names = []
    for base in base_names:
        suffix = sum(1 for name in names if name == base or name.startswith(base + "."))
        names.append(base if suffix == 0 else "{}.{}".format(base, suffix))
    df = raw.iloc[header_idx + 1:].copy()
    df.columns = names
    df = df.dropna(how="all")
    return df, "헤더행 %d" % (header_idx + 1)


def resolve_cols(df, mapping):
    """각 필드에 대응하는 실제 컬럼명을 한 번만 찾아 둔다.

    키워드 순서를 우선한다. 같은 이름이 여러 번 나오면 .1, .2 접미사가 붙으므로
    총량.1처럼 정확한 열을 먼저 지정할 수 있다.
    """
    resolved = {}
    for field, kws in mapping.items():
        col = None
        for kw in kws:
            for c in df.columns:
                if str(c) == str(kw):
                    col = c
                    break
            if col is not None:
                break
        if col is None:
            for kw in kws:
                for c in df.columns:
                    if str(kw) in str(c):
                        col = c
                        break
                if col is not None:
                    break
        resolved[field] = col
    return resolved


def make_records(source, df, scheme, mapping):
    """출처 DataFrame → 통합 레코드 리스트."""
    source_date = SOURCES.get(source, "")
    cols = resolve_cols(df, mapping)
    extra_cols = [c for c in df.columns if c not in {v for v in cols.values() if v}]
    rows = []

    for r in df.to_dict("records"):
        def val(field):
            c = cols.get(field)
            if c is None:
                return ""
            return norm_text(r.get(c))

        name = val("name")
        if name == "":
            continue

        extra = {}
        for c in extra_cols:
            v = norm_text(r.get(c))
            if v:
                extra[str(c)] = v

        cert_no = val("cert_no")
        cert_reason = val("cert_reason")
        cert_type = val("cert_type")
        if scheme == "환경성적표지" and not cert_type:
            if "저탄소" in cert_no or "저탄소" in cert_reason:
                cert_type = "저탄소제품"
            else:
                cert_type = "환경성적"

        rows.append({
            "source": source,
            "source_date": source_date,
            "scheme": scheme,
            "name": name,
            "name_match": norm_match(name),
            "company": val("company"),
            "company_match": norm_match(val("company")),
            "model": val("model"),
            "spec": val("spec"),
            "category": val("category"),
            "purpose": val("purpose"),
            "g2b_id": val("g2b"),
            "cert_no": cert_no,
            "cert_match": norm_cert(cert_no),
            "cert_start": parse_date(val("cert_start")),
            "cert_end": parse_date(val("cert_end")),
            "cert_reason": cert_reason,
            "cert_type": cert_type,
            "price": to_float(val("price")),
            "vat": val("vat"),
            "unit": val("unit"),
            "stage": val("stage"),
            "region": val("region"),
            "carbon_value": to_float(val("carbon")),
            "carbon_unit": val("carbon_unit"),
            "extra": json.dumps(extra, ensure_ascii=False),
        })
    return rows


# ---------------------------------------------------------------------------
# 출처별 로딩
# ---------------------------------------------------------------------------

CSV_MAPPING = {
    "name": ["인증제품명"], "company": ["인증업체명"], "model": [], "spec": ["제품규격"],
    "category": ["공종명", "중분류"], "purpose": [], "g2b": ["물품식별번호"],
    "cert_no": ["인증번호"], "cert_start": ["인증시작"], "cert_end": ["인증종료"],
    "cert_reason": [], "cert_type": [], "price": ["공급가격"], "vat": ["부가가치세"], "unit": ["단위"],
    "stage": ["조사단계"], "region": ["수도장소"], "carbon": [], "carbon_unit": [],
}

GREENINFO_MAPPING = {
    "name": ["인증제품명"], "company": ["인증업체명"], "model": ["브랜드명"],
    "spec": ["제품규격"], "category": ["공종별", "대분류", "품종"],
    "purpose": ["용도"], "g2b": ["G2B", "물품식별번호"],
    "cert_no": ["인증번호"], "cert_start": ["인증시작"], "cert_end": ["인증종료"],
    "cert_reason": ["인증사유"], "cert_type": [], "price": ["공급가격"], "vat": ["부가가치세"],
    "unit": ["단위"], "stage": ["조사단계"], "region": ["수도장소"],
    "carbon": [], "carbon_unit": [],
}

ENVMARK_MAPPING = {   # 환경표지 인증제품 현황 - 세부내역
    "name": ["제품명"], "company": ["업체명"], "model": ["세부모델", "품번"],
    "spec": [], "category": ["대상제품군"], "purpose": ["용도"], "g2b": [],
    "cert_no": ["인증번호"], "cert_start": ["인증시작", "최초인증"],
    "cert_end": ["인증종료"], "cert_reason": ["인증사유"], "cert_type": [],
    "price": [], "vat": [], "unit": [], "stage": [], "region": ["공장지역"],
    "carbon": [], "carbon_unit": [],
}

CARBON_MAPPING = {    # 환경성적표지 유효인증 목록
    "name": ["인증제품명", "제품명"], "company": ["기업명", "업체명"], "model": [],
    "spec": [], "category": ["제품군"], "purpose": [], "g2b": [],
    "cert_no": ["인증번호"], "cert_start": ["시작"], "cert_end": ["종료"],
    "cert_reason": ["영향범주", "인증구분"], "cert_type": ["영향범주"],
    "price": [], "vat": [], "unit": [], "stage": [], "region": ["공장주소"],
    "carbon": ["총량.1", "총량"], "carbon_unit": ["단위.1", "단위"],
}


def load_all():
    """모든 출처 → (통합 레코드 DataFrame, 출처 통계 DataFrame)."""
    all_rows = []
    stats = []

    def add(name, rows, note):
        stats.append({"file": name, "records": len(rows), "note": note})
        print("  - %-60s %8d건 (%s)" % (name[:60], len(rows), note))

    # 1) CSV 두 개
    for f in ["한국환경산업기술원_친환경건설자재정보_20260610.csv", "2026 친환경건설자재정보 DB.csv"]:
        if not os.path.exists(f):
            continue
        df = pd.read_csv(f, encoding="utf-8-sig", dtype=str)
        rows = make_records(f, df, "GR", CSV_MAPPING)
        add(f, rows, "CSV 15열")
        all_rows += rows

    # 2) 2026greeninfo_excel.xlsx (2시트)
    f = "2026greeninfo_excel.xlsx"
    if os.path.exists(f):
        for sn, scheme in [("환경표지 및 GR인증", "GR"), ("환경성적표지(저탄소)", "환경성적표지")]:
            df, note = read_any_xlsx(f, sn)
            if df is None:
                add(f + " [%s]" % sn, [], note + " → 건너뜀")
                continue
            rows = make_records(f, df, scheme, GREENINFO_MAPPING)
            add(f + " [%s]" % sn, rows, note)
            all_rows += rows

    # 3) 환경표지 인증제품 현황
    f = "붙임. 환경표지 인증제품 현황(20260930).xlsx"
    if os.path.exists(f):
        df = pd.read_excel(f, sheet_name="세부내역", header=0, dtype=str)
        rows = make_records(f, df, "환경표지", ENVMARK_MAPPING)
        add(f + " [세부내역]", rows, "본표")
        all_rows += rows

    # 4) 환경성적표지 유효인증 목록 (전 시트)
    f = "붙임. 환경성적표지 유효인증 제품목록(2026.9.30.)_홈페이지.xlsx"
    if os.path.exists(f):
        xl = pd.ExcelFile(f)
        for sn in xl.sheet_names:
            df, note = read_any_xlsx(f, sn)
            if df is None:
                add(f + " [%s]" % sn, [], note + " → 건너뜀")
                continue
            scheme = "환경성적표지-MRA" if "상호인정" in sn else "환경성적표지"
            rows = make_records(f, df, scheme, CARBON_MAPPING)
            add(f + " [%s]" % sn, rows, note)
            all_rows += rows

    return pd.DataFrame(all_rows, columns=UNIFIED_COLS), pd.DataFrame(stats)


# ---------------------------------------------------------------------------
# 병합
# ---------------------------------------------------------------------------

class Merge:
    """제품 식별 + 필드 병합 + 충돌 기록."""

    def __init__(self):
        self.products = {}      # pkey -> 제품 dict
        self.cert_index = {}    # (scheme, cert_match) -> pkey
        self.key_alias = {}     # 통합된 구 pkey -> 신 pkey
        self.report = []

    def find(self, pkey):
        while pkey in self.key_alias:
            pkey = self.key_alias[pkey]
        return pkey

    def merge_date(self, old, new, field, pkey, source):
        """날짜 충돌 → 최신 유지 + 기록."""
        if not new:
            return old
        if not old:
            return new
        if old == new:
            return old
        keep, drop = max(old, new), min(old, new)
        self.report.append({"product_key": pkey, "field": field, "kept": keep,
                            "dropped": drop, "sources": source})
        return keep

    def add(self, row):
        pkey = self.find(row["name_match"] + "||" + row["company_match"])
        cm = row["cert_match"]

        # 같은 스킴의 같은 인증번호가 이미 다른 제품키로 잡혀 있으면 키 통합
        if cm:
            ck = (row["scheme"], cm)
            if ck in self.cert_index and self.cert_index[ck] != pkey:
                old = self.cert_index[ck]
                self.key_alias[old] = pkey
                self.report.append({"product_key": pkey, "field": "(제품키 통합)",
                                    "kept": pkey, "dropped": old, "sources": "인증번호 일치"})
            self.cert_index[ck] = pkey

        p = self.products.get(pkey)
        if p is None:
            p = {"name": "", "company": "", "model": "", "spec": "", "category": "",
                 "purpose": "", "g2b_ids": set(), "sources": {}, "extra": {},
                 "cert_start": "", "cert_end": "", "_date": ""}
            self.products[pkey] = p

        src, sd = row["source"], row["source_date"]
        p["sources"][src] = p["sources"].get(src, 0) + 1
        if row["g2b_id"]:
            p["g2b_ids"].add(row["g2b_id"])
        p["cert_start"] = self.merge_date(p["cert_start"], row["cert_start"], "cert_start", pkey, src)
        p["cert_end"] = self.merge_date(p["cert_end"], row["cert_end"], "cert_end", pkey, src)

        # 최신 출처 기준으로 필드 갱신 (겹치지 않는 필드는 보존)
        if sd >= p["_date"]:
            for fld in ("name", "company", "model", "spec", "category", "purpose"):
                if row[fld]:
                    p[fld] = row[fld]
            p["_date"] = sd

        try:
            extra = json.loads(row["extra"]) if row["extra"] else {}
        except Exception:
            extra = {}
        for k, v in extra.items():
            if k not in p["extra"] or sd >= p.get("_ed:" + k, ""):
                p["extra"][k] = v
                p["_ed:" + k] = sd

        return pkey


def save_db(recs, stats):
    merger = Merge()
    for row in recs.to_dict("records"):
        merger.add(row)

    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
    con = sqlite3.connect(DB_PATH)
    cur = con.cursor()
    cur.executescript("""
    CREATE TABLE products (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT, name_match TEXT, company TEXT, company_match TEXT,
        model TEXT, spec TEXT, category TEXT, category_group TEXT, purpose TEXT,
        g2b_ids TEXT, cert_start TEXT, cert_end TEXT,
        n_sources INTEGER, extra TEXT
    );
    CREATE TABLE certifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        product_id INTEGER, scheme TEXT, cert_no TEXT, cert_match TEXT,
        cert_start TEXT, cert_end TEXT, cert_reason TEXT, cert_type TEXT, source TEXT
    );
    CREATE TABLE prices (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        product_id INTEGER, price REAL, vat TEXT, unit TEXT,
        stage TEXT, region TEXT, source TEXT
    );
    CREATE TABLE carbon (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        product_id INTEGER, cert_no TEXT, cert_type TEXT,
        carbon_value REAL, carbon_unit TEXT, source TEXT
    );
    CREATE TABLE sources (id INTEGER PRIMARY KEY AUTOINCREMENT, file TEXT, records INTEGER, note TEXT);
    CREATE TABLE merge_report (
        id INTEGER PRIMARY KEY AUTOINCREMENT, product_key TEXT, field TEXT,
        kept TEXT, dropped TEXT, sources TEXT
    );
    CREATE INDEX idx_products_match ON products(name_match, company_match);
    CREATE INDEX idx_products_name ON products(name);
    CREATE INDEX idx_products_category_group ON products(category_group);
    CREATE INDEX idx_certs_no ON certifications(cert_match);
    CREATE INDEX idx_certs_pid ON certifications(product_id);
    CREATE INDEX idx_prices_pid ON prices(product_id);
    CREATE INDEX idx_carbon_pid ON carbon(product_id);
    """)

    # 제품 저장
    prod_rows = []
    for pkey, p in merger.products.items():
        prod_rows.append((
            p["name"], norm_match(p["name"]), p["company"], norm_match(p["company"]),
            p["model"], p["spec"], p["category"],
            product_categories.classify(p["category"], p["name"]), p["purpose"],
            json.dumps(sorted(p["g2b_ids"]), ensure_ascii=False),
            p["cert_start"], p["cert_end"], len(p["sources"]),
            json.dumps(p["extra"], ensure_ascii=False),
        ))
    cur.executemany(
        "INSERT INTO products (name,name_match,company,company_match,model,spec,category,"
        "category_group,purpose,g2b_ids,cert_start,cert_end,n_sources,extra) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        prod_rows)
    pkey_to_id = {pkey: i + 1 for i, pkey in enumerate(merger.products)}

    # 인증 / 가격 / 탄소 레코드 저장
    cert_rows, price_rows, carbon_rows = [], [], []
    seen_cert = set()
    price_map = {}          # 동일 가격 행 중복 제거용 (키: 제품+가격조건)
    for row in recs.to_dict("records"):
        pkey = merger.find(row["name_match"] + "||" + row["company_match"])
        pid = pkey_to_id.get(pkey)
        if pid is None:
            continue
        if row["cert_match"]:
            ck = (row["scheme"], row["cert_match"], pid)
            if ck not in seen_cert:
                seen_cert.add(ck)
                cert_rows.append((pid, row["scheme"], row["cert_no"], row["cert_match"],
                                  row["cert_start"], row["cert_end"], row["cert_reason"],
                                  row["cert_type"], row["source"]))
        price = row["price"]
        if price is not None and not pd.isna(price):
            key = (pid, round(float(price), 4), row["vat"], row["unit"], row["stage"], row["region"])
            prev = price_map.get(key)
            if prev is None or row["source_date"] > prev[6]:
                price_map[key] = (pid, float(price), row["vat"], row["unit"],
                                  row["stage"], row["region"], row["source_date"], row["source"])
        carbon = row["carbon_value"]
        if carbon is not None and not pd.isna(carbon):
            carbon_rows.append((pid, row["cert_no"], row["cert_type"] or row["cert_reason"],
                                float(carbon), row["carbon_unit"], row["source"]))

    price_rows = [(v[0], v[1], v[2], v[3], v[4], v[5], v[7]) for v in price_map.values()]

    cur.executemany(
        "INSERT INTO certifications (product_id,scheme,cert_no,cert_match,cert_start,cert_end,cert_reason,cert_type,source) VALUES (?,?,?,?,?,?,?,?,?)",
        cert_rows)
    cur.executemany(
        "INSERT INTO prices (product_id,price,vat,unit,stage,region,source) VALUES (?,?,?,?,?,?,?)",
        price_rows)
    cur.executemany(
        "INSERT INTO carbon (product_id,cert_no,cert_type,carbon_value,carbon_unit,source) VALUES (?,?,?,?,?,?)",
        carbon_rows)
    cur.executemany("INSERT INTO sources (file,records,note) VALUES (?,?,?)",
                    [(r["file"], r["records"], r["note"]) for r in stats.to_dict("records")])
    cur.executemany("INSERT INTO merge_report (product_key,field,kept,dropped,sources) VALUES (?,?,?,?,?)",
                    [(r["product_key"], r["field"], r["kept"], r["dropped"], r["sources"])
                     for r in merger.report])
    con.commit()

    print()
    print("=" * 66)
    print("병합 완료 요약")
    print("=" * 66)
    for t in ("products", "certifications", "prices", "carbon", "sources", "merge_report"):
        n = cur.execute("SELECT COUNT(*) FROM %s" % t).fetchone()[0]
        print("  테이블 %-14s : %d 행" % (t, n))
    con.close()

    pd.DataFrame(merger.report).to_csv(REPORT_PATH, index=False, encoding="utf-8-sig")
    return merger


def main():
    print("원본 파일 읽는 중...")
    recs, stats = load_all()
    print("통합 레코드: %d건 → 병합 중..." % len(recs))
    save_db(recs, stats)
    print("DB 생성 완료: %s" % os.path.abspath(DB_PATH))


if __name__ == "__main__":
    main()
