# -*- coding: utf-8 -*-
"""공개 API에 남아 있는 과거 인증 중 DB에 없는 것만 추가한다.

원칙:
  - 기존 인증·제품을 수정하거나 비활성화하지 않는다.
  - API 기준일이 현재 파일 자료보다 오래되어도 누락된 인증만 신규로 넣는다.
  - 같은 인증번호가 이미 있으면 건너뛴다.
  - 만료된 인증은 is_current=1, status='expired'로 두어 검색과 판정에서
    '과거 인증이 있었음'을 확인할 수 있게 한다.

예:
  python backfill_history.py --source all
  python backfill_history.py --source all --apply
  python backfill_history.py --source label --cache-dir data/api_cache --apply
"""

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

import collect
import engine
import ingest_config as cfg

DB_PATH = os.path.join(ROOT, "greenwashing.db")

GROUPS = {
    "label": {
        "namespace": "15043624",
        "uddi": "uddi:6fe0ce57-cd51-4d0b-a487-9d4d7bedf0b9",
        "name": "공공데이터포털 15043624 (과거 보강)",
        "scheme": cfg.SCHEME_LABEL,
    },
    "epd": {
        "namespace": "15089157",
        "uddi": "uddi:38ef0597-93e0-4fde-8389-db0b624791e3",
        "name": "공공데이터포털 15089157 (과거 보강)",
        "scheme": cfg.SCHEME_EPD,
    },
    "mat": {
        "namespace": "15067983",
        "uddi": "uddi:aaf1b2b0-fbba-498c-8c5d-cf3e08cda3f6",
        "name": "공공데이터포털 15067983 (과거 보강)",
        "scheme": cfg.SCHEME_GR,
    },
}


def log(message):
    print(message, flush=True)


def load_rows(group, cache_dir):
    """API 원본 행을 읽는다. cache_dir가 있으면 재사용한다."""
    if cache_dir:
        os.makedirs(cache_dir, exist_ok=True)
        path = os.path.join(cache_dir, group + ".json")
        if os.path.isfile(path):
            log("  캐시 사용: {}".format(path))
            with open(path, encoding="utf-8") as handle:
                return json.load(handle)
    info = GROUPS[group]
    log("  API 호출: {} {}".format(group, info["namespace"]))
    rows = collect.fetch_odcloud(
        info["namespace"], info["uddi"], cfg.load_service_key())
    if cache_dir:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(rows, handle, ensure_ascii=False)
        log("  캐시 저장: {}".format(path))
    return rows


def db_cert_keys(con):
    return {row[0] for row in con.execute(
        "SELECT DISTINCT cert_key FROM certifications")}


def product_keys(con):
    return {row[0] for row in con.execute(
        "SELECT name_match || '|' || company_match FROM products")}


def summarize_gap(group, rows, known, known_products, today):
    records = collect.api_to_records(group, rows)
    certs = collect.summarize(records)
    missing = {key: meta for key, meta in certs.items() if key not in known}
    missing_records = [r for r in records if r["cert_key"] in missing]
    expired = {
        key for key, meta in missing.items()
        if meta["cert_end"] and meta["cert_end"] < today
    }
    valid = {
        key for key, meta in missing.items()
        if meta["cert_end"] and meta["cert_end"] >= today
    }
    unknown = set(missing) - expired - valid
    new_products = {
        cfg.norm_match(r["name"]) + "|" + cfg.norm_match(r["company"])
        for r in missing_records
    } - known_products
    log("  API 행 {:,} / 인증 {:,} / DB에 없는 인증 {:,}".format(
        len(rows), len(certs), len(missing)))
    log("  누락 인증: 만료 {:,} / 유효 {:,} / 기간 없음 {:,}".format(
        len(expired), len(valid), len(unknown)))
    log("  추가 예상: 인증 연결 {:,}행 / 신규 제품-업체 {:,}건".format(
        len(missing_records), len(new_products)))
    return records, certs, missing, missing_records


