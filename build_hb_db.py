# -*- coding: utf-8 -*-
"""HB마크 크롤링 결과(data/hb/hb_items.jsonl)를 기존 greenwashing.db에 병합한다.

DB를 삭제하거나 다시 만들지 않는다. products / certifications / sources만 갱신한다.
같은 파일로 여러 번 실행해도 중복이 생기지 않는다.

실행:
    python build_hb_db.py --dry-run
    python build_hb_db.py
    python build_hb_db.py --items data/hb/hb_items.jsonl
"""

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(ROOT, "greenwashing.db")
ITEMS_PATH = os.path.join(ROOT, "data", "hb", "hb_items.jsonl")
SOURCE_FILE = "kaca_hb_20261113.jsonl"
SOURCE_NOTE = "한국공기청정협회 HB마크 인증현황 크롤링 (2026-11-13)"
SCHEME = "HB마크"
DROP_LINES = {"인증상세정보", "업체기본정보", "큰사진보기", "이전", "다음"}


def norm_text(value):
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in ("nan", "none", "nat"):
        return ""
    return " ".join(text.split())


def norm_match(value):
    text = norm_text(value).upper()
    return "".join(ch for ch in text if ch.isalnum())


def norm_cert(value):
    return norm_text(value).upper().replace(" ", "").replace("-", "").replace("호", "")


def clean_block(value):
    if value is None:
        return ""
    lines = []
    for line in str(value).splitlines():
        line = " ".join(line.split())
        if line and line not in DROP_LINES:
            lines.append(line)
    return "\n".join(lines)


def norm_date(value):
    text = norm_text(value)
    match = re.search(r"(\d{4})[.\-/](\d{1,2})[.\-/](\d{1,2})", text)
    if not match:
        return ""
    return "{}-{:02d}-{:02d}".format(match.group(1), int(match.group(2)), int(match.group(3)))


