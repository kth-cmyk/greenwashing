# -*- coding: utf-8 -*-
"""에코스퀘어 적재 결과를 요약한다."""
import argparse
import csv
import os
import sqlite3


def one(con, sql, params=()):
    return con.execute(sql, params).fetchone()[0]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "greenwashing.db"))
    parser.add_argument("--csv-dir", default="",
                        help="ecs_* 테이블을 CSV로도 내보낼 폴더")
    args = parser.parse_args()
    con = sqlite3.connect(args.db)
    con.row_factory = sqlite3.Row

    print("== 게시글 / 첨부 ==")
    for row in con.execute(
            "SELECT kind, COUNT(*) n FROM ecs_posts GROUP BY kind ORDER BY kind"):
        print("  posts", row["kind"], row["n"])
    print("  attachments", one(con, "SELECT COUNT(*) FROM ecs_attachments"))
    print("  attachment bytes", one(con, "SELECT COALESCE(SUM(bytes),0) FROM ecs_attachments"))

    print("== 월별 스냅샷 ==")
    for row in con.execute(
            "SELECT kind, COUNT(*) files, SUM(rows_parsed) parsed, "
            "SUM(rows_unique) uniq, MIN(snapshot_date) first, MAX(snapshot_date) last "
            "FROM ecs_snapshots GROUP BY kind ORDER BY kind"):
        print("  ", dict(row))

    print("== 환경표지 병합 ==")
    print("  products", one(con, "SELECT COUNT(*) FROM ecs_label_products"))
    print("  certs", one(con, "SELECT COUNT(DISTINCT cert_no_norm) FROM ecs_label_products "
                             "WHERE cert_no_norm <> ''"))
    print("  categories", one(con, "SELECT COUNT(DISTINCT category) FROM ecs_label_products "
                                   "WHERE category <> ''"))
    print("  first/last", one(con, "SELECT MIN(first_seen) FROM ecs_label_products"),
          one(con, "SELECT MAX(last_seen) FROM ecs_label_products"))
    print("  top categories")
    for row in con.execute(
            "SELECT category, COUNT(*) n FROM ecs_label_products "
            "WHERE category <> '' GROUP BY category ORDER BY n DESC LIMIT 10"):
        print("   ", row["n"], row["category"])

    print("== 환경성적표지 병합 ==")
    print("  products", one(con, "SELECT COUNT(*) FROM ecs_epd_products"))
    print("  certs", one(con, "SELECT COUNT(DISTINCT cert_no_norm) FROM ecs_epd_products "
                             "WHERE cert_no_norm <> ''"))
    print("  first/last", one(con, "SELECT MIN(first_seen) FROM ecs_epd_products"),
          one(con, "SELECT MAX(last_seen) FROM ecs_epd_products"))

    print("== 취소 공고 ==")
    for row in con.execute(
            "SELECT scheme, COUNT(*) n, SUM(cert_no <> '') cert, "
            "SUM(reason <> '') reason, MIN(cancel_date) first, MAX(cancel_date) last "
            "FROM ecs_cancellations GROUP BY scheme ORDER BY scheme"):
        print("  ", dict(row))
    print("  total", one(con, "SELECT COUNT(*) FROM ecs_cancellations"))
    print("  cancelled certifications", one(
        con, "SELECT COUNT(*) FROM certifications WHERE is_current=1 "
             "AND (status='cancelled' OR (cancel_date IS NOT NULL AND cancel_date <> ''))"))
    print("  cancelled products", one(
        con, "SELECT COUNT(DISTINCT product_id) FROM certifications WHERE is_current=1 "
             "AND (status='cancelled' OR (cancel_date IS NOT NULL AND cancel_date <> ''))"))
    if args.csv_dir:
        os.makedirs(args.csv_dir, exist_ok=True)
        for table in ("ecs_label_products", "ecs_epd_products",
                      "ecs_cancellations", "ecs_snapshots", "ecs_posts"):
            path = os.path.join(args.csv_dir, table + ".csv")
            cur = con.execute("SELECT * FROM " + table)
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow([d[0] for d in cur.description])
                writer.writerows(cur)
            print("  csv", path)
    con.close()


if __name__ == "__main__":
    main()
