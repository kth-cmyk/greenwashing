# -*- coding: utf-8 -*-
"""전체 빌드 후 에너지효율 데이터가 실제로 들어갔는지 확인한다."""

import argparse
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ingest_config as cfg


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=cfg.DB_PATH)
    args = parser.parse_args()
    db = os.path.abspath(args.db)
    if not os.path.isfile(db):
        print("FAIL: DB 없음:", db)
        return 1
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    try:
        reg = con.execute(
            "SELECT record_count, last_status, basis_date, is_authoritative "
            "FROM source_registry WHERE source_id='energy_api'").fetchone()
        certs = con.execute(
            "SELECT COUNT(DISTINCT cert_key) keys, COUNT(*) rows, "
            "SUM(is_current=1) current_rows, "
            "SUM(product_id IS NULL) null_product "
            "FROM certifications WHERE scheme=?", ("에너지소비효율",)).fetchone()
        run = con.execute(
            "SELECT run_id, status, rows_read, certs_read, certs_new "
            "FROM ingest_runs WHERE source_id='energy_api' "
            "ORDER BY started_at DESC LIMIT 1").fetchone()
    except sqlite3.OperationalError as error:
        print("FAIL: 스키마 오류:", error)
        con.close()
        return 1
    print("DB:", db)
    print("registry:", dict(reg) if reg else None)
    print("certs:", dict(certs) if certs else None)
    print("last run:", dict(run) if run else None)
    problems = []
    if not reg or not reg["record_count"]:
        problems.append("source_registry.energy_api record_count=0")
    if reg and reg["last_status"] != "ok":
        problems.append("energy_api last_status={}".format(reg["last_status"]))
    if not certs or not certs["keys"]:
        problems.append("에너지소비효율 인증 0건")
    if certs and certs["null_product"]:
        problems.append("제품 미연결 인증 {}건".format(certs["null_product"]))
    if not run or run["status"] != "ok":
        problems.append("성공한 energy_api 실행 이력 없음")
    if problems:
        print("FAIL:")
        for problem in problems:
            print("  -", problem)
        con.close()
        return 1
    print("PASS: 에너지효율 데이터 반영 확인")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