def load_items(path):
    items = []
    with open(path, "r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except Exception as error:
                raise SystemExit("{}행 JSON 오류: {}".format(line_no, error))
    return items


def prepare(items):
    by_key = {}
    duplicates = 0
    invalid = []
    for item in items:
        cert_no = norm_text(item.get("cert_no"))
        cert_match = norm_cert(cert_no)
        product = norm_text(item.get("product"))
        company = norm_text(item.get("company"))
        if not cert_match or not product or not company:
            invalid.append(item.get("seqno") or cert_no or "?")
            continue
        record = {
            "seqno": norm_text(item.get("seqno")),
            "cert_no": cert_no,
            "cert_match": cert_match,
            "product": product,
            "company": company,
            "category": clean_block(item.get("hb_category_detail") or item.get("hb_category")),
            "grade": clean_block(item.get("hb_grade_detail") or item.get("hb_grade")),
            "cert_kind": clean_block(item.get("cert_kind_detail") or item.get("cert_kind")),
            "cert_start": norm_date(item.get("cert_start_detail") or item.get("cert_start")),
            "cert_end": norm_date(item.get("cert_end_detail") or item.get("cert_end")),
            "status": clean_block(item.get("status_detail") or item.get("status")),
            "biz_no": norm_text(item.get("biz_no")),
            "hq_info": clean_block(item.get("hq_info")),
            "product_detail": clean_block(item.get("product_detail")),
            "derived_models": clean_block(item.get("derived_models")),
            "changed_at": norm_date(item.get("changed_at")),
            "change_reason": clean_block(item.get("change_reason")),
            "remark": clean_block(item.get("remark")),
        }
        key = (cert_match, norm_match(product), norm_match(company))
        previous = by_key.get(key)
        if previous is not None:
            duplicates += 1
            if record["cert_end"] < previous["cert_end"]:
                continue
        by_key[key] = record
    records = list(by_key.values())
    cert_counts = Counter(record["cert_match"] for record in records)
    shared = sum(1 for count in cert_counts.values() if count > 1)
    return records, duplicates, shared, invalid


def extra_json(record):
    extra = {
        "hb_seqno": record["seqno"],
        "hb_biz_no": record["biz_no"],
        "hb_hq_info": record["hq_info"],
        "hb_product_detail": record["product_detail"],
        "hb_derived_models": record["derived_models"],
        "hb_changed_at": record["changed_at"],
        "hb_change_reason": record["change_reason"],
        "hb_remark": record["remark"],
        "hb_status": record["status"],
        "hb_cert_kind": record["cert_kind"],
    }
    return json.dumps({key: value for key, value in extra.items() if value}, ensure_ascii=False)


def find_product(con, record):
    return con.execute(
        "SELECT id, extra, n_sources, cert_start, cert_end FROM products "
        "WHERE name_match = ? AND company_match = ? LIMIT 1",
        (norm_match(record["product"]), norm_match(record["company"])),
    ).fetchone()


def merge_product(con, record, report, dry_run):
    row = find_product(con, record)
    if row is None:
        report["products_new"] += 1
        if dry_run:
            return -1
        cursor = con.execute(
            "INSERT INTO products (name,name_match,company,company_match,model,spec,category,"
            "purpose,g2b_ids,cert_start,cert_end,n_sources,extra) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                record["product"], norm_match(record["product"]),
                record["company"], norm_match(record["company"]),
                "", "", record["category"], "", "[]",
                record["cert_start"], record["cert_end"], 1, extra_json(record),
            ),
        )
        return cursor.lastrowid

    report["products_merged"] += 1
    if dry_run:
        return row["id"]
    existing_extra = {}
    try:
        if row["extra"]:
            existing_extra = json.loads(row["extra"])
    except Exception:
        existing_extra = {}
    for key, value in json.loads(extra_json(record)).items():
        existing_extra[key] = value
    updates = ["extra = ?"]
    params = [json.dumps(existing_extra, ensure_ascii=False)]
    if record["category"]:
        updates.append("category = CASE WHEN category IS NULL OR category = '' THEN ? ELSE category END")
        params.append(record["category"])
    if record["cert_start"]:
        updates.append("cert_start = CASE WHEN cert_start IS NULL OR cert_start = '' THEN ? ELSE cert_start END")
        params.append(record["cert_start"])
    if record["cert_end"]:
        updates.append("cert_end = CASE WHEN cert_end IS NULL OR cert_end = '' THEN ? ELSE cert_end END")
        params.append(record["cert_end"])
    has_hb = con.execute(
        "SELECT 1 FROM certifications WHERE product_id = ? AND scheme = ? LIMIT 1",
        (row["id"], SCHEME),
    ).fetchone()
    if not has_hb:
        updates.append("n_sources = COALESCE(n_sources, 0) + 1")
    params.append(row["id"])
    con.execute("UPDATE products SET {} WHERE id = ?".format(", ".join(updates)), params)
    return row["id"]


def merge_cert(con, record, product_id, report, dry_run):
    row = con.execute(
        "SELECT id FROM certifications WHERE scheme = ? AND cert_match = ? AND product_id = ? LIMIT 1",
        (SCHEME, record["cert_match"], product_id),
    ).fetchone()
    if row is None:
        report["certs_new"] += 1
        if not dry_run:
            con.execute(
                "INSERT INTO certifications (product_id,scheme,cert_no,cert_match,cert_start,"
                "cert_end,cert_reason,cert_type,source) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    product_id, SCHEME, record["cert_no"], record["cert_match"],
                    record["cert_start"], record["cert_end"], record["category"],
                    record["grade"], SOURCE_FILE,
                ),
            )
        return
    report["certs_updated"] += 1
    if dry_run:
        return
    con.execute(
        "UPDATE certifications SET product_id = ?, cert_no = ?, cert_start = ?, cert_end = ?, "
        "cert_reason = ?, cert_type = ?, source = ? WHERE id = ?",
        (
            product_id, record["cert_no"], record["cert_start"], record["cert_end"],
            record["category"], record["grade"], SOURCE_FILE, row["id"],
        ),
    )


