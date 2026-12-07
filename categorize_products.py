# -*- coding: utf-8 -*-
"""products.category_group 백필.

원본 category와 제품명만 보고 분류한다. 업체명은 쓰지 않는다.
삭제 없음. 컬럼 추가 + UPDATE만 한다.

실행:
    python categorize_products.py --dry-run
    python categorize_products.py --apply
"""

import argparse
import os
import shutil
import sqlite3
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ingest_config as cfg
import product_categories as pc


def ensure_schema(con):
    cols = {row[1] for row in con.execute("PRAGMA table_info(products)")}
    if "category_group" not in cols:
        con.execute("ALTER TABLE products ADD COLUMN category_group TEXT")
        print("  + products.category_group")
    con.execute(
        "CREATE INDEX IF NOT EXISTS idx_products_category_group "
        "ON products(category_group)")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=cfg.DB_PATH)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    db = os.path.abspath(args.db)
    if not os.path.isfile(db):
        raise SystemExit("DB가 없습니다: {}".format(db))
    apply = args.apply and not args.dry_run

    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    if apply:
        ensure_schema(con)
    rows = con.execute("SELECT id, name, category FROM products").fetchall()
    counts = Counter()
    updates = []
    for row in rows:
        group = pc.classify(row["category"], row["name"])
        counts[group] += 1
        updates.append((group, row["id"]))

    print("대상 {:,}건".format(len(rows)))
    for key, label in pc.GROUPS:
        print("  {:<16} {:>8,}".format(label, counts.get(key, 0)))

    if not apply:
        print("미리보기만 했습니다. 반영하려면 --apply")
        con.close()
        return

    backup = db + ".bak_20261129_search"
    if not os.path.isfile(backup):
        shutil.copy2(db, backup)
        print("백업: {}".format(backup))

    con.executemany(
        "UPDATE products SET category_group=? WHERE id=?", updates)
    con.commit()
    con.execute("ANALYZE products")
    con.commit()
    print("반영 완료: {:,}건".format(len(updates)))
    con.close()


if __name__ == "__main__":
    main()
