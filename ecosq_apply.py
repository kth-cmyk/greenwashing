# -*- coding: utf-8 -*-
"""ecs_cancellations를 기존 products/certifications에 반영한다.

- 인증번호가 같은 현재 인증이 있으면 status='cancelled', is_active=0,
  cancel_date/cancel_reason/cancel_source를 채운다.
- DB에 없던 인증이면 제품과 인증 행을 새로 만들고 취소 상태로 둔다.
- 기존 인증의 기간·사유는 지우지 않는다.

사용:
  python ecosq_apply.py --db greenwashing.db
  python ecosq_apply.py --db greenwashing.db --apply
"""

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ingest_config as cfg
import product_categories


def add_column(con, table, column, definition):
    columns = [row[1] for row in con.execute("PRAGMA table_info({})".format(table))]
    if column not in columns:
        con.execute("ALTER TABLE {} ADD COLUMN {} {}".format(table, column, definition))


def ensure_columns(con):
    add_column(con, "certifications", "cancel_date", "TEXT")
    add_column(con, "certifications", "cancel_reason", "TEXT")
    add_column(con, "certifications", "cancel_source", "TEXT")
    con.execute("CREATE INDEX IF NOT EXISTS idx_cert_cancel ON certifications(cancel_date)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_cert_match ON certifications(cert_match)")


def row_hash(values):
    raw = "|".join("" if value is None else str(value) for value in values)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def find_product(con, name, company):
    name_match = cfg.norm_match(name)
    company_match = cfg.norm_match(company)
    if not name_match:
        return None
    if company_match:
        row = con.execute(
            "SELECT * FROM products WHERE name_match=? AND company_match=? "
            "ORDER BY is_active DESC, id DESC LIMIT 1",
            (name_match, company_match)).fetchone()
        if row:
            return row
    return con.execute(
        "SELECT * FROM products WHERE name_match=? ORDER BY is_active DESC, id DESC LIMIT 1",
        (name_match,)).fetchone()


def create_product(con, name, company, model, category, basis_date):
    name_match = cfg.norm_match(name)
    company_match = cfg.norm_match(company)
    existing = find_product(con, name, company)
    if existing:
        return existing
    category_group = product_categories.classify(category, name)
    cur = con.execute(
        "INSERT INTO products (name, name_match, company, company_match, model, spec, "
        "category, purpose, g2b_ids, cert_start, cert_end, n_sources, extra, is_active, "
        "first_seen_run, last_seen_run, row_hash, basis_date, category_group) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (name, name_match, company, company_match, model or "", "", category or "", "",
         "[]", "", "", 1, json.dumps({"source": "ecosq_cancel"}, ensure_ascii=False),
         0, "ecosq_cancel", "ecosq_cancel", row_hash((name, company, model)),
         basis_date, category_group))
    return con.execute("SELECT * FROM products WHERE id=?", (cur.lastrowid,)).fetchone()


def snapshot_for_label(con, cert_no_norm):
    if not cert_no_norm:
        return None
    return con.execute(
        "SELECT product_name, company, category, model, cert_start, cert_end, "
        "cert_reason, product_type FROM ecs_label_products "
        "WHERE cert_no_norm=? ORDER BY last_seen DESC, seen_count DESC LIMIT 1",
        (cert_no_norm,)).fetchone()


def snapshot_for_epd(con, cert_no_norm):
    if not cert_no_norm:
        return None
    return con.execute(
        "SELECT product_name, company, product_group, cert_type, factory_address "
        "FROM ecs_epd_products WHERE cert_no_norm=? "
        "ORDER BY last_seen DESC, seen_count DESC LIMIT 1",
        (cert_no_norm,)).fetchone()


def enrich_cancellation(con, cancel, snap):
    if not snap:
        return
    company = snap["company"] or ""
    name = snap["product_name"] or ""
    if "product_group" in snap.keys():
        category = snap["product_group"] or ""
    elif "category" in snap.keys():
        category = snap["category"] or ""
    else:
        category = ""
    con.execute(
        "UPDATE ecs_cancellations SET "
        "company=CASE WHEN company='' THEN ? ELSE company END, "
        "company_norm=CASE WHEN company_norm='' THEN ? ELSE company_norm END, "
        "product_name=CASE WHEN product_name='' THEN ? ELSE product_name END, "
        "name_norm=CASE WHEN name_norm='' THEN ? ELSE name_norm END, "
        "category=CASE WHEN category='' THEN ? ELSE category END, "
        "cert_type=CASE WHEN cert_type='' THEN ? ELSE cert_type END "
        "WHERE id=?",
        (company, cfg.norm_match(company), name, cfg.norm_match(name),
         category, cancel["cert_type"] or "", cancel["id"]))