def upsert_source(con, count, dry_run):
    if dry_run:
        return
    con.execute("DELETE FROM sources WHERE file = ?", (SOURCE_FILE,))
    con.execute(
        "INSERT INTO sources (file, records, note) VALUES (?,?,?)",
        (SOURCE_FILE, count, SOURCE_NOTE),
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--items", default=ITEMS_PATH)
    parser.add_argument("--db", default=DB_PATH)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--allow-partial", action="store_true")
    args = parser.parse_args()

    if not os.path.isfile(args.items):
        raise SystemExit("HB 수집 파일이 없습니다: {}".format(args.items))
    if not os.path.isfile(args.db):
        raise SystemExit("DB가 없습니다: {}".format(args.db))

    raw_items = load_items(args.items)
    records, duplicates, shared, invalid = prepare(raw_items)
    unique_certs = len({record["cert_match"] for record in records})
    print("HB 원본 {}건 / 저장 {}건 / 고유 인증번호 {}건 / 인증번호 공유 {}건 / 동일 중복 {}건 / 필수값 누락 {}건".format(
        len(raw_items), len(records), unique_certs, shared, duplicates, len(invalid)))
    missing_end = [item["cert_no"] for item in records if not item["cert_end"]]
    if missing_end:
        print("인증만료일 누락 {}건: {}".format(len(missing_end), ", ".join(missing_end[:10])))
    if len(records) < 700 and not args.allow_partial:
        raise SystemExit("794건 수집이 끝나지 않았습니다. 전체 수집 후 실행하거나 --allow-partial을 쓰세요.")

    con = sqlite3.connect(args.db, timeout=120)
    con.row_factory = sqlite3.Row
    tables = {row[0] for row in con.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    required = {"products", "certifications", "sources"}
    if not required.issubset(tables):
        raise SystemExit("필수 테이블이 없습니다: {}".format(", ".join(sorted(required - tables))))

    report = {"products_new": 0, "products_merged": 0, "certs_new": 0, "certs_updated": 0}
    try:
        for index, record in enumerate(records, start=1):
            product_id = merge_product(con, record, report, args.dry_run)
            merge_cert(con, record, product_id, report, args.dry_run)
            if index % 100 == 0:
                print("  처리 {}/{}".format(index, len(records)))
        upsert_source(con, len(records), args.dry_run)
        if args.dry_run:
            con.rollback()
        else:
            con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    print()
    print("=" * 66)
    print("HB DB 병합 {} (DB: {})".format("모의 실행" if args.dry_run else "완료", args.db))
    print("=" * 66)
    print("  인증 레코드 신규      : {:,}".format(report["certs_new"]))
    print("  인증 레코드 갱신      : {:,}".format(report["certs_updated"]))
    print("  제품 신규             : {:,}".format(report["products_new"]))
    print("  제품 기존 병합        : {:,}".format(report["products_merged"]))
    print("  출처 행               : {} 1건".format(SOURCE_FILE))

    if not args.dry_run:
        summary_path = os.path.join(os.path.dirname(os.path.abspath(args.items)), "import_report.json")
        with open(summary_path, "w", encoding="utf-8") as handle:
            json.dump({
                "imported_at": datetime.now().isoformat(timespec="seconds"),
                "source_file": SOURCE_FILE,
                "raw_items": len(raw_items),
                "stored_certs": len(records),
                "unique_cert_numbers": unique_certs,
                "shared_cert_numbers": shared,
                "duplicates": duplicates,
                "invalid": len(invalid),
                "missing_end": len(missing_end),
                "report": report,
            }, handle, ensure_ascii=False, indent=2)
        print("  리포트                : {}".format(summary_path))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    main()