def apply_group(con, group, info, basis, missing, missing_records, args):
    channel = "{}_api_history".format(group)
    run_id = "{}_{}".format(datetime.now().strftime("%Y%m%dT%H%M%S"), channel)
    today = engine.today()
    started = cfg.now_iso()

    con.execute(
        "INSERT INTO ingest_runs (run_id, source_id, source_group, started_at, status, "
        "basis_date, kind, origin, file_name, file_sha256, file_bytes, rows_read, "
        "certs_read, is_authoritative, forced) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, channel, group, started, "running", basis, "api", "backfill",
         "", "", 0, len(missing_records), len(missing), 0, 0))
    con.commit()

    applier = collect.Applier(
        con, run_id, channel, group, info["scheme"], basis,
        authoritative=False, forced=False, apply=True)
    try:
        for record in missing_records:
            applier.add(record)
        applier.finish(missing)

        # Applier는 비권위 API라서 status='api_only'로 넣는다.
        # 과거 보강은 날짜로 유효/만료를 다시 계산해 검색 필터와 판정에 맞춘다.
        con.execute(
            "UPDATE certifications SET "
            "status=CASE WHEN cert_end IS NULL OR cert_end='' THEN 'unknown' "
            "WHEN cert_end>=? THEN 'active' ELSE 'expired' END, "
            "is_active=CASE WHEN cert_end IS NULL OR cert_end='' OR cert_end>=? "
            "THEN 1 ELSE 0 END "
            "WHERE first_seen_run=? AND source_id=?",
            (today, today, run_id, channel))
        con.execute(
            "UPDATE products SET is_active=1 WHERE id IN ("
            " SELECT DISTINCT product_id FROM certifications "
            " WHERE first_seen_run=? AND is_current=1 AND is_active=1)",
            (run_id,))

        con.execute(
            "INSERT INTO source_registry (source_id, source_group, name, kind, url, "
            "enabled, priority, basis_date, collected_at, applied_at, last_run_id, "
            "last_status, record_count, file_sha256, is_authoritative, note) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(source_id) DO UPDATE SET "
            "basis_date=excluded.basis_date, collected_at=excluded.collected_at, "
            "applied_at=excluded.applied_at, last_run_id=excluded.last_run_id, "
            "last_status=excluded.last_status, record_count=excluded.record_count, "
            "is_authoritative=0, note=excluded.note",
            (channel, group, info["name"], "api", "", 1, 90, basis,
             started, cfg.now_iso(), run_id, "ok", len(missing), "", 0,
             "기존 자료에 없는 인증만 추가"))
        con.execute(
            "UPDATE ingest_runs SET finished_at=?, status='ok', rows_new=?, "
            "rows_changed=?, rows_removed=0, rows_upserted=?, certs_new=?, "
            "certs_changed=?, certs_removed=0, error='' WHERE run_id=?",
            (cfg.now_iso(), applier.stats["certs_new"],
             applier.stats["certs_changed"],
             applier.stats["certs_new"] + applier.stats["certs_changed"],
             applier.stats["certs_new_keys"],
             len(applier.changed_cert_keys), run_id))
        con.commit()
    except Exception as error:
        con.rollback()
        con.execute(
            "UPDATE ingest_runs SET finished_at=?, status='failed', error=? "
            "WHERE run_id=?", (cfg.now_iso(), str(error)[:500], run_id))
        con.commit()
        raise
    log("  반영 완료: 신규 인증 {:,} / 신규 연결 {:,} / 신규 제품 {:,}".format(
        applier.stats["certs_new_keys"], applier.stats["certs_new"],
        applier.stats["products_new"]))
    return run_id


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", choices=["all", "label", "epd", "mat"],
                        default="all")
    parser.add_argument("--db", default=DB_PATH)
    parser.add_argument("--cache-dir", default="")
    parser.add_argument("--limit", type=int, default=0,
                        help="테스트용. 누락 인증을 앞에서 N개만 처리")
    parser.add_argument("--apply", action="store_true",
                        help="실제 DB에 반영. 없으면 미리보기만 한다.")
    args = parser.parse_args()

    if not os.path.isfile(args.db):
        raise SystemExit("DB가 없습니다: {}".format(args.db))

    con = sqlite3.connect(args.db)
    known = db_cert_keys(con)
    known_products = product_keys(con)
    today = engine.today()
    groups = list(GROUPS) if args.source == "all" else [args.source]

    log("DB: {} / 기준일 {}".format(args.db, today))
    for group in groups:
        info = GROUPS[group]
        log("\n[{}] {}".format(group, info["name"]))
        rows = load_rows(group, args.cache_dir)
        records, certs, missing, missing_records = summarize_gap(
            group, rows, known, known_products, today)
        if not missing:
            log("  추가할 인증이 없습니다.")
            continue
        if args.limit:
            keep = set(sorted(missing)[:args.limit])
            missing = {k: v for k, v in missing.items() if k in keep}
            missing_records = [r for r in missing_records if r["cert_key"] in keep]
            log("  [테스트] 누락 인증 {}건만 처리".format(len(missing)))
        basis = collect.api_basis(records)
        if not basis:
            basis = today
        log("  기준일 {}".format(basis))
        if not args.apply:
            log("  [미리보기] 반영하지 않았습니다. --apply를 붙이면 반영합니다.")
            continue
        apply_group(con, group, info, basis, missing, missing_records, args)
        known |= set(missing)
        known_products |= {
            cfg.norm_match(r["name"]) + "|" + cfg.norm_match(r["company"])
            for r in missing_records
        }

    con.close()
    log("\n완료")


if __name__ == "__main__":
    main()