def apply_one(con, cancel):
    scheme = cancel["scheme"]
    cert_no = (cancel["cert_no"] or "").strip()
    cert_no_norm = (cancel["cert_no_norm"] or "").strip()
    cert_match = cfg.cert_match_value(
        cfg.make_cert_key(scheme, cert_no)) if cert_no else ""
    reason = (cancel["reason"] or "").strip()
    cancel_date = (cancel["cancel_date"] or "").strip()
    source = "ecosq_cancel:{}:{}".format(cancel["source_post"], cancel["row_no"])

    snap = snapshot_for_label(con, cert_no_norm) if scheme == cfg.SCHEME_LABEL else \
        snapshot_for_epd(con, cert_no_norm)
    match = None
    if cert_match:
        match = con.execute(
            "SELECT * FROM certifications WHERE cert_match=? AND is_current=1 "
            "ORDER BY CASE scheme WHEN ? THEN 0 ELSE 1 END, is_active DESC, id DESC LIMIT 1",
            (cert_match, scheme)).fetchone()
        if not match:
            match = con.execute(
                "SELECT * FROM certifications WHERE cert_match=? "
                "ORDER BY is_active DESC, id DESC LIMIT 1",
                (cert_match,)).fetchone()
        # 취소일보다 나중에 시작한 인증은 재발급된 별도 주기일 수 있다.
        if match and cancel_date and (match["cert_start"] or "") > cancel_date:
            match = None

    if match:
        con.execute(
            "UPDATE certifications SET status='cancelled', is_active=0, is_current=1, "
            "cancel_date=?, cancel_reason=?, cancel_source=? WHERE id=?",
            (cancel_date, reason, source, match["id"]))
        # 같은 인증번호의 현재 행이 여러 제품에 걸쳐 있으면 함께 표시한다.
        con.execute(
            "UPDATE certifications SET status='cancelled', is_active=0, is_current=1, "
            "cancel_date=?, cancel_reason=?, cancel_source=? "
            "WHERE cert_match=? AND scheme=? AND is_current=1 AND id<>?",
            (cancel_date, reason, source, cert_match, scheme, match["id"]))
        enrich_cancellation(con, cancel, snap)
        return "matched"

    # DB에 없는 인증이면 위에서 찾은 스냅샷 정보로 제품을 만든다.
    if snap:
        name = snap["product_name"]
        company = snap["company"]
        model = snap["model"] if "model" in snap.keys() else ""
        category = snap["category"] if "category" in snap.keys() else (
            snap["product_group"] if "product_group" in snap.keys() else "")
        cert_start = snap["cert_start"] if "cert_start" in snap.keys() else ""
        cert_end = snap["cert_end"] if "cert_end" in snap.keys() else ""
        cert_reason = snap["cert_reason"] if "cert_reason" in snap.keys() else ""
        cert_type = cancel["cert_type"] or (
            snap["cert_type"] if "cert_type" in snap.keys() else (
                snap["product_type"] if "product_type" in snap.keys() else ""))
    else:
        name = cancel["product_name"] or cancel["company"] or "인증취소 제품"
        company = cancel["company"] or ""
        model = ""
        category = cancel["category"] or ""
        cert_start = ""
        cert_end = ""
        cert_reason = ""
        cert_type = cancel["cert_type"] or ""

    # 4564처럼 표 구조가 깨져 회사·제품명이 비어 있던 취소 공고도
    # 월별 엑셀에서 찾은 값으로 채운다.
    enrich_cancellation(con, cancel, snap)

    product = create_product(con, name, company, model, category, cancel_date)
    cert_key = cfg.make_cert_key(scheme, cert_no) if cert_no else \
        "{}::CANCEL::{}::{}".format(scheme, cancel["source_post"], cancel["row_no"])
    exists = con.execute(
        "SELECT * FROM certifications WHERE cert_key=? AND product_id=? "
        "ORDER BY id LIMIT 1", (cert_key, product["id"])).fetchone()
    if exists:
        # 같은 제품·인증키의 기존 행이 있으면 원본 인증 정보는 두고
        # 취소 상태만 덮어쓴다. (cert_key, product_id) 고유 인덱스 충돌 방지.
        con.execute(
            "UPDATE certifications SET is_active=0, is_current=1, status='cancelled', "
            "basis_date=?, last_seen_run='ecosq_cancel', cancel_date=?, "
            "cancel_reason=?, cancel_source=? WHERE id=?",
            (cancel_date, cancel_date, reason, source, exists["id"]))
        if (exists["source"] or "") == "ecosq_cancel":
            con.execute(
                "UPDATE certifications SET cert_start=?, cert_end=?, cert_reason=?, "
                "cert_type=?, cert_match=? WHERE id=?",
                (cert_start, cert_end, cert_reason or reason, cert_type,
                 cert_match, exists["id"]))
        return "matched"

    values = (
        product["id"], scheme, cert_no, cert_match, cert_start, cert_end,
        cert_reason or reason, cert_type, "ecosq_cancel", cert_key, 0, 1,
        "cancelled", cancel_date, "ecosq_cancel", "ecosq_cancel",
        row_hash((cert_key, cert_no, reason, cancel_date)), "ecosq_cancel",
        cancel_date, reason, source,
    )
    con.execute(
        "INSERT INTO certifications (product_id, scheme, cert_no, cert_match, "
        "cert_start, cert_end, cert_reason, cert_type, source, cert_key, is_active, "
        "is_current, status, basis_date, first_seen_run, last_seen_run, row_hash, "
        "source_id, cancel_date, cancel_reason, cancel_source) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        values)
    return "inserted"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "greenwashing.db"))
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    con = sqlite3.connect(args.db, timeout=120)
    con.row_factory = sqlite3.Row
    ensure_columns(con)
    rows = con.execute(
        "SELECT * FROM ecs_cancellations ORDER BY cancel_date, source_post, row_no"
    ).fetchall()
    print("취소 공고 {:,}건".format(len(rows)))
    counts = {"matched": 0, "inserted": 0}
    for row in rows:
        result = apply_one(con, row)
        counts[result] += 1
    if args.apply:
        con.commit()
        print("반영 완료:", counts)
    else:
        con.rollback()
        print("드라이런(변경 저장 안 함):", counts)
    con.close()


if __name__ == "__main__":
    main()
